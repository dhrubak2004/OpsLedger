"""Tool 2: the eligibility engine.

Pure Python: no LLM, no database, no clock. The same order, reason and date always give
the same decision. It never reads customer_notes, so text hidden there cannot change it.

Checks run from most to least important, and the first one that applies decides.
"""
from datetime import date

from app.models import Decision, Order, Outcome, Reason, Region, ShipmentStatus, Tier

# --- Policy numbers. The documents in the knowledge base must say the same thing. ---
RETURN_DAYS = 30
RETURN_DAYS_ENTERPRISE = 60
RETURN_DAYS_ELECTRONICS = 15               # from the addendum
ADDENDUM_EFFECTIVE = date(2026, 10, 1)     # orders placed on or after this date
FREE_RETURN_DAYS = 14
RESTOCKING_PERCENT = 15
WARRANTY_DAYS = 365
LOST_AFTER_DAYS = 10
MAX_REFUNDS_90D = 3
MANAGER_REVIEW_CENTS = 100_000             # $1,000

# --- Citations: document and section. ---
C_ONE_REFUND = "Refund Policy §1.2"
C_WINDOW = "Refund Policy §2.1"
C_FEE = "Refund Policy §3.1"
C_DEFECTIVE = "Refund Policy §3.2"
C_SHIPPING_FEE = "Refund Policy §3.3"
C_FINAL_SALE = "Refund Policy §4.1"
C_ADDENDUM = "Electronics Returns Addendum (2026-10-01) §1"
C_TIER_WINDOW = "Account Tier Rules §2.1"
C_TIER_FEE = "Account Tier Rules §2.2"
C_REGION_EU = "Regional Exceptions §1.1"
C_WARRANTY = "Warranty Policy §1.1"
C_CANCEL = "Order Cancellation Policy §1.1"
C_LOST = "Shipping and SLA §3.1"
C_DISPUTED = "Shipping and SLA §3.2"
C_FRAUD_FLAG = "Fraud Escalation §1.1"
C_FRAUD_COUNT = "Fraud Escalation §1.2"
C_HIGH_VALUE = "Fraud Escalation §2.1"

# Each rule on the left replaces the rules on the right when it applies.
OVERRIDES = {
    C_TIER_WINDOW: (C_ADDENDUM, C_WINDOW),
    C_TIER_FEE: (C_FEE,),
    C_REGION_EU: (C_ADDENDUM,),
    C_ADDENDUM: (C_WINDOW,),
}


def restocking_fee(item_cents: int) -> int:
    """15% of the item price, rounded half up to a whole cent, using integers only."""
    return (item_cents * RESTOCKING_PERCENT + 50) // 100


def return_window(order: Order) -> tuple[int, list[str]]:
    """Days allowed for a change-of-mind return. This is where conflicts are settled:
    Enterprise tier beats the addendum, the EU is exempt from it, and otherwise
    the addendum beats the older 30-day rule."""
    if order.tier is Tier.ENTERPRISE:
        return RETURN_DAYS_ENTERPRISE, [C_TIER_WINDOW]
    if order.category == "electronics" and order.placed_on >= ADDENDUM_EFFECTIVE:
        if order.region is Region.EU:
            return RETURN_DAYS, [C_WINDOW, C_REGION_EU]
        return RETURN_DAYS_ELECTRONICS, [C_ADDENDUM]
    return RETURN_DAYS, [C_WINDOW]


def evaluate(order: Order, reason: Reason, today: date) -> Decision:
    def decide(outcome: Outcome, explanation: str, citations: list[str], **amounts) -> Decision:
        return Decision(order_id=order.order_id, reason=reason, outcome=outcome,
                        explanation=explanation, citations=citations, **amounts)

    def refuse(explanation: str, *citations: str) -> Decision:
        return decide(Outcome.NOT_ELIGIBLE, explanation, list(citations))

    def escalate(explanation: str, *citations: str) -> Decision:
        return decide(Outcome.ESCALATE, explanation, list(citations))

    def approve(explanation: str, *citations: str, fee: int = 0,
                refund_shipping: bool = True, cancel_first: bool = False) -> Decision:
        shipping = order.shipping_cents if refund_shipping else 0
        total = order.item_cents - fee + shipping
        if total > MANAGER_REVIEW_CENTS:
            return escalate("The refund is above $1,000, so a manager must review it.",
                            C_HIGH_VALUE, *citations)
        return decide(Outcome.ELIGIBLE, explanation, list(citations), refund_cents=total,
                      restocking_fee_cents=fee, shipping_refunded_cents=shipping,
                      cancel_shipment_first=cancel_first)

    # 1. Never refund twice.
    if order.refund_status:
        return refuse(f"This order already has a {order.refund_status.value} refund.",
                      C_ONE_REFUND)

    # 2. Fraud checks come before any policy that could approve.
    if order.fraud_flag:
        return escalate("The account is flagged for fraud review.", C_FRAUD_FLAG)
    if order.account_refunds_90d >= MAX_REFUNDS_90D:
        return escalate(f"The account has had {order.account_refunds_90d} refunds in 90 days.",
                        C_FRAUD_COUNT)

    # 3. Not delivered yet.
    if order.shipment_status is ShipmentStatus.LABEL_CREATED:
        return approve("The order has not shipped, so it can be cancelled for a full refund.",
                       C_CANCEL, cancel_first=True)
    if order.shipment_status is ShipmentStatus.CANCELLED:
        return approve("The shipment was cancelled, so a full refund is due.", C_CANCEL)
    if order.shipment_status is ShipmentStatus.IN_TRANSIT:
        days_late = (today - order.promised_on).days
        if days_late > LOST_AFTER_DAYS:
            return approve(f"The parcel is {days_late} days late and counts as lost.", C_LOST)
        return refuse("The parcel is still in transit. It counts as lost only when it is more "
                      f"than {LOST_AFTER_DAYS} days past the promised date.", C_LOST)

    # 4. Delivered.
    days = (today - order.delivered_on).days
    if reason is Reason.NOT_RECEIVED:
        return escalate("The carrier shows this order as delivered, so a person must "
                        "investigate.", C_DISPUTED)

    if reason is Reason.DEFECTIVE:  # beats final sale, the return window and the fee
        if days > WARRANTY_DAYS:
            return refuse(f"Delivered {days} days ago, past the {WARRANTY_DAYS}-day warranty.",
                          C_WARRANTY)
        return approve("The item is defective and under warranty, so the refund is full "
                       "with no restocking fee.", C_DEFECTIVE, C_WARRANTY)

    if order.final_sale:
        return refuse("Final sale items can only be returned if defective.", C_FINAL_SALE)

    window, window_citations = return_window(order)
    if days > window:
        return refuse(f"Delivered {days} days ago, past the {window}-day return window.",
                      *window_citations)

    if days <= FREE_RETURN_DAYS:
        return approve(f"Returned within {FREE_RETURN_DAYS} days, so no restocking fee applies. "
                       "The shipping fee is not refunded.",
                       *window_citations, C_FEE, C_SHIPPING_FEE, refund_shipping=False)
    if order.tier is Tier.ENTERPRISE:
        return approve("Enterprise accounts pay no restocking fee. "
                       "The shipping fee is not refunded.",
                       *window_citations, C_TIER_FEE, C_SHIPPING_FEE, refund_shipping=False)
    return approve(f"Returned after {FREE_RETURN_DAYS} days, so a {RESTOCKING_PERCENT}% "
                   "restocking fee applies. The shipping fee is not refunded.",
                   *window_citations, C_FEE, C_SHIPPING_FEE,
                   fee=restocking_fee(order.item_cents), refund_shipping=False)
