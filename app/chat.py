"""Try the agent in a terminal: python -m app.chat (uses a fresh in-memory database).

Add --chaos to turn on Chaos Mode.
"""
import sys

from app.agent import Session, run_turn
from app.backends import get_backends
from app.clock import business_today
from app.db import connect
from app.llm import LLM
from app.refunds import approve, decline, dollars
from app.seed import seed

if __name__ == "__main__":
    conn, session, llm, today = connect(), Session(), LLM(), business_today()
    seed(conn)
    print("Type a message, or 'quit' to stop.")
    while (message := input("\nYou: ").strip()) != "quit":
        if not message:
            continue
        turn = run_turn(conn, session, message, llm, today)
        print(f"\nAgent ({turn.kind}): {turn.reply}")
        for step in turn.trace:
            if step["step"] == "tool":
                print(f"  - {step['tool']} {step['arguments']}")
            elif "error" in step:
                print(f"  - model error: {step['error']}")
        if turn.proposal:
            question = (f"\nApprove a refund of {dollars(turn.proposal.amount_cents)} for order "
                        f"{turn.proposal.order_id} ({turn.proposal.reason.value})? [y/n] ")
            if input(question).strip().lower() == "y":
                result = approve(conn, turn.proposal.id, today, get_backends("--chaos" in sys.argv))
            else:
                result = decline(conn, turn.proposal.id)
            session.record_approval_result(result)
            print(result.message)
