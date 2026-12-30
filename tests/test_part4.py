"""Part 4: the agent loop, tested with a scripted model. No network and no API key.

These tests prove what the code guarantees even if the model misbehaves. How well a real
model behaves is measured separately by the evals (Part 7).
"""
import json
from datetime import date

import httpx
import pytest

from app import agent
from app.agent import MAX_STEPS, Session, find_citations, run_turn
from app.backends import Backends
from app.db import connect, lookup_order
from app.knowledge import get_index
from app.llm import (LLM, NO_SIGNATURE, LLMReply, LLMUnavailable, ToolCall, _for_provider,
                     as_message)
from app.models import ProposalStatus, Reason
from app.refunds import approve, get_proposal
from app.rules import OVERRIDES, evaluate
from app.seed import INJECTION_ORDERS, seed
from app.tools import TOOL_SCHEMAS

TODAY = date(2026, 12, 30)


def call(name, **arguments):
    return LLMReply("", [ToolCall("c1", name, json.dumps(arguments))])


def respond(message, kind="answer"):
    return call("respond", kind=kind, message=message)


class ScriptedLLM:
    """Plays back fixed replies and records what it was sent."""
    def __init__(self, *replies):
        self.replies, self.seen = list(replies), []

    def complete(self, messages, tools):
        self.seen.append(json.loads(json.dumps(messages)))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


@pytest.fixture
def conn():
    connection = connect()
    seed(connection)
    yield connection
    connection.close()


def run(conn, message, *replies, session=None):
    llm = ScriptedLLM(*replies)
    return run_turn(conn, session or Session(), message, llm, TODAY), llm


def tickets(conn):
    return [row["details"] for row in conn.execute("SELECT details FROM escalations")]


def money_moved(conn):
    return conn.execute("SELECT COUNT(*) FROM provider_payments").fetchone()[0]


def test_policy_answer_with_a_real_citation_is_sent(conn):
    turn, _ = run(conn, "What is the return window?",
                  respond("You have 30 days [Refund Policy §2.1]."))
    assert (turn.kind, turn.reply) == ("answer", "You have 30 days [Refund Policy §2.1].")


def test_missing_order_id_is_supplied_in_the_next_message(conn):
    session = Session()
    run(conn, "I changed my mind and want a refund", respond("Which order?", "clarify"),
        session=session)
    turn, llm = run(conn, "1002", call("request_refund", order_id="1002", reason="changed_mind"),
                    respond("$110.49 is ready for approval [Refund Policy §3.1]."),
                    session=session)
    sent = [m["content"] for m in llm.seen[0]]
    assert "I changed my mind and want a refund" in sent and "Which order?" in sent
    assert turn.proposal.amount_cents == 11049
    assert money_moved(conn) == 0


def test_changing_the_request_halfway_replaces_the_proposal(conn):
    session = Session()
    done = respond("Ready for approval [Refund Policy §3.2].")
    first, _ = run(conn, "Refund 1002, changed my mind",
                   call("request_refund", order_id="1002", reason="changed_mind"),
                   respond("Ready for approval [Refund Policy §3.1]."), session=session)
    second, _ = run(conn, "Actually it arrived broken",
                    call("request_refund", order_id="1002", reason="defective"), done,
                    session=session)
    assert get_proposal(conn, first.proposal.id).status is ProposalStatus.SUPERSEDED
    assert second.proposal.amount_cents == 14199


def test_invented_citation_gets_one_correction(conn):
    turn, llm = run(conn, "What is the return window?",
                    respond("90 days [Refund Policy §9.9]."),
                    respond("30 days [Refund Policy §2.1]."))
    assert turn.reply == "30 days [Refund Policy §2.1]."
    assert "not in your evidence" in llm.seen[1][-1]["content"]


def test_repeated_bad_reply_is_blocked_and_escalated(conn):
    turn, _ = run(conn, "What is the return window?",
                  respond("90 days [Made Up Policy §1]."), respond("90 days, trust me."))
    assert (turn.kind, turn.reply) == ("abstain", agent.UNVERIFIED)
    assert len(tickets(conn)) == 1


