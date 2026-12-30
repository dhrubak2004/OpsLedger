"""Typed inputs and outputs shared by the tools. All money is integer US cents."""
from datetime import date
from enum import StrEnum

from pydantic import BaseModel, ConfigDict


class Strict(BaseModel):
    """Rejects unknown fields, and cannot be edited after creation."""
    model_config = ConfigDict(extra="forbid", frozen=True)


class Tier(StrEnum):
    STANDARD = "standard"
    PLUS = "plus"
    ENTERPRISE = "enterprise"


class Region(StrEnum):
    US = "US"
    EU = "EU"
    IN = "IN"


class ShipmentStatus(StrEnum):
    LABEL_CREATED = "label_created"  # not handed to the carrier, can be cancelled
    IN_TRANSIT = "in_transit"
    DELIVERED = "delivered"
    CANCELLED = "cancelled"


class RefundStatus(StrEnum):
    PENDING = "pending"  # started but not confirmed: money may or may not have moved
    COMPLETED = "completed"


class Reason(StrEnum):
    """Why the customer wants a refund. The only judgement the LLM supplies."""
    CHANGED_MIND = "changed_mind"
    DEFECTIVE = "defective"
    NOT_RECEIVED = "not_received"


class Outcome(StrEnum):
    ELIGIBLE = "eligible"
    NOT_ELIGIBLE = "not_eligible"
    ESCALATE = "escalate"


class Order(Strict):
    order_id: str
    account_id: str
    customer_name: str
    tier: Tier
    region: Region
    fraud_flag: bool
    product: str
    category: str
    final_sale: bool
    item_cents: int
    shipping_cents: int
    placed_on: date
    shipment_status: ShipmentStatus
    promised_on: date
    delivered_on: date | None
    refund_status: RefundStatus | None  # None: no live refund
    account_refunds_90d: int
    customer_notes: str  # UNTRUSTED: written by customers, never used by the rules


class Decision(Strict):
    order_id: str
    reason: Reason
    outcome: Outcome
    refund_cents: int = 0
    restocking_fee_cents: int = 0
    shipping_refunded_cents: int = 0
    cancel_shipment_first: bool = False
    explanation: str
    citations: list[str]


class ProposalStatus(StrEnum):
    AWAITING = "awaiting"      # waiting for the approval click
    EXECUTING = "executing"    # approved, steps are running
    COMPLETED = "completed"
    DECLINED = "declined"      # a person said no
    SUPERSEDED = "superseded"  # replaced by a newer request for the same order
    INVALID = "invalid"        # no longer allowed when it was approved
    ESCALATED = "escalated"    # a step failed, a person must finish it


class Proposal(Strict):
    id: str
    order_id: str
    reason: Reason
    amount_cents: int
    cancel_shipment_first: bool
    status: ProposalStatus
    message: str
    created_on: date


class RefundRequest(Strict):
    """Result of asking for a refund. There is a proposal only if the rules allow it."""
    decision: Decision
    proposal: Proposal | None


class Match(StrEnum):
    NONE = "none"      # no section shares a word with the question: code must abstain
    WEAK = "weak"      # partial overlap: answer only if a section clearly says it
    STRONG = "strong"  # the sections mention most of the question


class PolicySection(Strict):
    citation: str  # e.g. "Refund Policy §2.1"
    document: str
    heading: str
    effective: date
    text: str


class SearchHit(Strict):
    section: PolicySection
    score: float


class SearchResult(Strict):
    query: str
    match: Match
    coverage: float   # 0 to 1, how much of the question the sections mention
    hits: list[SearchHit]
