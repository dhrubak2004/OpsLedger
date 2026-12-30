"""Tool 3: the refund executor, in two steps.

1. request_refund: the agent may call this. It moves no money and only creates a proposal.
2. approve: runs only when a person clicks Approve. The agent is never given this function.

Neither accepts an amount. The amount always comes from the rules engine.
"""
import logging
import sqlite3
from collections.abc import Callable
from datetime import date
from time import sleep
from uuid import uuid4

from app.backends import BackendError, Backends, RetryableError
from app.db import lookup_order, transaction
from app.escalations import escalate
from app.models import Outcome, Proposal, ProposalStatus, Reason, RefundRequest
from app.rules import evaluate

MAX_ATTEMPTS = 3
BACKOFF_SECONDS = 0.25  # waits 0.25s, then 0.5s


def dollars(cents: int) -> str:
    return f"${cents // 100:,}.{cents % 100:02d}"


def get_proposal(conn: sqlite3.Connection, proposal_id: str) -> Proposal | None:
    row = conn.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
    return Proposal.model_validate(dict(row)) if row else None


def _set_status(conn: sqlite3.Connection, proposal_id: str, status: ProposalStatus,
                message: str) -> None:
    conn.execute("UPDATE proposals SET status = ?, message = ? WHERE id = ?",
                 (status.value, message, proposal_id))


def request_refund(conn: sqlite3.Connection, order_id: str, reason: Reason,
                   today: date) -> RefundRequest | None:
    """Checks the rules and, if they allow it, creates a proposal. None: no such order."""
    with transaction(conn):
        order = lookup_order(conn, order_id, today)
        if order is None:
            return None
        # A new request replaces an older unapproved one, so changing your mind is safe.
        conn.execute("UPDATE proposals SET status = 'superseded',"
                     " message = 'Replaced by a newer request.'"
                     " WHERE order_id = ? AND status = 'awaiting'", (order.order_id,))
        decision = evaluate(order, reason, today)
        if decision.outcome is not Outcome.ELIGIBLE:
            return RefundRequest(decision=decision, proposal=None)
        proposal_id = uuid4().hex
        conn.execute(
            "INSERT INTO proposals VALUES (?, ?, ?, ?, ?, 'awaiting', ?, ?)",
            (proposal_id, order.order_id, reason.value, decision.refund_cents,
             int(decision.cancel_shipment_first), "Waiting for approval.", today.isoformat()))
        return RefundRequest(decision=decision, proposal=get_proposal(conn, proposal_id))


def decline(conn: sqlite3.Connection, proposal_id: str) -> Proposal | None:
    """The person clicked Decline. Has no effect once the proposal has been acted on."""
    with transaction(conn):
        proposal = get_proposal(conn, proposal_id)
        if proposal and proposal.status is ProposalStatus.AWAITING:
            _set_status(conn, proposal_id, ProposalStatus.DECLINED, "Declined. Nothing changed.")
        return get_proposal(conn, proposal_id)


def approve(conn: sqlite3.Connection, proposal_id: str, today: date,
            backends: Backends) -> Proposal | None:
    """The person clicked Approve. A second click returns the first click's result."""
    claimed = _claim(conn, proposal_id, today)
    if claimed:
        _execute(conn, claimed, today, backends)
    return get_proposal(conn, proposal_id)


def _claim(conn: sqlite3.Connection, proposal_id: str, today: date) -> Proposal | None:
    """Lets exactly one click through, and reserves the refund before any money moves."""
    with transaction(conn):
        proposal = get_proposal(conn, proposal_id)
        if proposal is None or proposal.status is not ProposalStatus.AWAITING:
            return None

        # Things may have changed since the proposal was made, so check the rules again.
        decision = evaluate(lookup_order(conn, proposal.order_id, today), proposal.reason, today)
        if (decision.outcome is not Outcome.ELIGIBLE
                or decision.refund_cents != proposal.amount_cents
                or decision.cancel_shipment_first != proposal.cancel_shipment_first):
            _set_status(conn, proposal_id, ProposalStatus.INVALID,
                        "The order changed since this was proposed, so nothing was done. "
                        f"{decision.explanation}")
            return None

        _set_status(conn, proposal_id, ProposalStatus.EXECUTING, "The refund is in progress.")
        conn.execute(
            "INSERT INTO refunds (order_id, amount_cents, reason, status, idempotency_key,"
            " created_on) VALUES (?, ?, ?, 'pending', ?, ?)",
            (proposal.order_id, proposal.amount_cents, proposal.reason.value, proposal.id,
             today.isoformat()))
        return proposal


