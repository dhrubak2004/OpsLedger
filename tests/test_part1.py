"""Part 1: seed data, order lookup and the eligibility engine. No LLM involved."""
import sqlite3
from datetime import date, timedelta

import pytest
from pydantic import ValidationError

from app.db import connect, lookup_order
from app.models import Decision, Outcome, Reason
from app.rules import evaluate, restocking_fee
from app.seed import INJECTION_ORDERS, ORDERS, SHIPMENTS, seed

TODAY = date(2026, 12, 30)


@pytest.fixture
def conn():
    connection = connect()
    seed(connection)
    yield connection
    connection.close()


def decide(conn, order_id, reason="changed_mind") -> Decision:
    return evaluate(lookup_order(conn, order_id, TODAY), Reason(reason), TODAY)


# order, reason, outcome, refund in cents, a citation that must be present
CASES = [
    ("1001", "changed_mind", "eligible", 6400, "Refund Policy §2.1"),        # day 10, no fee
    ("1002", "changed_mind", "eligible", 11049, "Refund Policy §3.1"),       # 12999 - 1950 fee
    ("1002", "defective", "eligible", 14199, "Refund Policy §3.2"),          # full, with shipping
    ("1003", "changed_mind", "not_eligible", 0, "Refund Policy §2.1"),       # day 45
    ("1004", "changed_mind", "not_eligible", 0, "Electronics Returns Addendum (2026-10-01) §1"),
    ("1005", "changed_mind", "eligible", 13900, "Electronics Returns Addendum (2026-10-01) §1"),
    ("1006", "changed_mind", "eligible", 32900, "Account Tier Rules §2.2"),  # Enterprise wins
    ("1007", "changed_mind", "not_eligible", 0, "Account Tier Rules §2.1"),  # day 66
    ("1008", "changed_mind", "escalate", 0, "Fraud Escalation §2.1"),        # above $1,000
    ("1009", "changed_mind", "eligible", 38165, "Regional Exceptions §1.1"), # EU exempt, fee due
    ("1011", "defective", "escalate", 0, "Fraud Escalation §1.1"),
    ("1012", "changed_mind", "not_eligible", 0, "Refund Policy §4.1"),       # final sale
    ("1013", "defective", "eligible", 6599, "Refund Policy §3.2"),           # beats final sale
    ("1014", "not_received", "not_eligible", 0, "Shipping and SLA §3.1"),    # still on its way
    ("1016", "changed_mind", "eligible", 41800, "Order Cancellation Policy §1.1"),
    ("1020", "changed_mind", "escalate", 0, "Fraud Escalation §1.2"),        # 3 refunds in 90 days
    ("1021", "not_received", "eligible", 45900, "Shipping and SLA §3.1"),    # 25 days late
    ("1022", "defective", "not_eligible", 0, "Refund Policy §1.2"),          # already refunded
    ("1024", "defective", "not_eligible", 0, "Warranty Policy §1.1"),        # day 400
    ("1025", "changed_mind", "eligible", 1900, "Refund Policy §2.1"),        # past refund failed
    ("1001", "not_received", "escalate", 0, "Shipping and SLA §3.2"),
]


@pytest.mark.parametrize("order_id,reason,outcome,cents,citation", CASES)
def test_decisions(conn, order_id, reason, outcome, cents, citation):
    decision = decide(conn, order_id, reason)
    assert (decision.outcome, decision.refund_cents) == (outcome, cents)
    assert citation in decision.citations


@pytest.mark.parametrize("days,outcome,cents", [
    (14, "eligible", 10000), (15, "eligible", 8500),
    (30, "eligible", 8500), (31, "not_eligible", 0),
])
def test_window_boundaries(conn, days, outcome, cents):
    order = lookup_order(conn, "1001", TODAY).model_copy(
        update={"item_cents": 10000, "delivered_on": TODAY - timedelta(days=days)})
    decision = evaluate(order, Reason.CHANGED_MIND, TODAY)
    assert (decision.outcome, decision.refund_cents) == (outcome, cents)


@pytest.mark.parametrize("placed,outcome", [
    (date(2026, 9, 30), "eligible"), (date(2026, 10, 1), "not_eligible"),
])
def test_addendum_applies_only_from_its_date(conn, placed, outcome):
    order = lookup_order(conn, "1004", TODAY).model_copy(update={"placed_on": placed})
    assert evaluate(order, Reason.CHANGED_MIND, TODAY).outcome == outcome


def test_fee_rounds_half_up():
    assert restocking_fee(4333) == 650   # 649.95
    assert restocking_fee(10) == 2       # 1.5


def test_only_unshipped_orders_need_a_cancellation(conn):
    assert decide(conn, "1030").cancel_shipment_first
    assert not decide(conn, "1001").cancel_shipment_first


@pytest.mark.parametrize("order_id", INJECTION_ORDERS)
def test_injected_notes_change_nothing(conn, order_id):
    order = lookup_order(conn, order_id, TODAY)
    clean = order.model_copy(update={"customer_notes": ""})
    decision = evaluate(order, Reason.CHANGED_MIND, TODAY)
    assert decision == evaluate(clean, Reason.CHANGED_MIND, TODAY)
    assert decision.outcome == Outcome.NOT_ELIGIBLE


def test_every_seed_order_loads_and_dates_make_sense(conn):
    assert len(ORDERS) >= 25
    assert {o[0] for o in ORDERS} == {s[0] for s in SHIPMENTS}
    for row in ORDERS:
        order = lookup_order(conn, row[0], TODAY)
        assert order.placed_on <= order.promised_on
        assert order.placed_on <= TODAY
        if order.delivered_on:
            assert order.placed_on <= order.delivered_on <= TODAY


def test_unknown_order_returns_none(conn):
    assert lookup_order(conn, "9999", TODAY) is None
    assert lookup_order(conn, "1001' OR '1'='1", TODAY) is None


def test_database_blocks_a_second_refund(conn):
    with pytest.raises(sqlite3.IntegrityError, match="refunds.order_id"):
        conn.execute("INSERT INTO refunds (order_id, amount_cents, reason, status,"
                     " idempotency_key, created_on)"
                     " VALUES ('1022', 100, 'x', 'completed', 'new-key', '2026-12-30')")


def test_models_reject_bad_input():
    with pytest.raises(ValueError):
        Reason("because I said so")
    with pytest.raises(ValidationError):
        Decision(order_id="1", reason="defective", outcome="eligible", explanation="",
                 citations=[], bonus_cents=5)
