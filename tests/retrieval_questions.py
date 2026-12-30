"""Labelled questions. Answerable ones list every section that must be retrieved.

DEV is for tuning the search. HELD_OUT is only for checking it: do not tune against it.
"""
DEV = [
    ("How many days do I have to return something?", ["Refund Policy §2.1"]),
    ("Is there a restocking fee after 14 days?", ["Refund Policy §3.1"]),
    ("What is the return window for electronics for an Enterprise account?",
     ["Account Tier Rules §2.1", "Electronics Returns Addendum (2026-10-01) §1"]),
    ("Can I return a clearance item that arrived broken?", ["Refund Policy §4.1"]),
    ("I live in Germany, how long do I have to return a tablet?", ["Regional Exceptions §1.1"]),
    ("My parcel is late, when does it count as lost?", ["Shipping and SLA §3.1"]),
    ("How long does a card refund take?", ["Payments and Refund Timelines §2.1"]),
    ("Does the warranty cover water damage?", ["Warranty Policy §2.2"]),
    ("Do you offer a student discount?", None),
    ("Can I pay with Bitcoin?", None),
    ("What are your store opening hours?", None),
    ("Do you match competitor prices?", None),
    ("Can I buy a gift card?", None),
    ("Who is the CEO of the company?", None),
    ("Do you ship to Brazil by drone?", None),
    ("How do I reset my password?", None),
]
HELD_OUT = [
    ("Do Enterprise customers pay the restocking fee?",
     ["Account Tier Rules §2.2", "Refund Policy §3.1"]),
    ("I bought headphones in November 2026, what is the return window?",
     ["Electronics Returns Addendum (2026-10-01) §1"]),
    ("Can I cancel before the parcel ships?", ["Order Cancellation Policy §1.1"]),
    ("Can the refund go to a different card?", ["Payments and Refund Timelines §1.1"]),
    ("The carrier says delivered but I never received it", ["Shipping and SLA §3.2"]),
    ("Will I get my shipping fee back if I change my mind?", ["Refund Policy §3.3"]),
    ("How long is the warranty?", ["Warranty Policy §1.1"]),
    ("Can an order be refunded twice?", ["Refund Policy §1.2"]),
    ("Do you have a loyalty points programme?", None),
    ("Can I trade in my old laptop?", None),
    ("Do you provide installation at home?", None),
    ("Is the backpack vegan?", None),
    ("Are you hiring software engineers?", None),
    ("Can I return an item to a physical shop?", None),
    ("What is the carbon footprint of delivery?", None),
    ("Do you offer an extended warranty for purchase?", None),
]
