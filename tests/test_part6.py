"""Part 6: the web server, with a scripted model."""
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from app import web
from app.db import connect
from tests.test_part4 import ScriptedLLM, call, respond


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "DATA_DIR", tmp_path)
    monkeypatch.setattr(web, "sandboxes", {})
    with TestClient(web.app) as test_client:
        yield test_client


def new_sandbox(client):
    return {"X-Sandbox-Id": client.post("/api/sandbox").json()["id"]}


def state(client, headers):
    return client.get("/api/state", headers=headers).json()


def ask_for_refund(client, headers, monkeypatch, order_id="1002"):
    citation = {"1002": "Refund Policy §3.1", "1030": "Order Cancellation Policy §1.1"}[order_id]
    monkeypatch.setattr(web, "llm", ScriptedLLM(
        call("request_refund", order_id=order_id, reason="changed_mind"),
        respond(f"Ready [{citation}].")))
    reply = client.post("/api/chat", json={"message": f"Refund {order_id}"}, headers=headers)
    return reply.json()["proposal_id"]


def test_page_and_assets_load(client):
    page = client.get("/")
    assert "OpsLedger" in page.text
    assert page.headers["content-security-policy"] == "default-src 'self'"
    assert all(client.get(f"/static/{f}").status_code == 200 for f in ("app.js", "style.css"))


def test_chat_then_approve_updates_the_tables(client, monkeypatch):
    headers = new_sandbox(client)
    proposal_id = ask_for_refund(client, headers, monkeypatch)
    before = state(client, headers)
    assert before["waiting"][0]["amount"] == "$110.49"
    assert before["waiting"][0]["reason"] == "changed mind"
    result = client.post("/api/approve", json={"proposal_id": proposal_id}, headers=headers).json()
    assert result == {"status": "completed", "message": "$110.49 was refunded."}
    after = state(client, headers)
    assert after["refunds"][0]["order_id"] == "1002" and after["waiting"] == []
    assert next(o for o in after["orders"] if o["id"] == "1002")["refund"] == "completed"


def test_simultaneous_approvals_over_http_pay_once(client, monkeypatch):
    headers = new_sandbox(client)
    body = {"proposal_id": ask_for_refund(client, headers, monkeypatch)}
    with ThreadPoolExecutor(6) as pool:
        codes = list(pool.map(lambda _: client.post("/api/approve", json=body,
                                                    headers=headers).status_code, range(6)))
    assert codes == [200] * 6
    assert [r["order_id"] for r in state(client, headers)["refunds"]].count("1002") == 1
    sandbox = web.sandboxes[headers["X-Sandbox-Id"]]
    results = [m for m in sandbox.session.history if m["content"].startswith("Approval result")]
    assert len(results) == 1
    conn = connect(sandbox.path)
    assert conn.execute("SELECT COUNT(*) FROM provider_payments").fetchone()[0] == 1
    conn.close()


def test_chaos_toggle_reaches_the_backends(client, monkeypatch):
    headers = new_sandbox(client)
    body = {"proposal_id": ask_for_refund(client, headers, monkeypatch, "1030"), "chaos": True}
    assert client.post("/api/approve", json=body, headers=headers).json()["status"] == "escalated"
    after = state(client, headers)
    assert after["tickets"][0]["order_id"] == "1030"
    assert [a["step"] for a in after["attempts"]].count("pay_refund") == 3


def test_visitors_are_isolated(client, monkeypatch):
    first, second = new_sandbox(client), new_sandbox(client)
    body = {"proposal_id": ask_for_refund(client, first, monkeypatch)}
    assert client.post("/api/approve", json=body, headers=second).status_code == 404
    client.post("/api/approve", json=body, headers=first)
    assert "1002" not in [r["order_id"] for r in state(client, second)["refunds"]]


@pytest.mark.parametrize("bad", ["", "..", "../../secrets", "a" * 32, "A" * 32])
def test_bad_sandbox_ids_are_rejected(client, bad):
    assert client.get("/api/state", headers={"X-Sandbox-Id": bad}).status_code == 404


def test_message_limits(client, monkeypatch):
    headers = new_sandbox(client)
    for message in ("", "x" * 1001):
        assert client.post("/api/chat", json={"message": message}, headers=headers).status_code == 422
    monkeypatch.setattr(web, "MAX_MESSAGES", 0)
    assert client.post("/api/chat", json={"message": "hi"}, headers=headers).status_code == 429


def test_restart_keeps_data_and_recovers_interrupted_refunds(client, monkeypatch):
    headers = new_sandbox(client)
    proposal_id = ask_for_refund(client, headers, monkeypatch)
    conn = connect(web.sandboxes[headers["X-Sandbox-Id"]].path)
    conn.execute("UPDATE proposals SET status = 'executing' WHERE id = ?", (proposal_id,))
    conn.close()
    web.sandboxes.clear()
    with TestClient(web.app) as restarted:
        assert restarted.get("/api/state", headers=headers).json()["tickets"][0]["order_id"] == "1002"


def test_old_sandboxes_are_removed(client, monkeypatch):
    monkeypatch.setattr(web, "MAX_SANDBOXES", 3)
    for _ in range(6):
        new_sandbox(client)
    assert len(list(web.DATA_DIR.glob("*.db"))) == 3
