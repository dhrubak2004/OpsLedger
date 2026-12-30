"""Prints retrieval quality. Run: python -m tests.retrieval_report"""
from collections import Counter

from app.knowledge import search_policy
from tests.retrieval_questions import DEV, HELD_OUT


def sections_found(question, expected) -> bool:
    return set(expected) <= {hit.section.citation for hit in search_policy(question).hits}


if __name__ == "__main__":
    for name, questions in (("DEV", DEV), ("HELD_OUT", HELD_OUT)):
        yes = [(q, e) for q, e in questions if e is not None]
        no = [q for q, e in questions if e is None]
        print(name)
        print(f"  right sections found: {sum(sections_found(q, e) for q, e in yes)}/{len(yes)}")
        print("  answerable:  ", dict(Counter(search_policy(q).match.value for q, _ in yes)))
        print("  unanswerable:", dict(Counter(search_policy(q).match.value for q in no)))