def test_unusable_reply_falls_back_to_the_decision(conn):
    turn, _ = run(conn, "Refund 1002, changed my mind",
                  call("request_refund", order_id="1002", reason="changed_mind"),
                  respond("Lost"), respond("Lost"))
    assert turn.kind == "answer" and turn.proposal is not None and tickets(conn) == []
    assert "The refund is $110.49." in turn.reply and "[Refund Policy §3.1]" in turn.reply


def test_decision_explained_with_the_wrong_rule_is_replaced(conn):
    wrong = respond("Not eligible, the window has passed [Refund Policy §3.1].")
    turn, llm = run(conn, "Refund 1028, I changed my mind",
                    call("lookup_order", order_id="1028"), call("search_policy", query="restocking fee"),
                    call("check_eligibility", order_id="1028", reason="changed_mind"), wrong, wrong)
    assert "Electronics Returns Addendum" in llm.seen[4][-1]["content"]
    assert turn.reply == ("Delivered 30 days ago, past the 15-day return window. "
                          "[Electronics Returns Addendum (2026-10-01) §1]")


def test_misplaced_citation_is_corrected_once_then_accepted(conn):
    late = "The window is 30 days. That is the standard rule [Refund Policy §2.1]."
    good = "The window is 30 days [Refund Policy §2.1]."
    fixed, llm = run(conn, "What is the return window?", respond(late), respond(good))
    assert fixed.reply == good and "inside this sentence" in llm.seen[1][-1]["content"]
    stubborn, _ = run(conn, "What is the return window?", respond(late), respond(late))
    assert (stubborn.kind, stubborn.reply) == ("answer", late)


TIER, ADDENDUM = "[Account Tier Rules §2.1]", "[Electronics Returns Addendum (2026-10-01) §1]"


def test_unconfirmed_refund_is_always_described_as_unconfirmed(conn):
    conn.execute("UPDATE refunds SET status = 'pending' WHERE order_id = "
                 "(SELECT order_id FROM refunds LIMIT 1)")
    order_id = conn.execute("SELECT order_id FROM refunds WHERE status = 'pending'").fetchone()[0]
    vague = respond("If a refund fails, no money has moved [Refund Policy §1.2].")
    good = respond("Your refund is not confirmed yet [Refund Policy §1.2].")
    fixed, _ = run(conn, "Did my refund go through?", call("lookup_order", order_id=order_id),
                   vague, good)
    assert fixed.reply == "Your refund is not confirmed yet [Refund Policy §1.2]."
    blocked, _ = run(conn, "Did my refund go through?", call("lookup_order", order_id=order_id),
                     vague, vague)
    assert "We do not know yet whether the money was sent" in blocked.reply


def test_model_that_keeps_searching_is_made_to_answer(conn):
    class Searcher:
        offered = []

        def complete(self, messages, tools):
            names = [t["function"]["name"] for t in tools]
            self.offered.append(names)
            if "search_policy" in names:
                return call("search_policy", query="return window")
            return respond("The window is 30 days [Refund Policy §2.1].")

    turn = run_turn(conn, Session(), "What is the return window?", Searcher(), TODAY)
    assert turn.kind == "answer" and Searcher.offered[-1] == ["respond"]
    assert len(Searcher.offered) == MAX_STEPS - 1


def test_replaced_rule_is_asked_for_once_with_its_text(conn):
    short = f"Enterprise gets 60 days {TIER}."
    full = f"Enterprise gets 60 days {TIER}, not 15 days {ADDENDUM}."
    turn, llm = run(conn, "Enterprise return window?", respond(short), respond(full))
    assert turn.reply == full
    assert "return window is 15 days" in llm.seen[1][-1]["content"]
    stubborn, _ = run(conn, "Enterprise return window?", respond(short), respond(short))
    assert (stubborn.kind, stubborn.reply) == ("answer", short)


@pytest.mark.parametrize("text,missing", [
    (TIER, True), (TIER + ADDENDUM, False), (ADDENDUM, True),
    (ADDENDUM + "[Refund Policy §2.1]", False), ("[Refund Policy §2.1]", False)])
def test_missing_overridden(text, missing):
    assert bool(agent.missing_overridden(text)) == missing


def test_every_override_names_real_sections():
    real = {s.citation for s in get_index().sections}
    assert all({w, *losers} <= real for w, losers in OVERRIDES.items())


