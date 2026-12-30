"""The business date.

Seed orders have fixed dates, so "today" is fixed too. Otherwise the demo orders
would drift out of their return windows and the evals would change every day.
Set OPSLEDGER_TODAY (YYYY-MM-DD) to override it.
"""
import os
from datetime import date

DEFAULT_TODAY = "2026-12-30"


def business_today() -> date:
    return date.fromisoformat(os.environ.get("OPSLEDGER_TODAY", DEFAULT_TODAY))
