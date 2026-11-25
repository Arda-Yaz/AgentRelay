from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import sqlite3
import subprocess
import sys
import unittest

from agentrelay.agents import Agents, RetryableAgentError
from agentrelay.domain import Approval, BriefRequest, Phase, Review, Run, Verdict
from agentrelay.runner import Runner
from agentrelay.store import SQLiteStore
from agentrelay.workflow import Conflict, advance, decide


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.database = Path(temp.name) / "runs.sqlite3"
        self.store = SQLiteStore(self.database)
        self.runner = Runner(self.store)
        self.example = Path(__file__).resolve().parents[1] / "examples" / "decision-brief.json"
        self.request = BriefRequest.parse(json.loads(self.example.read_text(encoding="utf-8")))

    def cli(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "agentrelay", "--store", str(self.database), *args],
            capture_output=True, text=True,
        )

    def test_cli_reopens_checkpoint_and_publishes_only_after_approval(self):
        started = self.cli("start", str(self.example), "--run-id", "brief")
        self.assertEqual(started.returncode, 0, started.stderr)
        draft = json.loads(started.stdout)
        self.assertEqual(draft["phase"], "awaiting_approval")
        self.assertIsNone(draft["result"])
        args = ("--actor", "reviewer", "--rationale", "Checked evidence")
        stale = self.cli("decide", "brief", "approve", "--version", "2", *args)
        self.assertEqual(stale.returncode, 1)
        self.assertIn("stale", stale.stderr)
        approved = self.cli("decide", "brief", "approve", "--version", str(draft["version"]), *args)
        self.assertEqual(approved.returncode, 0, approved.stderr)
        completed = json.loads(self.cli("show", "brief").stdout)
        self.assertEqual(completed["phase"], "completed")
        self.assertEqual(completed["result"], draft["draft"])
        trace = json.loads(self.cli("trace", "brief").stdout)
        self.assertEqual([item["version"] for item in trace], list(range(6)))
        self.assertEqual(trace[-1]["kind"], "approved")
        self.assertNotIn("Checked evidence", json.dumps(trace))

    def test_recovery_starts_from_last_committed_stage(self):
        run = Run("recover", self.request)
        self.store.create(run)
        self.store.save(run, advance(run, Agents()))

        def unexpected_plan(_):
            self.fail("a committed stage must not run again")

        agents = replace(Agents(), plan=unexpected_plan)
        resumed = Runner(SQLiteStore(self.database), agents).drive("recover")
        self.assertEqual(resumed.phase, Phase.AWAITING_APPROVAL)
        self.assertEqual(sum(event["kind"] == "planned" for event in self.store.trace("recover")), 1)

    def test_missing_evidence_and_rejection_are_unpublished(self):
        partial = self.runner.start(replace(self.request, evidence=self.request.evidence[:1]), "coverage")
        self.assertEqual(partial.phase, Phase.PARTIAL)
        self.assertEqual(partial.failure.missing_alternatives, ("JSON files",))
        self.assertIsNone(partial.result)

        pending = self.runner.start(self.request, "reject")
        rejected = self.runner.decide("reject", Approval(pending.version, False, "reviewer", "Rejected"))
        self.assertEqual(rejected.phase, Phase.REJECTED)
        self.assertIsNone(rejected.result)

    def test_retry_budget_persists_and_trace_excludes_exception_text(self):
        def unavailable(*_):
            raise RetryableAgentError("internal provider detail")

        runner = Runner(self.store, replace(Agents(), research=unavailable))
        failed = runner.start(self.request, "retry", retry_limit=2)
        self.assertEqual(failed.phase, Phase.FAILED)
        self.assertEqual(failed.failure.code, "retry_budget_exhausted")
        self.assertIsNone(failed.result)
        trace = self.store.trace("retry")[-3:]
        self.assertEqual([item["kind"] for item in trace], ["stage_retry", "stage_retry", "stage_failed"])
        self.assertEqual([item["attempt"] for item in trace], [1, 2, 3])
        self.assertNotIn("internal provider detail", json.dumps(trace))

    def test_revision_feedback_reaches_analyst_and_budget_is_bounded(self):
        feedback_seen = []
        local = Agents()

        def analyze(plan, evidence, feedback):
            feedback_seen.append(feedback)
            return local.analyze(plan, evidence, feedback)

        def revise(*_):
            return Review(Verdict.REVISE, "Clarify the evidence")

        runner = Runner(self.store, replace(local, analyze=analyze, review=revise))
        partial = runner.start(self.request, "review")
        self.assertEqual(partial.phase, Phase.PARTIAL)
        self.assertEqual(partial.failure.code, "revision_budget_exhausted")
        self.assertEqual(feedback_seen, [None, "Clarify the evidence"])
        self.assertIsNone(partial.result)

    def test_conflicting_decisions_cannot_both_commit(self):
        pending = self.runner.start(self.request, "race")
        other_store = SQLiteStore(self.database)
        stale = other_store.get("race")
        accept = Approval(pending.version, True, "reviewer", "Accepted")
        reject = Approval(stale.version, False, "reviewer", "Rejected")
        self.store.save(pending, decide(pending, accept))
        with self.assertRaises(Conflict):
            other_store.save(stale, decide(stale, reject))
        self.assertEqual(other_store.get("race").phase, Phase.COMPLETED)
        self.assertEqual(other_store.trace("race")[-1]["kind"], "approved")

    def test_trace_write_failure_rolls_back_checkpoint(self):
        run = Run("atomic", self.request)
        self.store.create(run)
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("""
                CREATE TRIGGER block_event BEFORE INSERT ON events
                BEGIN SELECT RAISE(ABORT, 'simulated event write failure'); END
            """)
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.save(run, advance(run, Agents()))
        self.assertEqual(self.store.get("atomic"), run)
        self.assertEqual(len(self.store.trace("atomic")), 1)
