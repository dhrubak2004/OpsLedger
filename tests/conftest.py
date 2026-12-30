import pytest


@pytest.fixture(autouse=True)
def waits(monkeypatch):
    """Records retry waits instead of really waiting."""
    recorded = []
    monkeypatch.setattr("app.refunds.sleep", recorded.append)
    return recorded
