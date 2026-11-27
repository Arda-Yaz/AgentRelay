"""Score the local decision-brief MVP through the CLI."""

import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory


ROOT = Path(__file__).resolve().parents[1]
ACTOR = "evaluation"
RATIONALE = "Fixed decision for the evaluation fixture"


def evaluate(case: dict, fixtures: dict, directory: Path) -> dict[str, bool]:
    run_id = case["id"]
    database = directory / "runs.sqlite3"

    def cli(*args: str) -> dict | list:
        completed = subprocess.run(
            [sys.executable, "-m", "agentrelay", "--store", str(database), *args],
            cwd=ROOT, capture_output=True, text=True, timeout=45,
        )
        if completed.returncode:
            raise RuntimeError(f"{args[0]} exited {completed.returncode}: {completed.stderr.strip()}")
        return json.loads(completed.stdout)

    request = fixtures["request"]
    evidence = {item["id"]: item for item in request["evidence"]}
    request_file = directory / f"{run_id}.json"
    request_file.write_text(json.dumps({
        **request, "evidence": [evidence[key] for key in case["evidence_ids"]],
    }), encoding="utf-8")
    started = cli("start", str(request_file), "--run-id", run_id)
    pending = cli("show", run_id)
    decision = case.get("decision")
    output_valid = started == pending and pending["result"] is None
    if decision:
        candidate = pending["draft"]
        approval = cli(
            "decide", run_id, decision, "--version", str(pending["version"]),
            "--actor", ACTOR, "--rationale", RATIONALE,
        )
        final = cli("show", run_id)
        expected_draft = {"findings": fixtures["expected_findings"]}
        expected_evidence = [
            {**evidence[key], "alternative": finding["alternative"]}
            for finding in fixtures["expected_findings"] for key in finding["evidence_ids"]
        ]
        output_valid = (
            output_valid and approval == final and pending["phase"] == "awaiting_approval"
            and candidate == expected_draft and final["evidence"] == expected_evidence
            and final["request"]["question"] == request["question"]
            and final["result"] == (expected_draft if decision == "approve" else None)
        )
        task_complete = final["approval"] == {
            "checkpoint": pending["version"], "approved": decision == "approve",
            "actor": ACTOR, "rationale": RATIONALE,
        }
    else:
        final = pending
        output_valid = output_valid and final["draft"] is None and final["approval"] is None
        failure = final["failure"] or {}
        task_complete = (
            failure.get("code") == "insufficient_evidence"
            and failure.get("phase") == "research"
            and failure.get("missing_alternatives") == case["missing_alternatives"]
        )

    trace = cli("trace", run_id)
    phases = [event["phase"] for event in trace]
    routing = (
        [[event["kind"], event["phase"]] for event in trace] == case["route"]
        and {event["run_id"] for event in trace} == {run_id}
        and [event["version"] for event in trace] == list(range(final["version"] + 1))
        and [event["previous_phase"] for event in trace] == [None, *phases[:-1]]
        and phases[-1] == final["phase"] == case["phase"]
    )
    return {"routing": routing, "output_validity": output_valid, "task_completion": task_complete}


def main() -> int:
    fixture_path = Path(__file__).with_name("cases.json")
    fixtures = json.loads(fixture_path.read_text(encoding="utf-8"))
    results = []
    with TemporaryDirectory() as temporary:
        for case in fixtures["cases"]:
            try:
                checks = evaluate(case, fixtures, Path(temporary))
                results.append({"id": case["id"], **checks, "passed": all(checks.values())})
            except (KeyError, TypeError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
                results.append({"id": case["id"], "passed": False, "error": str(error)})
    passed = sum(result["passed"] for result in results)
    print(json.dumps({"passed": passed, "total": len(results), "cases": results}, indent=2))
    return 0 if results and passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
