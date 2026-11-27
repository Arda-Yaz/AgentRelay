from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, suppress
from dataclasses import replace
import json
import os
from pathlib import Path
import sqlite3
from socketserver import BaseRequestHandler, TCPServer
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import sleep
import unittest
from unittest.mock import patch

from agentrelay.agents import Agents, draft_brief
from agentrelay.domain import BriefRequest, Phase, ProviderConfig, Run
from agentrelay.runner import Runner
from agentrelay.store import SQLiteStore
from agentrelay.workflow import Conflict, RUN_TIMEOUT, advance, utc_now
from evaluation.model import FINDINGS, REQUEST, completion, covers_observations, fake_provider


class ExecutionTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.database = Path(temporary.name) / "runs.sqlite3"
        self.store = SQLiteStore(self.database)
        self.request = BriefRequest.parse(REQUEST)
        self.request_file = self.database.with_name("request.json")
        self.request_file.write_text(json.dumps(REQUEST), encoding="utf-8")
        self.config = ProviderConfig("openai", "test-model")

    def test_evaluation_rejects_negated_or_reversed_observations(self):
        first, second = (item["summary"] for item in FINDINGS)
        self.assertTrue(covers_observations(first, second))
        self.assertFalse(covers_observations("Latency did not drop by 40%, but burst errors doubled.", second))
        self.assertFalse(covers_observations("Latency fell by 40%, but burst errors fell by 100%.", second))
        self.assertFalse(covers_observations(first, "The error rate wasn't stable under bursts."))

    def cli(self, *args, check=True):
        return subprocess.run(
            [sys.executable, "-m", "agentrelay", "--store", str(self.database), *args],
            capture_output=True, timeout=15, check=check,
        )

    def analyze_checkpoint(self):
        run = Run("resume", self.request, deadline_at=utc_now() + RUN_TIMEOUT)
        self.store.create(run)
        for _ in range(2):
            run = self.store.save(run, advance(run, Agents()))
        return run

    def test_only_one_executor_calls_the_adapter_and_other_runs_can_write(self):
        self.analyze_checkpoint()
        entered, release = Event(), Event()
        calls = []

        def analyze(*args):
            calls.append(1)
            entered.set()
            if not release.wait(timeout=8):
                raise AssertionError("test failed to release the adapter")
            return draft_brief(*args)

        agents = replace(Agents(), analyze=analyze)
        runner = Runner(self.store, agents)
        peer = Runner(SQLiteStore(self.database), agents)
        with ThreadPoolExecutor() as executor:
            concurrent = executor.submit(runner.drive, "resume")
            try:
                self.assertTrue(entered.wait(timeout=5))
                with self.assertRaisesRegex(Conflict, "active executor"):
                    peer.drive("resume")
                peer.store.create(Run("unrelated", self.request))
            finally:
                release.set()
            self.assertEqual(concurrent.result(timeout=5).phase, Phase.AWAITING_APPROVAL)
        self.assertEqual(calls, [1])

    def test_crashed_executor_can_be_replaced_and_its_token_cannot_save(self):
        previous = self.analyze_checkpoint()
        crash = subprocess.run(
            [sys.executable, "-c", """
import os, sys
from pathlib import Path
from agentrelay.store import SQLiteStore
with SQLiteStore(Path(sys.argv[1])).execution_lease("resume") as token:
    print(token, flush=True)
    os._exit(7)
""", str(self.database)], capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(crash.returncode, 7, crash.stderr)
        crashed_token = crash.stdout.strip()
        with self.assertRaises(Conflict):
            Runner(self.store).drive(previous.id)
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("UPDATE execution_leases SET expires_at = 0")
        transition = advance(previous, Agents())
        with self.assertRaisesRegex(Conflict, "lease expired"):
            self.store.save(previous, transition, lease=crashed_token)

        peer = SQLiteStore(self.database)
        with peer.execution_lease(previous.id) as replacement:
            self.assertNotEqual(replacement, crashed_token)
            with self.assertRaisesRegex(Conflict, "lease expired"):
                self.store.save(previous, transition, lease=crashed_token)
            self.assertEqual(peer.get(previous.id), previous)
        self.assertEqual(Runner(peer).drive(previous.id).phase, Phase.AWAITING_APPROVAL)
        self.assertEqual(sum(event["kind"] == "drafted" for event in peer.trace(previous.id)), 1)

    def test_provider_resumes_across_processes_and_retries_without_leaking_payload(self):
        requests = []

        def respond(payload):
            requests.append(payload)
            if len(requests) == 1:
                return 503, {"error": "private-provider-error"}
            return 200, completion(FINDINGS)

        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("""
                CREATE TRIGGER interrupt BEFORE INSERT ON events WHEN NEW.kind = 'evidence_collected'
                BEGIN SELECT RAISE(ABORT, 'interruption'); END
            """)
        with fake_provider(respond) as port, patch.dict(os.environ, {
            "AGENTRELAY_TEST_PROVIDER_PORT": port, "OPENAI_API_KEY": "sk-test-private",
        }):
            started = self.cli(
                "start", str(self.request_file), "--run-id", "provider",
                "--provider", self.config.mode, "--model", self.config.model,
                "--run-timeout", "90", "--stage-timeout", "20", check=False,
            )
            self.assertEqual(started.returncode, 1, started.stderr)
            checkpoint = self.store.get("provider")
            self.assertEqual(checkpoint.provider, self.config)
            self.assertEqual(checkpoint.stage_timeout_seconds, 20)
            self.assertGreater((checkpoint.deadline_at - utc_now()).total_seconds(), 30)
            with closing(sqlite3.connect(self.database)) as db, db:
                db.execute("DROP TRIGGER interrupt")
            pending = json.loads(self.cli("drive", "provider").stdout)
            trace = json.loads(self.cli("trace", "provider").stdout)

        self.assertEqual(pending["phase"], "awaiting_approval")
        self.assertIsNone(pending["result"])
        self.assertEqual([request["model"] for request in requests], [self.config.model] * 2)
        self.assertEqual(json.loads(requests[0]["messages"][1]["content"])["evidence"][0]["source"], "Burst test")
        calls = [(event, event["model_calls"][0]) for event in trace if event.get("model_calls")]
        self.assertEqual([event["attempt"] for event, _ in calls], [1, 2])
        self.assertEqual([event["previous_phase"] for event, _ in calls], ["analyze", "analyze"])
        self.assertEqual([call["outcome"] for _, call in calls], ["transient_error", "success"])
        self.assertEqual([call["input_tokens"] for _, call in calls], [None, 120])
        self.assertEqual([call["output_tokens"] for _, call in calls], [None, 45])
        self.assertTrue(all(call["elapsed_ms"] >= 0 and call["model"] == self.config.model for _, call in calls))
        for private in ("sk-test-private", "private-provider-error", REQUEST["question"], FINDINGS[0]["summary"]):
            self.assertNotIn(private, json.dumps(trace))

    def test_provider_malformed_and_permanent_http_responses_fail_without_retry(self):
        for status, body, expected in (
            (200, {"choices": [{"finish_reason": "stop", "message": {"content": "private-bad-json"}}]},
             "invalid_response"),
            (401, {"error": "private-auth-error"}, "permanent_error"),
        ):
            with self.subTest(status=status), fake_provider(lambda _: (status, body)) as port, patch.dict(
                os.environ, {"AGENTRELAY_TEST_PROVIDER_PORT": port},
            ):
                run = Runner(self.store).start(self.request, provider=self.config)
                self.assertEqual(run.phase, Phase.FAILED)
                self.assertEqual(run.failure.code, "stage_error")
                trace = self.store.trace(run.id)
                self.assertEqual(trace[-1]["attempt"], 1)
                self.assertEqual(trace[-1]["model_calls"][0]["outcome"], expected)
                self.assertNotIn("private-", json.dumps(trace))

    def test_provider_timeout_obeys_retry_budget(self):
        def respond(_):
            sleep(1)
            return 200, completion(FINDINGS)

        with fake_provider(respond) as port, patch.dict(os.environ, {"AGENTRELAY_TEST_PROVIDER_PORT": port}), patch(
            "agentrelay.workflow.STAGE_TIMEOUT_SECONDS", 0.25,
        ):
            run = Runner(self.store).start(self.request, retry_limit=2, provider=self.config)
        self.assertEqual(run.phase, Phase.FAILED)
        self.assertEqual(run.failure.code, "retry_budget_exhausted")
        self.assertEqual(run.failure.cause, "stage_timeout")
        calls = [event for event in self.store.trace(run.id) if event.get("model_calls")]
        self.assertEqual([event["attempt"] for event in calls], [1, 2, 3])
        self.assertTrue(all(event["model_calls"][0]["outcome"] == "timeout" for event in calls))

    def test_provider_deadline_bounds_a_slow_header(self):
        started = Event()

        class SlowHeader(BaseRequestHandler):
            def handle(self):
                self.request.recv(65536)
                self.request.sendall(b"HTTP/1.1 200 OK\r\nX-Slow: ")
                started.set()
                with suppress(ConnectionError):
                    for _ in range(30):
                        sleep(0.05)
                        self.request.sendall(b"x")

        with TCPServer(("127.0.0.1", 0), SlowHeader) as server:
            child = Thread(target=server.handle_request, daemon=True)
            child.start()
            with patch.dict(os.environ, {"AGENTRELAY_TEST_PROVIDER_PORT": str(server.server_address[1])}), patch(
                "agentrelay.workflow.STAGE_TIMEOUT_SECONDS", 0.35,
            ):
                run = Runner(self.store).start(self.request, retry_limit=0, provider=self.config)
            child.join(timeout=2)
        self.assertTrue(started.is_set())
        call = self.store.trace(run.id)[-1]["model_calls"][0]
        self.assertEqual(call["outcome"], "timeout")
        self.assertLess(call["elapsed_ms"], 1000)

    def test_missing_evidence_skips_provider(self):
        run = Runner(self.store).start(replace(self.request, evidence=self.request.evidence[:1]), provider=self.config)
        self.assertEqual(run.phase, Phase.PARTIAL)
        self.assertEqual(run.failure.missing_alternatives, ("Cache B",))
        self.assertIsNone(run.result)
        self.assertTrue(all("model_calls" not in event for event in self.store.trace(run.id)))

    def test_export_requires_approval_and_is_repeatable(self):
        self.request_file.write_text(json.dumps({**REQUEST, "question": "Which cache? \ud800"}), encoding="utf-8")
        pending = json.loads(self.cli("start", str(self.request_file), "--run-id", "export").stdout)
        blocked = self.cli("export", "export", check=False)
        self.assertEqual(blocked.returncode, 1)
        self.assertEqual(blocked.stdout, b"")
        self.cli(
            "decide", "export", "approve", "--version", str(pending["version"]),
            "--actor", "Reviewer", "--rationale", "Evidence links checked",
        )
        report = self.cli("export", "export").stdout
        self.assertEqual(report, self.cli("export", "export").stdout)
        self.assertIn(f"Approved checkpoint version: **{pending['version']}**".encode(), report)
        self.assertIn(b"### Cache A", report)
        self.assertIn(b"](#evidence-1)", report)
        self.assertIn(b'<a id="evidence-1"></a>', report)
        self.assertIn(b"Burst test", report)
        self.assertIn("Which cache? \ufffd", report.decode("utf-8"))
