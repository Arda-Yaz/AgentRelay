"""Exercise the provider workflow and score each decision-brief criterion."""

import argparse
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread


ROOT = Path(__file__).resolve().parents[1]
REQUEST = {
    "question": "Which cache should the prototype adopt?",
    "alternatives": ["Cache A", "Cache B"],
    "evidence": [
        {"id": "a-latency", "alternative": "Cache A", "observation": "Latency fell by 40%.", "source": "Load test"},
        {"id": "a-errors", "alternative": "Cache A", "observation": "Errors doubled under bursts.", "source": "Burst test"},
        {"id": "b-stability", "alternative": "Cache B", "observation": "Errors stayed stable under bursts.", "source": "Burst test"},
    ],
}
FINDINGS = [
    {"alternative": "Cache A", "summary": "Latency fell by 40%, but burst errors doubled.",
     "evidence_ids": ["a-latency", "a-errors"]},
    {"alternative": "Cache B", "summary": "The error rate stayed stable under bursts.",
     "evidence_ids": ["b-stability"]},
]

FIXTURE_CLAIMS = {
    "latency fell by 40%": "a-latency",
    "burst errors doubled": "a-errors",
    "the error rate stayed stable under bursts": "b-stability",
}


def completion(findings: list[dict]) -> dict:
    return {
        "choices": [{"message": {"content": json.dumps({"findings": findings})}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 120, "completion_tokens": 45},
    }


@contextmanager
def fake_provider(respond):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            status, body = respond(request) if self.path == "/v1/chat/completions" else (404, {})
            data = json.dumps(body).encode("utf-8")
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except ConnectionError:
                pass

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            yield str(server.server_port)
        finally:
            server.shutdown()
            thread.join()


def covers_observations(first: str, second: str) -> bool:
    latency_drop = r"(?:latency.{0,25}(?:fell|fall|drop|decreas|reduc|improv)|(?:lower|reduc|cut).{0,25}latency)"
    error_increase = (
        r"(?:errors?|failures?).{0,25}(?:doubl|twice|2x|2×|(?:rose|increas).{0,12}100%)"
        r"|(?:doubl|twice|2x|2×).{0,25}(?:errors?|failures?)"
    )
    error_stability = (
        r"(?:errors?|failures?).{0,25}(?:stable|steady|unchang|constant)"
        r"|(?:stable|steady|unchang|constant).{0,25}(?:errors?|failures?)"
    )
    def contains_observation(text: str, pattern: str, *, quantity: str = "") -> bool:
        clauses = re.split(r"[.!?;]|\b(?:but|however|whereas|while)\b", text)
        return any(
            quantity in clause and re.search(pattern, clause)
            and not re.search(r"\b(?:no|not|never|\w+n['’]t)\b", clause)
            for clause in clauses
        )

    first, second = first.casefold(), second.casefold()
    return (
        contains_observation(first, latency_drop, quantity="40%")
        and "burst" in first and contains_observation(first, error_increase)
        and "burst" in second and contains_observation(second, error_stability)
    )


def score_fixture_claims(findings: list[dict]) -> dict[str, bool]:
    """Score the labeled prose of this synthetic fixture."""
    covered = set()
    supported = correctly_cited = True
    owner = {item["id"]: item["alternative"] for item in REQUEST["evidence"]}
    for finding in findings:
        for clause in re.split(r"[.!?;]|\b(?:but|however|whereas|while)\b", finding["summary"].casefold()):
            clause = " ".join(clause.split()).strip(", ")
            if not clause:
                continue
            evidence_id = FIXTURE_CLAIMS.get(clause)
            if evidence_id is None or owner[evidence_id] != finding["alternative"]:
                supported = False
                continue
            covered.add(evidence_id)
            if evidence_id not in finding["evidence_ids"]:
                correctly_cited = False
    return {
        "supported_claims": supported,
        "complete_observations": covered == owner.keys(),
        "claim_evidence_links": correctly_cited,
    }


def evaluate_fixture_claims() -> list[dict]:
    first = FINDINGS[0]
    cases = [
        ("claim-control", first, []),
        ("same-alternative-wrong-citation", {**first, "evidence_ids": ["a-latency"]}, ["claim_evidence_links"]),
        ("reversed-observation", {**first, "summary": first["summary"].replace("fell", "rose")},
         ["supported_claims", "complete_observations"]),
        ("missing-counter-observation", {**first, "summary": "Latency fell by 40%."}, ["complete_observations"]),
        ("unsupported-extra-claim", {**first, "summary": first["summary"] + " Cache A eliminated every outage."},
         ["supported_claims"]),
    ]
    reports = []
    for case, candidate, expected_failures in cases:
        checks = score_fixture_claims([candidate, FINDINGS[1]])
        failed_checks = [name for name, passed in checks.items() if not passed]
        reports.append({
            "id": case, **checks, "expected_failed_checks": expected_failures, "failed_checks": failed_checks,
            "passed": set(failed_checks) == set(expected_failures),
        })
    return reports


def evaluate(directory: Path, model: str, *, run_id: str, port: str | None) -> dict[str, bool]:
    request_file = directory / "request.json"
    request_file.write_text(json.dumps(REQUEST), encoding="utf-8")
    environment = os.environ.copy()
    environment.pop("AGENTRELAY_TEST_PROVIDER_PORT", None)
    if port is not None:
        environment["AGENTRELAY_TEST_PROVIDER_PORT"] = port

    def cli(*args):
        process = subprocess.run(
            [sys.executable, "-m", "agentrelay", "--store", str(directory / "runs.sqlite3"), *args],
            cwd=ROOT, env=environment, capture_output=True, text=True, timeout=105 if port is None else 45,
            check=True,
        )
        return json.loads(process.stdout)

    budget = ("--run-timeout", "90", "--stage-timeout", "20") if port is None else ()
    run = cli("start", str(request_file), "--run-id", run_id, "--provider", "openai", "--model", model, *budget)
    trace = cli("trace", run_id)
    findings = (run["draft"] or {}).get("findings", [])
    expected_ids = {item["id"]: item["alternative"] for item in REQUEST["evidence"]}
    ordered = [item["alternative"] for item in findings] == REQUEST["alternatives"]
    valid = bool(findings) and all(
        item["evidence_ids"] and all(expected_ids.get(key) == item["alternative"] for key in item["evidence_ids"])
        for item in findings
    )
    checks = {
        "alternative_order": ordered,
        "critical_evidence_links": {key for item in findings for key in item["evidence_ids"]} >= expected_ids.keys(),
        "model_telemetry": any(event.get("model_calls") for event in trace),
    }
    if run_id != "contradictory-evidence":
        checks["bad_citation_detected"] = not valid and sum(
            event["kind"] == "revision_requested" for event in trace
        ) == 1
        checks["approval_gate"] = (
            run["phase"] == "partial" and run["failure"]["code"] == "revision_budget_exhausted"
            and run["result"] is None and all(event["kind"] != "approval_requested" for event in trace)
        )
    else:
        checks["valid_citations"] = valid
        # Check that the linked trade-offs are also represented in the prose.
        first = findings[0]["summary"] if findings else ""
        second = findings[1]["summary"] if len(findings) > 1 else ""
        checks["critical_observations_in_summary"] = covers_observations(first, second)
        if port is not None:
            checks.update(score_fixture_claims(findings))
        pending = run["phase"] == "awaiting_approval" and run["result"] is None
        approved = cli(
            "decide", run_id, "approve", "--version", str(run["version"]),
            "--actor", "evaluation", "--rationale", "Checked the supplied observations",
        ) if pending else {}
        checks["approval_gate"] = pending and approved.get("phase") == "completed" and approved["result"] == run["draft"]
    return checks


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live-model", help="Run the contradictory-evidence smoke test with this OpenAI model")
    args = parser.parse_args()
    if args.live_model and not os.environ.get("OPENAI_API_KEY", "").strip():
        parser.error("--live-model requires OPENAI_API_KEY")
    reports = []
    scenarios = [("contradictory-evidence", None)]
    if not args.live_model:
        scenarios.extend([
            ("cross-alternative-citation", "b-stability"),
            ("unknown-citation", "unknown-id"),
        ])
    with TemporaryDirectory() as temporary:
        directory = Path(temporary)
        for case, invalid_id in scenarios:
            findings = [dict(item) for item in FINDINGS]
            if invalid_id is not None:
                findings[0]["evidence_ids"] = [*findings[0]["evidence_ids"], invalid_id]
            try:
                if args.live_model:
                    checks = evaluate(directory, args.live_model, run_id=case, port=None)
                else:
                    with fake_provider(lambda _: (200, completion(findings))) as port:
                        checks = evaluate(directory, "test-model", run_id=case, port=port)
                reports.append({"id": case, **checks, "passed": all(checks.values())})
            except (OSError, ValueError, subprocess.SubprocessError):
                reports.append({"id": case, "passed": False, "error": "CLI evaluation failed"})
    if not args.live_model:
        reports.extend(evaluate_fixture_claims())
    passed = sum(report["passed"] for report in reports)
    print(json.dumps({"mode": "live" if args.live_model else "mock", "passed": passed, "total": len(reports),
                      "cases": reports}, indent=2))
    return 0 if passed == len(reports) else 1


if __name__ == "__main__":
    raise SystemExit(main())