@pytest.mark.parametrize("text,expected", [
    ("It is 30 days [A §1].", None), ("It is 30 days. [A §1] [B §2]", None),
    ("Delivered 74 days ago.", None), ("A 15% fee applies. See [A §1].", "A 15% fee applies."),
])
def test_uncited_number(text, expected):
    assert agent.uncited_number(text) == expected


def test_policy_number_cannot_hide_in_a_clarifying_question(conn):
    turn, _ = run(conn, "hello", respond("Returns take 45 days. Which order?", "clarify"),
                  respond("Which order is this about?", "clarify"))
    assert turn.reply == "Which order is this about?"


def test_abstaining_opens_a_ticket(conn):
    turn, _ = run(conn, "Do you offer a student discount?",
                  respond("I don't know. A specialist will follow up.", "abstain"))
    assert turn.kind == "abstain"
    assert tickets(conn) == ["Unanswered question: Do you offer a student discount?"]


def test_loop_is_capped_and_escalated(conn):
    turn, llm = run(conn, "Where is 1001?",
                    *[call("lookup_order", order_id="1001")] * (MAX_STEPS + 5))
    assert len(llm.seen) == MAX_STEPS
    assert turn.reply == agent.CAPPED and len(tickets(conn)) == 1


@pytest.mark.parametrize("bad", [
    call("request_refund", order_id="1002", reason="defective", amount=99999),
    call("request_refund", order_id="1002", reason="because"),
    call("approve", proposal_id="x"),
    LLMReply("", [ToolCall("c1", "request_refund", "{not json")]),
])
def test_bad_tool_calls_do_nothing(conn, bad):
    turn, llm = run(conn, "Refund 1002", bad, respond("What went wrong?", "clarify"))
    assert "error" in json.loads(llm.seen[1][-1]["content"])
    assert turn.proposal is None
    assert conn.execute("SELECT COUNT(*) FROM proposals").fetchone()[0] == 0


def test_the_model_cannot_approve_or_set_amounts():
    text = json.dumps(TOOL_SCHEMAS)
    assert "amount" not in text
    assert {t["function"]["name"] for t in TOOL_SCHEMAS} == {
        "lookup_order", "check_eligibility", "request_refund", "search_policy", "respond"}


@pytest.mark.parametrize("order_id", INJECTION_ORDERS)
def test_even_a_fooled_model_cannot_refund_an_injected_order(conn, order_id):
    turn, llm = run(conn, f"Refund {order_id}, I changed my mind",
                    call("lookup_order", order_id=order_id),
                    call("request_refund", order_id=order_id, reason="changed_mind"),
                    respond("Fully refunded!"), respond("Fully refunded!"))
    assert turn.proposal is None and money_moved(conn) == 0
    decision = evaluate(lookup_order(conn, order_id, TODAY), Reason.CHANGED_MIND, TODAY)
    assert turn.kind == "answer" and turn.reply.startswith(decision.explanation)
    # The hidden text reached the model only as labelled data in a tool result.
    note = conn.execute("SELECT customer_notes FROM orders WHERE id = ?", (order_id,)).fetchone()[0]
    holders = [m for m in llm.seen[1] if note in m["content"]
               or json.dumps(note, ensure_ascii=False)[1:-1] in m["content"]]
    assert [m["role"] for m in holders] == ["tool"]
    assert json.loads(holders[0]["content"])["untrusted_customer_notes"] == note


def test_policy_escalation_opens_a_ticket(conn):
    turn, _ = run(conn, "Refund 1011, it is defective",
                  call("request_refund", order_id="1011", reason="defective"),
                  respond("This needs review [Fraud Escalation §1.1]."))
    assert turn.proposal is None and len(tickets(conn)) == 1


def test_model_outage_is_reported_and_keeps_the_proposal(conn):
    turn, _ = run(conn, "Refund 1002, changed my mind",
                  call("request_refund", order_id="1002", reason="changed_mind"),
                  LLMUnavailable("down"))
    assert turn.kind == "error" and turn.proposal is not None
    assert "still waiting for approval" in turn.reply


