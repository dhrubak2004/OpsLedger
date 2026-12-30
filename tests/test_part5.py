"""Part 5: Chaos Mode, retries, and recovery from half-finished refunds."""
from datetime import date

import pytest

from app import refunds
from app.backends import BackendError, Backends, ChaosBackends, RetryableError, get_backends
from app.db import connect, lookup_order
from app.models import ProposalStatus, Reason, RefundStatus
from app.refunds import MAX_ATTEMPTS, approve, get_proposal, recover_interrupted, request_refund
from app.seed import CHAOS_503_ORDER, CHAOS_TIMEOUT_ORDER, seed
from app.tools import LookupArgs, run_tool

TODAY = date(2026, 12, 30)


@pytest.fixture
def conn():
    connection = connect()
    seed(connection)
    yield connection
    connection.close()


def propose(conn, order_id):
    return request_refund(conn, order_id, Reason.CHANGED_MIND, TODAY).proposal


def log(conn, proposal):
    return [(r["step"], r["attempt"], r["result"]) for r in conn.execute(
        "SELECT * FROM execution_log WHERE proposal_id = ? ORDER BY id", (proposal.id,))]


def payments(conn, order_id):
    return [r["amount_cents"] for r in conn.execute(
        "SELECT amount_cents FROM provider_payments WHERE order_id = ?", (order_id,))]


def tickets(conn, order_id):
    return [r["details"] for r in conn.execute(
        "SELECT details FROM escalations WHERE order_id = ?", (order_id,))]


def refund_statuses(conn, order_id):
    return [r["status"] for r in conn.execute(
        "SELECT status FROM refunds WHERE order_id = ?", (order_id,))]


def test_503_order_recovers_and_pays_once(conn, waits):
    proposal = propose(conn, CHAOS_503_ORDER)
    result = approve(conn, proposal.id, TODAY, ChaosBackends())
    assert result.status is ProposalStatus.COMPLETED
    assert payments(conn, CHAOS_503_ORDER) == [19900] and tickets(conn, CHAOS_503_ORDER) == []
    assert waits == [0.25, 0.5]  # backoff doubles
    assert [(step, n) for step, n, _ in log(conn, proposal)] == [
        ("pay_refund", 1), ("pay_refund", 2), ("pay_refund", 3)]
    assert log(conn, proposal)[-1][2] == "ok"


def test_timeout_order_is_escalated_with_the_full_story(conn, waits):
    proposal = propose(conn, CHAOS_TIMEOUT_ORDER)
    result = approve(conn, proposal.id, TODAY, ChaosBackends())
    assert result.status is ProposalStatus.ESCALATED
    assert "shipment was cancelled" in result.message and "$171.00" in result.message
    assert tickets(conn, CHAOS_TIMEOUT_ORDER) == [result.message]
    assert payments(conn, CHAOS_TIMEOUT_ORDER) == [] and len(waits) == MAX_ATTEMPTS - 1
    order = lookup_order(conn, CHAOS_TIMEOUT_ORDER, TODAY)
    assert (order.shipment_status, order.refund_status) == ("cancelled", RefundStatus.PENDING)


def test_timeout_order_cannot_be_refunded_again_even_with_chaos_off(conn):
    proposal = propose(conn, CHAOS_TIMEOUT_ORDER)
    first = approve(conn, proposal.id, TODAY, ChaosBackends())
    assert approve(conn, proposal.id, TODAY, Backends()) == first
    again = request_refund(conn, CHAOS_TIMEOUT_ORDER, Reason.CHANGED_MIND, TODAY)
    assert again.proposal is None and "pending refund" in again.decision.explanation
    assert payments(conn, CHAOS_TIMEOUT_ORDER) == []
    assert len(tickets(conn, CHAOS_TIMEOUT_ORDER)) == 1


@pytest.mark.parametrize("order_id,chaos", [
    (CHAOS_503_ORDER, False), (CHAOS_TIMEOUT_ORDER, False), ("1002", True)])
