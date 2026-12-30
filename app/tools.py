"""The tools the model can call. Arguments are validated before anything runs.

Approving a refund is deliberately not a tool: only a person's click can do that.
"""
import sqlite3
from datetime import date
from enum import StrEnum

from pydantic import BaseModel, Field

from app.db import lookup_order
from app.escalations import escalate
from app.knowledge import search_policy
from app.llm import tool_schema
from app.models import Decision, Outcome, Proposal, Reason, RefundStatus, SearchResult, Strict
from app.refunds import dollars, request_refund
from app.rules import C_ONE_REFUND, evaluate


class LookupArgs(Strict):
    order_id: str = Field(description="Order number given by the user, e.g. 1002")


class RefundArgs(Strict):
    order_id: str = Field(description="Order number given by the user")
    reason: Reason = Field(description="The reason the user gave. Never guess it.")


class SearchArgs(Strict):
    query: str = Field(description="Key words to look for in the policies")


class Kind(StrEnum):
    ANSWER = "answer"    # states policy or a decision, needs citations
    CLARIFY = "clarify"  # asks for missing details, or small talk
    ABSTAIN = "abstain"  # the policies do not say, so hand over to a person


class RespondArgs(Strict):
    kind: Kind
    message: str = Field(min_length=1, description="The reply, with inline citations such as "
                                                   "[Refund Policy §2.1]")


TOOL_ARGS: dict[str, type[BaseModel]] = {
    "lookup_order": LookupArgs, "check_eligibility": RefundArgs,
    "request_refund": RefundArgs, "search_policy": SearchArgs, "respond": RespondArgs,
}
TOOL_SCHEMAS = [tool_schema(name, description, TOOL_ARGS[name]) for name, description in {
    "lookup_order": "Get an order's details and delivery status.",
    "check_eligibility": "Find out if a refund is allowed and how much. Changes nothing.",
    "request_refund": "Prepare a refund for approval when the user wants one. A person must "
                      "click Approve before any money moves.",
    "search_policy": "Search the policies when the sections you have do not answer the question.",
    "respond": "Send the reply to the user. This ends your turn.",
}.items()]


# Spelled out, because a model shown only "pending" told a user that no money had moved.
REFUND_STATUS_TEXT = {
    None: "none",
    RefundStatus.COMPLETED: "completed",
    RefundStatus.PENDING: "unconfirmed: it is not known whether the money was sent. "
                          "A support specialist is checking.",
}


class ToolResult(BaseModel):
    content: dict                      # what the model sees
    citations: list[str] = []          # sections the model may now cite
    proposal: Proposal | None = None
    summary: str | None = None         # the decision in words written by code, not the model
    unconfirmed: bool = False          # the order has a refund that may or may not have been paid


def describe_search(result: SearchResult) -> dict:
    return {"match": result.match.value, "sections": [
        {"citation": hit.section.citation, "heading": hit.section.heading,
         "text": hit.section.text} for hit in result.hits]}


def _describe_decision(decision: Decision) -> dict:
    """Amounts are ready-made text, so the model never converts or calculates."""
    result = {"outcome": decision.outcome.value, "explanation": decision.explanation,
              "citations": decision.citations}
    if decision.outcome is Outcome.ELIGIBLE:
        result |= {"refund": dollars(decision.refund_cents),
                   "restocking_fee": dollars(decision.restocking_fee_cents),
                   "shipping_refunded": dollars(decision.shipping_refunded_cents),
                   "shipment_will_be_cancelled": decision.cancel_shipment_first}
    return result


def _summarise(decision: Decision, waiting: bool = False) -> str:
    """A safe reply built only from the rules engine, for when the model cannot write one."""
    text = decision.explanation
    if decision.outcome is Outcome.ELIGIBLE:
        text += f" The refund is {dollars(decision.refund_cents)}."
    if waiting:
        text += " It is waiting for a person to approve it."
    if decision.outcome is Outcome.ESCALATE:
        text += " A support specialist must review it."
    return f"{text} " + " ".join(f"[{citation}]" for citation in decision.citations)


def _unconfirmed_text(order_id: str) -> str:
    return (f"The refund for order {order_id} is not confirmed. We do not know yet whether the "
            "money was sent. A support specialist is checking, and no second refund can be made "
            f"meanwhile. [{C_ONE_REFUND}]")


def _not_found(order_id: str) -> ToolResult:
    return ToolResult(content={"error": f"There is no order {order_id!r}. Ask the user to check."})


def run_tool(conn: sqlite3.Connection, name: str, args: BaseModel, today: date) -> ToolResult:
    if isinstance(args, SearchArgs):
        found = search_policy(args.query)
        return ToolResult(content=describe_search(found),
                          citations=[hit.section.citation for hit in found.hits])

    order = lookup_order(conn, args.order_id, today)
    if order is None:
        return _not_found(args.order_id)

    if name == "lookup_order":
        unconfirmed = order.refund_status is RefundStatus.PENDING
        return ToolResult(unconfirmed=unconfirmed, citations=[C_ONE_REFUND] if unconfirmed else [],
                          summary=_unconfirmed_text(order.order_id) if unconfirmed else None,
                          content={
            "order_id": order.order_id, "customer": order.customer_name, "tier": order.tier,
            "region": order.region, "product": order.product, "category": order.category,
            "final_sale": order.final_sale, "item_price": dollars(order.item_cents),
            "shipping_fee": dollars(order.shipping_cents), "placed_on": str(order.placed_on),
            "shipment_status": order.shipment_status, "promised_on": str(order.promised_on),
            "delivered_on": str(order.delivered_on) if order.delivered_on else None,
            "refund_status": REFUND_STATUS_TEXT[order.refund_status],
            # Customer-written text travels only here, labelled, inside JSON.
            "untrusted_customer_notes": order.customer_notes})

    if name == "check_eligibility":
        decision = evaluate(order, args.reason, today)
        return ToolResult(content=_describe_decision(decision), citations=decision.citations,
                          summary=_summarise(decision))

    if name == "request_refund":
        request = request_refund(conn, order.order_id, args.reason, today)
        content = _describe_decision(request.decision)
        if request.proposal:
            content["status"] = "Waiting for a person to click Approve. Nothing is refunded yet."
        elif request.decision.outcome is Outcome.ESCALATE:
            escalate(conn, order.order_id, f"Refund requested ({args.reason.value}): "
                                           f"{request.decision.explanation}", today)
            content["status"] = "A ticket was opened for a support specialist."
        return ToolResult(content=content, citations=request.decision.citations,
                          proposal=request.proposal,
                          summary=_summarise(request.decision, bool(request.proposal)))

    raise ValueError(f"Unknown tool {name}")