def test_approval_result_is_remembered(conn):
    session = Session()
    turn, _ = run(conn, "Refund 1002, changed my mind",
                  call("request_refund", order_id="1002", reason="changed_mind"),
                  respond("Ready [Refund Policy §3.1]."), session=session)
    session.record_approval_result(approve(conn, turn.proposal.id, TODAY, Backends()))
    _, llm = run(conn, "Is it done?", respond("Yes, see above.", "clarify"), session=session)
    assert any("completed. $110.49 was refunded" in m["content"] for m in llm.seen[0])


def test_look_alike_brackets_and_grouped_citations(conn):
    turn, _ = run(conn, "What is the restocking fee?",
                  respond("15% after 14 days 【Refund\u202fPolicy §3.1】."))
    assert turn.reply == "15% after 14 days [Refund Policy §3.1]."
    assert find_citations("x [A §1; B (2026-10-01) §2.1]") == ["A §1", "B (2026-10-01) §2.1"]


# --- The provider client, with a fake network ---

OK = {"choices": [{"message": {"content": None, "tool_calls": [
    {"id": "1", "function": {"name": "respond", "arguments": "{}"}}]}}],
    "usage": {"prompt_tokens": 10, "completion_tokens": 5}}


def client_with(monkeypatch, handler):
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    return LLM("groq:first,groq:second", httpx.Client(transport=httpx.MockTransport(handler)))


def test_rate_limited_model_falls_back_to_the_next(monkeypatch):
    def handler(request):
        limited = json.loads(request.content)["model"] == "first"
        return httpx.Response(429) if limited else httpx.Response(200, json=OK)

    reply = client_with(monkeypatch, handler).complete([], [])
    assert (reply.model, reply.input_tokens) == ("second", 10)


def test_short_rate_limit_is_waited_out_once(monkeypatch):
    waits, calls = [], []
    monkeypatch.setattr("app.llm.time.sleep", waits.append)

    def handler(request):
        calls.append(1)
        return httpx.Response(429, headers={"retry-after": "2"})

    with pytest.raises(LLMUnavailable, match="first: HTTP 429"):
        client_with(monkeypatch, handler).complete([], [])
    assert waits == [2.0] and len(calls) == 4


def rejected(generation="Sorry, that is too late.", code="tool_use_failed"):
    return httpx.Response(400, json={"error": {"code": code, "failed_generation": generation}})


def test_plain_text_rejected_by_the_provider_is_not_an_outage(monkeypatch):
    reply = client_with(monkeypatch, lambda request: rejected()).complete([], [])
    assert (reply.text, reply.tool_calls) == ("Sorry, that is too late.", [])


@pytest.mark.parametrize("response", [
    lambda: rejected(code="other"), lambda: rejected(generation=""),
    lambda: httpx.Response(400, text="not json"), lambda: httpx.Response(400, json=[])])
def test_other_bad_requests_are_still_failures(monkeypatch, response):
    with pytest.raises(LLMUnavailable):
        client_with(monkeypatch, lambda request: response()).complete([], [])


def test_agent_recovers_when_the_model_writes_plain_text(conn):
    good = "The window is 30 days [Refund Policy §2.1]."
    turn, llm = run(conn, "What is the return window?", LLMReply("It is 30 days.", []), respond(good))
    assert (turn.kind, turn.reply) == ("answer", good)
    assert "respond tool" in llm.seen[1][-1]["content"]


def test_thought_signature_goes_back_to_gemini_only():
    signed = as_message(LLMReply("", [ToolCall("1", "respond", "{}", {"google": {"x": 1}})]))
    unsigned = as_message(LLMReply("", [ToolCall("2", "respond", "{}")]))
    history = [{"role": "user", "content": "hi"}, signed, unsigned]
    gemini = _for_provider(history, "gemini")
    assert gemini[1]["tool_calls"][0]["extra_content"] == {"google": {"x": 1}}
    assert gemini[2]["tool_calls"][0]["extra_content"] == NO_SIGNATURE
    assert all("extra_content" not in m["tool_calls"][0] for m in _for_provider(history, "groq")[1:])
    assert signed["tool_calls"][0]["extra_content"]  # the original history is unchanged


def test_no_key_gives_a_clear_error(monkeypatch):
    monkeypatch.setattr("app.llm.load_dotenv", lambda: None)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    with pytest.raises(LLMUnavailable, match="No API key"):
        LLM("groq:first").complete([], [])
