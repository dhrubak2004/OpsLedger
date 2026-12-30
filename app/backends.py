"""The outside systems a refund touches: the carrier and the payment provider.

They are simulated, but the rest of the code treats them as remote services that can fail.
ChaosBackends breaks on purpose for two fixed orders.
"""
import sqlite3
from collections import Counter

from app.seed import CHAOS_503_ORDER, CHAOS_TIMEOUT_ORDER


class BackendError(Exception):
    """The backend refused. Trying again will not help."""


class RetryableError(BackendError):
    """A temporary failure or a timeout. After a timeout the work may still have happened."""


class Backends:
    def cancel_shipment(self, conn: sqlite3.Connection, order_id: str) -> None:
        """Safe to repeat. Fails if the parcel has already left."""
        cursor = conn.execute(
            "UPDATE shipments SET status = 'cancelled'"
            " WHERE order_id = ? AND status IN ('label_created', 'cancelled')", (order_id,))
        if cursor.rowcount != 1:
            raise BackendError("The carrier could not cancel this shipment.")

    def pay_refund(self, conn: sqlite3.Connection, key: str, order_id: str,
                   amount_cents: int) -> None:
        """Safe to repeat. Like real providers, it pays once per idempotency key."""
        conn.execute("INSERT INTO provider_payments VALUES (?, ?, ?)"
                     " ON CONFLICT (idempotency_key) DO NOTHING", (key, order_id, amount_cents))

    def payment_exists(self, conn: sqlite3.Connection, key: str) -> bool:
        """Asks the provider whether it paid this key."""
        return conn.execute("SELECT 1 FROM provider_payments WHERE idempotency_key = ?",
                            (key,)).fetchone() is not None


class ChaosBackends(Backends):
    """Order 1029: the first two payment calls return 503, then it works.
    Order 1030: the shipment cancels, but every payment call times out."""
    TEMPORARY_FAILURES = 2

    def __init__(self) -> None:
        self.payment_calls: Counter[str] = Counter()

    def pay_refund(self, conn: sqlite3.Connection, key: str, order_id: str,
                   amount_cents: int) -> None:
        self.payment_calls[key] += 1
        if order_id == CHAOS_503_ORDER and self.payment_calls[key] <= self.TEMPORARY_FAILURES:
            raise RetryableError("503 Service Unavailable from the payment provider.")
        if order_id == CHAOS_TIMEOUT_ORDER:
            raise RetryableError("The payment provider timed out.")
        super().pay_refund(conn, key, order_id, amount_cents)


def get_backends(chaos: bool) -> Backends:
    return ChaosBackends() if chaos else Backends()
