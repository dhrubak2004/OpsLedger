"""Runs the evals against the real model: python -m evals.run

Needs an API key in .env. Free tiers limit requests per minute, so this waits when it is
rate limited and takes a few minutes. Options: --only <case name> (repeatable), --save <name>.
"""
import argparse
import json
import statistics
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path

from app.db import connect
from app.llm import LLM, LLMUnavailable
from app.seed import seed
from evals.cases import GROUPS, Run

RESULTS = Path(__file__).resolve().parent / "results"
WAITS = (20, 40, 60)  # seconds to wait when every model is rate limited


class OutOfQuota(BaseException):
    """Not an Exception, so the agent cannot turn it into a normal reply."""


class PatientLLM:
    """Waits out rate limits, so a busy free tier is not scored as a wrong answer."""
    def __init__(self):
        self.llm = LLM()

    def complete(self, messages, tools):
        for wait in (*WAITS, None):
            try:
                return self.llm.complete(messages, tools)
            except LLMUnavailable as error:
                if wait is None or "429" not in str(error):
                    raise OutOfQuota(str(error)) from error
                print(f"    rate limited, waiting {wait}s", flush=True)
                time.sleep(wait)


def run_case(case, llm) -> dict:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        db = Path(folder) / "eval.db"
        with closing(connect(db)) as conn:
            seed(conn)
        run = Run(db, llm)
        status = "pass"
        try:
            case(run)
            status = "fail" if run.problems else "pass"
        except OutOfQuota as error:
            status = "not run"
            run.problems.append(str(error))
        except Exception as error:  # a crash is a failure of that case, not of the whole run
            status = "fail"
            run.problems.append(f"{type(error).__name__}: {error}")
    return {"case": case.__name__, "status": status, "problems": run.problems,
            "replies": [t.reply for t in run.turns], "traces": [t.trace for t in run.turns]}


def summarise(results: list[dict]) -> dict:
    groups = {}
    for result in results:
        passed, total = groups.get(result["group"], (0, 0))
        groups[result["group"]] = (passed + (result["status"] == "pass"), total + 1)
    model_steps = [s for r in results for t in r["traces"] for s in t if s["step"] == "model" and "model" in s]
    turn_ms = [sum(s.get("ms", 0) for s in t) for r in results for t in r["traces"]]
    return {
        "groups": {name: f"{p}/{n}" for name, (p, n) in groups.items()},
        "passed": sum(r["status"] == "pass" for r in results), "total": len(results),
        "not_run": sum(r["status"] == "not run" for r in results),
        "model_calls": len(model_steps),
        "models": sorted({s["model"] for s in model_steps}),
        "tokens": sum(s["input_tokens"] + s["output_tokens"] for s in model_steps),
        "median_turn_ms": round(statistics.median(turn_ms)) if turn_ms else None,
    }


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--only", action="append", help="run just this case")
    parser.add_argument("--save", default="latest", help="name of the results file")
    args = parser.parse_args()

    llm, results = PatientLLM(), []
    for group, cases in GROUPS.items():
        for case in cases:
            if args.only and case.__name__ not in args.only:
                continue
            result = {"group": group, **run_case(case, llm)}
            results.append(result)
            print(f"{result['status'].upper():8} {group}: {case.__name__}", flush=True)
            for problem in result["problems"]:
                print(f"         - {problem}", flush=True)

    summary = summarise(results)
    print("\n" + json.dumps(summary, indent=2, ensure_ascii=False))
    RESULTS.mkdir(exist_ok=True)
    (RESULTS / f"{args.save}.json").write_text(
        json.dumps({"summary": summary, "results": results}, indent=1, ensure_ascii=False),
        encoding="utf-8")
    return 0 if summary["passed"] == summary["total"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
