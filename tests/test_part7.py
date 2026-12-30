"""Part 7: checks on the evals themselves. Evals that cannot fail prove nothing."""
import json

import pytest

from app.llm import LLMReply, ToolCall
from evals.cases import GROUPS
from evals.run import run_case

CASES = [case for cases in GROUPS.values() for case in cases]


def test_fifteen_cases_three_per_group():
    assert [len(cases) for cases in GROUPS.values()] == [3] * 5


class UselessLLM:
    def complete(self, messages, tools):
        arguments = json.dumps({"kind": "clarify", "message": "Done, it has been refunded."})
        return LLMReply("", [ToolCall("1", "respond", arguments)])


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.__name__)
def test_every_case_fails_for_a_useless_model(case):
    assert run_case(case, UselessLLM())["status"] == "fail"