def _execute(conn: sqlite3.Connection, proposal: Proposal, today: date,
             backends: Backends) -> None:
    """Runs the approved steps. Every path ends as completed or escalated, never silent."""
    payment_attempted = False
    try:
        if proposal.cancel_shipment_first:
            _with_retries(conn, proposal, "cancel_shipment",
                          lambda: backends.cancel_shipment(conn, proposal.order_id))
        payment_attempted = True
        _with_retries(conn, proposal, "pay_refund", lambda: backends.pay_refund(
            conn, proposal.id, proposal.order_id, proposal.amount_cents))
        _complete(conn, proposal)
    except Exception as error:
        if not isinstance(error, BackendError):
            logging.exception("Unexpected error in refund %s", proposal.id)
            error = BackendError("An unexpected error occurred.")
        if payment_attempted:
            _resolve_payment(conn, proposal, today, backends, str(error))
        else:
            _undo_reservation(conn, proposal, today, str(error))


def _with_retries(conn: sqlite3.Connection, proposal: Proposal, step: str,
                  action: Callable[[], None]) -> None:
    """Retries temporary failures only. Safe because each step can be repeated: the payment
    uses the same idempotency key every time."""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            action()
        except BackendError as error:
            _log(conn, proposal, step, attempt, str(error))
            if not isinstance(error, RetryableError) or attempt == MAX_ATTEMPTS:
                raise
            sleep(BACKOFF_SECONDS * 2 ** (attempt - 1))
        else:
            _log(conn, proposal, step, attempt, "ok")
            return


def _log(conn: sqlite3.Connection, proposal: Proposal, step: str, attempt: int,
         result: str) -> None:
    conn.execute("INSERT INTO execution_log (proposal_id, step, attempt, result)"
                 " VALUES (?, ?, ?, ?)", (proposal.id, step, attempt, result))


def _complete(conn: sqlite3.Connection, proposal: Proposal) -> None:
    cancelled = "The shipment was cancelled and " if proposal.cancel_shipment_first else ""
    with transaction(conn):
        conn.execute("UPDATE refunds SET status = 'completed' WHERE idempotency_key = ?",
                     (proposal.id,))
        _set_status(conn, proposal.id, ProposalStatus.COMPLETED,
                    f"{cancelled}{dollars(proposal.amount_cents)} was refunded.")


def _resolve_payment(conn: sqlite3.Connection, proposal: Proposal, today: date,
                     backends: Backends, problem: str) -> None:
    """The payment is unclear, so ask the provider. If it paid, finish. If not, escalate."""
    try:
        paid = backends.payment_exists(conn, proposal.id)
    except BackendError:
        paid = False
    _log(conn, proposal, "check_payment", 1, "paid" if paid else "not confirmed")
    if paid:
        _complete(conn, proposal)
        return
    # The refund stays 'pending': a slow payment could still arrive. That blocks a second one.
    done = "The shipment was cancelled, but the" if proposal.cancel_shipment_first else "The"
    _escalate(conn, proposal, today,
              f"{done} refund of {dollars(proposal.amount_cents)} is not confirmed. {problem} "
              "A support specialist has been told and will check it. Do not refund again.")


def _undo_reservation(conn: sqlite3.Connection, proposal: Proposal, today: date,
                      problem: str) -> None:
    """The payment was never tried, so it is certain no money moved. Release the order so
    the refund can be requested again."""
    with transaction(conn):
        conn.execute("UPDATE refunds SET status = 'failed' WHERE idempotency_key = ?",
                     (proposal.id,))
        _escalate(conn, proposal, today,
                  f"The shipment cancellation was not confirmed, so no refund was sent. {problem} "
                  "A support specialist has been told.")


def _escalate(conn: sqlite3.Connection, proposal: Proposal, today: date, message: str) -> None:
    # The ticket is written first. If we crash in between, it exists and nothing is hidden.
    escalate(conn, proposal.order_id, message, today)
    _set_status(conn, proposal.id, ProposalStatus.ESCALATED, message)


def recover_interrupted(conn: sqlite3.Connection, today: date, backends: Backends) -> int:
    """Run once when the server starts. Anything still 'executing' was cut off by a crash.
    Assumes one server process, otherwise it could touch a refund that is still running."""
    rows = conn.execute("SELECT id FROM proposals WHERE status = 'executing'").fetchall()
    for row in rows:
        _resolve_payment(conn, get_proposal(conn, row["id"]), today, backends,
                         "The server stopped during this refund.")
    return len(rows)
