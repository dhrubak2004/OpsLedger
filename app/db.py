"""SQLite schema, connection, and the order lookup tool."""
import sqlite3
from contextlib import contextmanager
from datetime import date, timedelta
from pathlib import Path

from app.models import Order

SCHEMA = """
CREATE TABLE accounts (
    id         TEXT PRIMARY KEY,
    name       TEXT NOT NULL,
    email      TEXT NOT NULL UNIQUE,
    tier       TEXT NOT NULL CHECK (tier IN ('standard', 'plus', 'enterprise')),
    region     TEXT NOT NULL CHECK (region IN ('US', 'EU', 'IN')),
    fraud_flag INTEGER NOT NULL DEFAULT 0 CHECK (fraud_flag IN (0, 1))
) STRICT;

CREATE TABLE orders (
    id             TEXT PRIMARY KEY,
    account_id     TEXT NOT NULL REFERENCES accounts(id),
    product        TEXT NOT NULL,
    category       TEXT NOT NULL,
    final_sale     INTEGER NOT NULL DEFAULT 0 CHECK (final_sale IN (0, 1)),
    item_cents     INTEGER NOT NULL CHECK (item_cents > 0),
    shipping_cents INTEGER NOT NULL CHECK (shipping_cents >= 0),
    placed_on      TEXT NOT NULL,
    customer_notes TEXT NOT NULL DEFAULT ''
) STRICT;

CREATE TABLE shipments (
    order_id     TEXT PRIMARY KEY REFERENCES orders(id),
    carrier      TEXT NOT NULL,
    status       TEXT NOT NULL
                 CHECK (status IN ('label_created', 'in_transit', 'delivered', 'cancelled')),
    promised_on  TEXT NOT NULL,
    delivered_on TEXT,
    CHECK ((status = 'delivered') = (delivered_on IS NOT NULL))
) STRICT;

CREATE TABLE refunds (
    id              INTEGER PRIMARY KEY,
    order_id        TEXT NOT NULL REFERENCES orders(id),
    amount_cents    INTEGER NOT NULL CHECK (amount_cents > 0),
    reason          TEXT NOT NULL,
    status          TEXT NOT NULL CHECK (status IN ('pending', 'completed', 'failed')),
    idempotency_key TEXT NOT NULL UNIQUE,
    created_on      TEXT NOT NULL
) STRICT;

-- Last line of defence: an order can have only one live refund, whatever the code does.
CREATE UNIQUE INDEX one_live_refund_per_order
    ON refunds(order_id) WHERE status IN ('pending', 'completed');

-- A refund waiting for a person to approve it. Its id is also the idempotency key.
CREATE TABLE proposals (
    id                    TEXT PRIMARY KEY,
    order_id              TEXT NOT NULL REFERENCES orders(id),
    reason                TEXT NOT NULL,
    amount_cents          INTEGER NOT NULL CHECK (amount_cents > 0),
    cancel_shipment_first INTEGER NOT NULL CHECK (cancel_shipment_first IN (0, 1)),
    status                TEXT NOT NULL CHECK (status IN ('awaiting', 'executing', 'completed',
                              'declined', 'superseded', 'invalid', 'escalated')),
    message               TEXT NOT NULL,
    created_on            TEXT NOT NULL
) STRICT;

-- Work handed to a person.
CREATE TABLE escalations (
    id         INTEGER PRIMARY KEY,
    order_id   TEXT REFERENCES orders(id),
    details    TEXT NOT NULL,
    created_on TEXT NOT NULL
) STRICT;

-- Every attempt at every step of an approved refund, including failures.
CREATE TABLE execution_log (
    id          INTEGER PRIMARY KEY,
    proposal_id TEXT NOT NULL REFERENCES proposals(id),
    step        TEXT NOT NULL,
    attempt     INTEGER NOT NULL,
    result      TEXT NOT NULL
) STRICT;

-- Stands in for the payment provider's own records: the money that really moved.
CREATE TABLE provider_payments (
    idempotency_key TEXT PRIMARY KEY,
    order_id        TEXT NOT NULL,
    amount_cents    INTEGER NOT NULL
) STRICT;
"""


def connect(path: str | Path = ":memory:") -> sqlite3.Connection:
    # isolation_level=None: transactions start only where transaction() says so.
    conn = sqlite3.connect(path, isolation_level=None, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")  # SQLite leaves this off by default
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection):
    """All or nothing. IMMEDIATE takes the write lock at the start, so two requests cannot
    both read "not refunded yet" and then both write."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def create_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)


def lookup_order(conn: sqlite3.Connection, order_id: str, today: date) -> Order | None:
    """Tool 1: everything known about one order, or None if it does not exist."""
    row = conn.execute(
        """
        SELECT o.id AS order_id, o.account_id, a.name AS customer_name, a.tier, a.region,
               a.fraud_flag, o.product, o.category, o.final_sale, o.item_cents,
               o.shipping_cents, o.placed_on, s.status AS shipment_status, s.promised_on,
               s.delivered_on, o.customer_notes,
               (SELECT r.status FROM refunds r WHERE r.order_id = o.id
                AND r.status IN ('pending', 'completed')) AS refund_status,
               (SELECT COUNT(*) FROM refunds r JOIN orders o2 ON o2.id = r.order_id
                WHERE o2.account_id = o.account_id AND r.status = 'completed'
                  AND r.created_on >= :since) AS account_refunds_90d
        FROM orders o
        JOIN accounts a ON a.id = o.account_id
        JOIN shipments s ON s.order_id = o.id
        WHERE o.id = :order_id
        """,
        {"order_id": order_id.strip(), "since": (today - timedelta(days=90)).isoformat()},
    ).fetchone()
    return Order.model_validate(dict(row)) if row else None
