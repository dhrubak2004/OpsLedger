"""Part 2: the policy documents, search, and agreement between documents and code."""
import re

import pytest

from app import rules
from app.knowledge import load_sections, search_policy
from app.models import Match
from tests.retrieval_questions import DEV, HELD_OUT
from tests.retrieval_report import sections_found

SECTIONS = {s.citation: s for s in load_sections()}
CODE_CITATIONS = [v for k, v in vars(rules).items() if k.startswith("C_")]
ALL_QUESTIONS = DEV + HELD_OUT


def test_ten_documents_with_unique_citations():
    assert len({s.document for s in SECTIONS.values()}) == 10
    assert len(SECTIONS) == len(load_sections())


@pytest.mark.parametrize("citation", CODE_CITATIONS)
def test_every_citation_in_the_rules_exists(citation):
    assert citation in SECTIONS


@pytest.mark.parametrize("citation,expected", [
    (rules.C_WINDOW, f"{rules.RETURN_DAYS} days"),
    (rules.C_TIER_WINDOW, f"{rules.RETURN_DAYS_ENTERPRISE} days"),
    (rules.C_ADDENDUM, f"{rules.RETURN_DAYS_ELECTRONICS} days"),
    (rules.C_ADDENDUM, f"{rules.ADDENDUM_EFFECTIVE.day} {rules.ADDENDUM_EFFECTIVE:%B %Y}"),
    (rules.C_REGION_EU, f"{rules.RETURN_DAYS}-day"),
    (rules.C_FEE, f"{rules.FREE_RETURN_DAYS} days"),
    (rules.C_FEE, f"{rules.RESTOCKING_PERCENT}%"),
    (rules.C_WARRANTY, f"{rules.WARRANTY_DAYS}-day"),
    (rules.C_LOST, f"{rules.LOST_AFTER_DAYS} days"),
    (rules.C_FRAUD_COUNT, f"{rules.MAX_REFUNDS_90D} or more"),
    (rules.C_HIGH_VALUE, f"${rules.MANAGER_REVIEW_CENTS // 100:,}"),
])
def test_documents_and_code_state_the_same_numbers(citation, expected):
    assert re.search(rf"(?<!\d){re.escape(expected)}", SECTIONS[citation].text)


@pytest.mark.parametrize("question,expected", [q for q in ALL_QUESTIONS if q[1]])
def test_right_sections_are_retrieved(question, expected):
    assert sections_found(question, expected)


@pytest.mark.parametrize("question", [q for q, expected in ALL_QUESTIONS if expected is None])
def test_unanswerable_questions_are_never_a_strong_match(question):
    assert search_policy(question).match != Match.STRONG


@pytest.mark.parametrize("query", ["", "???", "quantum blockchain zebra"])
def test_no_overlap_means_no_match(query):
    result = search_policy(query)
    assert (result.match, result.hits) == (Match.NONE, [])
