"""Part 3: approval, idempotency, and what happens when a backend fails."""
import inspect
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from threading import Barrier

import pytest

from app import refunds
from app.backends import Backends, RetryableError
from app.db import connect
from app.models import Outcome, ProposalStatus, Reason
from app.refunds import approve, decline, get_proposal, request_refund
from app.seed import seed

TODAY = date(2026, 12, 30)
CLICKS = 8


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "test.db"
    connection = connect(path)
    seed(connection)
    connection.close()
    return path


@pytest.fixture
def conn(db_path):
    connection = connect(db_path)
    yield connection
    connection.close()


def propose(conn, order_id="1002", reason=Reason.CHANGED_MIND):
    return request_refund(conn, order_id, reason, TODAY).proposal


def payments(conn, order_id):
    return [row["amount_cents"] for row in conn.execute(
        "SELECT amount_cents FROM provider_payments WHERE order_id = ?", (order_id,))]


def refund_statuses(conn, order_id):
    return [row["status"] for row in conn.execute(
        "SELECT status FROM refunds WHERE order_id = ?", (order_id,))]


def shipment_status(conn, order_id):
    return conn.execute("SELECT status FROM shipments WHERE order_id = ?",
                        (order_id,)).fetchone()["status"]


def test_nothing_moves_before_approval(conn):
    proposal = propose(conn)
    assert (proposal.status, proposal.amount_cents) == (ProposalStatus.AWAITING, 11049)
    assert payments(conn, "1002") == [] and refund_statuses(conn, "1002") == []


def test_approval_pays_the_exact_amount(conn):
    result = approve(conn, propose(conn).id, TODAY, Backends())
    assert result.status is ProposalStatus.COMPLETED
    assert "$110.49" in result.message
    assert payments(conn, "1002") == [11049]
    assert refund_statuses(conn, "1002") == ["completed"]


def test_second_click_returns_the_first_result(conn):
    proposal = propose(conn)
    first = approve(conn, proposal.id, TODAY, Backends())
    assert approve(conn, proposal.id, TODAY, Backends()) == first
    assert payments(conn, "1002") == [11049]


class SlowBackends(Backends):
    """Counts payment calls, and is slow so that simultaneous clicks really overlap."""
    def __init__(self):
        self.calls = []

    def pay_refund(self, conn, key, order_id, amount_cents):
        self.calls.append(key)
        time.sleep(0.05)
        super().pay_refund(conn, key, order_id, amount_cents)


def test_simultaneous_clicks_pay_once(db_path, conn):
    proposal, backends, barrier = propose(conn), SlowBackends(), Barrier(CLICKS)

    def click(_):
        own = connect(db_path)  # each web request has its own connection
        try:
            barrier.wait(timeout=10)
            return approve(own, proposal.id, TODAY, backends).status
        finally:
            own.close()

    with ThreadPoolExecutor(CLICKS) as pool:
        statuses = list(pool.map(click, range(CLICKS)))
    assert len(backends.calls) == 1
    assert payments(conn, "1002") == [11049]
    assert set(statuses) <= {ProposalStatus.COMPLETED, ProposalStatus.EXECUTING}


def test_refunded_order_cannot_be_proposed_again(conn):
    approve(conn, propose(conn).id, TODAY, Backends())
    again = request_refund(conn, "1002", Reason.DEFECTIVE, TODAY)
    assert again.proposal is None and again.decision.outcome is Outcome.NOT_ELIGIBLE


def test_changing_the_request_replaces_the_old_proposal(conn):
    old, new = propose(conn), propose(conn, reason=Reason.DEFECTIVE)
    assert approve(conn, old.id, TODAY, Backends()).status is ProposalStatus.SUPERSEDED
    assert payments(conn, "1002") == []
    approve(conn, new.id, TODAY, Backends())
    assert payments(conn, "1002") == [14199]


def test_declined_proposal_cannot_be_approved(conn):
    proposal = propose(conn)
    decline(conn, proposal.id)
    assert approve(conn, proposal.id, TODAY, Backends()).status is ProposalStatus.DECLINED
    assert payments(conn, "1002") == []


def test_decline_after_payment_changes_nothing(conn):
    proposal = propose(conn)
    approve(conn, proposal.id, TODAY, Backends())
    assert decline(conn, proposal.id).status is ProposalStatus.COMPLETED


def test_rules_are_checked_again_at_approval(conn):
    proposal = propose(conn)
    conn.execute("UPDATE accounts SET fraud_flag = 1 WHERE id = 'A01'")
    assert approve(conn, proposal.id, TODAY, Backends()).status is ProposalStatus.INVALID
    assert payments(conn, "1002") == []


def test_unshipped_order_is_cancelled_then_refunded(conn):
    result = approve(conn, propose(conn, "1016").id, TODAY, Backends())
    assert result.status is ProposalStatus.COMPLETED
    assert shipment_status(conn, "1016") == "cancelled"
    assert payments(conn, "1016") == [41800]


class PaymentTimesOut(Backends):
    """The reply is lost. The money may have moved or not."""
    def __init__(self, money_moved):
        self.money_moved = money_moved

    def pay_refund(self, conn, key, order_id, amount_cents):
        if self.money_moved:
            super().pay_refund(conn, key, order_id, amount_cents)
        raise RetryableError("The payment provider timed out.")


@pytest.mark.parametrize("money_moved", [True, False])
def test_payment_timeout_is_resolved_and_never_paid_twice(conn, money_moved):
    proposal = propose(conn, "1016")
    result = approve(conn, proposal.id, TODAY, PaymentTimesOut(money_moved))
    tickets = [row["order_id"] for row in conn.execute("SELECT * FROM escalations")]
    if money_moved:  # the provider confirms it paid, so the refund is finished
        assert result.status is ProposalStatus.COMPLETED
        assert refund_statuses(conn, "1016") == ["completed"] and tickets == []
    else:
        assert result.status is ProposalStatus.ESCALATED
        assert refund_statuses(conn, "1016") == ["pending"] and tickets == ["1016"]
    # Clicking again or asking again must not pay.
    approve(conn, proposal.id, TODAY, Backends())
    assert request_refund(conn, "1016", Reason.CHANGED_MIND, TODAY).proposal is None
    assert len(payments(conn, "1016")) == int(money_moved)


def test_failed_cancellation_stops_before_paying(conn):
    class CarrierDown(Backends):
        def cancel_shipment(self, conn, order_id):
            raise RetryableError("The carrier is down.")

    result = approve(conn, propose(conn, "1016").id, TODAY, CarrierDown())
    assert result.status is ProposalStatus.ESCALATED
    assert shipment_status(conn, "1016") == "label_created"
    assert payments(conn, "1016") == []


def test_unknown_ids(conn):
    assert request_refund(conn, "9999", Reason.DEFECTIVE, TODAY) is None
    assert approve(conn, "nope", TODAY, Backends()) is None
    assert decline(conn, "nope") is None
    assert get_proposal(conn, "nope") is None


def test_no_caller_can_supply_an_amount():
    for function in (refunds.request_refund, refunds.approve):
        assert not [p for p in inspect.signature(function).parameters if "amount" in p]