def test_chaos_only_affects_its_two_orders_when_on(conn, order_id, chaos, waits):
    proposal = propose(conn, order_id)
    assert approve(conn, proposal.id, TODAY, get_backends(chaos)).status == "completed"
    assert waits == []


def test_permanent_failure_is_not_retried(conn, waits):
    class CarrierRefuses(Backends):
        def cancel_shipment(self, conn, order_id):
            raise BackendError("Already collected.")

    proposal = propose(conn, "1016")
    assert approve(conn, proposal.id, TODAY, CarrierRefuses()).status == "escalated"
    assert waits == [] and len(log(conn, proposal)) == 1


def test_failed_cancellation_releases_the_order(conn):
    class CarrierDown(Backends):
        def cancel_shipment(self, conn, order_id):
            raise RetryableError("Carrier down.")

    approve(conn, propose(conn, "1016").id, TODAY, CarrierDown())
    assert refund_statuses(conn, "1016") == ["failed"] and len(tickets(conn, "1016")) == 1
    # No money can have moved, so a new request is safe and works.
    assert approve(conn, propose(conn, "1016").id, TODAY, Backends()).status == "completed"
    assert payments(conn, "1016") == [41800]


def test_unexpected_bug_is_escalated_too(conn):
    class Buggy(Backends):
        def pay_refund(self, conn, key, order_id, amount_cents):
            raise RuntimeError("secret internal detail")

    result = approve(conn, propose(conn, "1002").id, TODAY, Buggy())
    assert result.status is ProposalStatus.ESCALATED and len(tickets(conn, "1002")) == 1
    assert "secret" not in result.message
    assert refund_statuses(conn, "1002") == ["pending"]


@pytest.mark.parametrize("crash_after_paying", [True, False])
def test_server_crash_is_recovered_at_startup(conn, monkeypatch, crash_after_paying):
    class PowerCut(BaseException):
        """Not an Exception, so no handler in the app can tidy up, as in a real crash."""

    class Crashes(Backends):
        def pay_refund(self, conn, key, order_id, amount_cents):
            if crash_after_paying:
                super().pay_refund(conn, key, order_id, amount_cents)
            raise PowerCut

    proposal = propose(conn, "1002")
    with pytest.raises(PowerCut):
        approve(conn, proposal.id, TODAY, Crashes())
    assert get_proposal(conn, proposal.id).status is ProposalStatus.EXECUTING

    assert recover_interrupted(conn, TODAY, Backends()) == 1
    expected = "completed" if crash_after_paying else "escalated"
    assert get_proposal(conn, proposal.id).status == expected
    assert len(payments(conn, "1002")) == int(crash_after_paying)
    assert len(tickets(conn, "1002")) == int(not crash_after_paying)
    assert recover_interrupted(conn, TODAY, Backends()) == 0


def test_crash_between_ticket_and_status_leaves_no_duplicate(conn, monkeypatch):
    proposal = propose(conn, CHAOS_TIMEOUT_ORDER)
    real = refunds._set_status

    def crash(conn, proposal_id, status, message):
        if status is ProposalStatus.ESCALATED:
            raise KeyboardInterrupt
        real(conn, proposal_id, status, message)

    monkeypatch.setattr(refunds, "_set_status", crash)
    with pytest.raises(KeyboardInterrupt):
        approve(conn, proposal.id, TODAY, ChaosBackends())
    assert len(tickets(conn, CHAOS_TIMEOUT_ORDER)) == 1  # a person already knows


def test_model_is_told_an_unconfirmed_refund_is_unknown(conn):
    approve(conn, propose(conn, CHAOS_TIMEOUT_ORDER).id, TODAY, ChaosBackends())
    result = run_tool(conn, "lookup_order", LookupArgs(order_id=CHAOS_TIMEOUT_ORDER), TODAY)
    assert "not known whether the money was sent" in result.content["refund_status"]
