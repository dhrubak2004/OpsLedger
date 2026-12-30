"""Hands work to a person by recording a ticket."""
import sqlite3
from datetime import date


def escalate(conn: sqlite3.Connection, order_id: str | None, details: str, today: date) -> None:
    """Records a ticket. Repeating the same one does not create a duplicate."""
    conn.execute(
        "INSERT INTO escalations (order_id, details, created_on) SELECT ?, ?, ?"
        " WHERE NOT EXISTS (SELECT 1 FROM escalations WHERE order_id IS ? AND details = ?)",
        (order_id, details, today.isoformat(), order_id, details))
