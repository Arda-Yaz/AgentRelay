from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
import json
import sqlite3
import subprocess
import sys
import unittest
from unittest.mock import patch

from agentrelay.agents import Agents, RetryableAgentError
from agentrelay.domain import Approval, BriefRequest, Draft, Phase, Review, Run, Verdict
from agentrelay.runner import Runner
from agentrelay.store import SQLiteStore
from agentrelay.workflow import Conflict, advance, decide


class FakeClock:
    def __init__(self):
        self.start = datetime(2026, 1, 1, tzinfo=UTC)
        self.seconds = 0.0

    def now(self):
        return self.start + timedelta(seconds=self.seconds)

    def monotonic(self):
        return self.seconds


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

    def timed_runner(self, clock, agents=None, store=None):
        return Runner(store or self.store, agents, now=clock.now, elapsed_clock=clock.monotonic)

    def test_configured_stage_budget_survives_resume_and_extends_the_lease(self):
        clock = FakeClock()
        run = Run(
            "long-analysis", self.request, stage_timeout_seconds=20,
            deadline_at=clock.now() + timedelta(seconds=90),
        )
        self.store.create(run)
        for _ in range(2):
            run = self.store.save(run, advance(run, Agents(), now=clock.now, elapsed_clock=clock.monotonic))
        checked_leases = []

        def slow_analysis(*args):
            from time import time

            with closing(sqlite3.connect(self.database)) as db:
                expiry, = db.execute("SELECT expires_at FROM execution_leases WHERE run_id = ?", (run.id,)).fetchone()
            checked_leases.append(expiry - time())
            clock.seconds += 12
            return Agents().analyze(*args)

        reopened = SQLiteStore(self.database)
        self.assertEqual(reopened.get(run.id).stage_timeout_seconds, 20)
        pending = self.timed_runner(clock, replace(Agents(), analyze=slow_analysis), reopened).drive(run.id)
        self.assertEqual(pending.phase, Phase.AWAITING_APPROVAL)
        self.assertEqual(len(checked_leases), 1)
        self.assertGreater(checked_leases[0], 20)
        self.assertEqual([event["kind"] for event in reopened.trace(run.id)][-2:], ["drafted", "approval_requested"])

    def test_lease_covers_renewal_and_checkpoint_lock_waits(self):
        clock = FakeClock()
        run = Run("lock-waits", self.request, deadline_at=clock.now() + timedelta(seconds=30))
        self.store.create(run)
        for _ in range(2):
            run = self.store.save(run, advance(run, Agents(), now=clock.now, elapsed_clock=clock.monotonic))
        renew_lease = self.store.renew_execution_lease
        save = self.store.save

        def renew_with_commit_wait(run_id, token, *, stage_budget):
            renew_lease(run_id, token, stage_budget=stage_budget)
            clock.seconds += 4.5

        def analyze(*args):
            clock.seconds += 4.5
            return Agents().analyze(*args)

        def save_with_lock_wait(previous, transition, *, lease):
            clock.seconds += 4.5
            return save(previous, transition, lease=lease)

        # Advance the shared clock at each wait boundary while executing real store transactions.
        with patch("agentrelay.store.time", clock.monotonic), patch.object(
            self.store, "renew_execution_lease", side_effect=renew_with_commit_wait,
        ), patch.object(self.store, "save", side_effect=save_with_lock_wait):
            pending = self.timed_runner(clock, replace(Agents(), analyze=analyze)).drive(run.id)
        self.assertEqual(pending.phase, Phase.AWAITING_APPROVAL)
        self.assertEqual([event["kind"] for event in self.store.trace(run.id)][-2:], ["drafted", "approval_requested"])

    def test_current_schema_cli_reads_while_another_connection_holds_a_write_lock(self):
        pending = self.runner.start(self.request, "inspect")
        with closing(sqlite3.connect(self.database)) as writer, writer:
            writer.execute("BEGIN IMMEDIATE")
            shown = self.cli("show", pending.id)
            traced = self.cli("trace", pending.id)
        self.assertEqual(shown.returncode, 0, shown.stderr)
        self.assertEqual(json.loads(shown.stdout)["version"], pending.version)
        self.assertEqual(traced.returncode, 0, traced.stderr)
        self.assertEqual(json.loads(traced.stdout)[-1]["version"], pending.version)

    def test_lease_cleanup_lock_preserves_committed_result(self):
        save = self.store.save
        with closing(sqlite3.connect(self.database)) as writer, writer:
            def save_then_hold_lock(previous, transition, *, lease):
                committed = save(previous, transition, lease=lease)
                if committed.phase == Phase.AWAITING_APPROVAL:
                    writer.execute("BEGIN IMMEDIATE")
                return committed

            with patch("agentrelay.store.BUSY_TIMEOUT_SECONDS", 0.01), patch.object(
                self.store, "save", side_effect=save_then_hold_lock,
            ):
                pending = self.runner.start(self.request, "completed-drive")
        self.assertEqual(pending.phase, Phase.AWAITING_APPROVAL)
        self.assertEqual(self.store.get(pending.id), pending)

    def test_lease_cleanup_lock_preserves_original_error(self):
        run = Run("interrupted-drive", self.request)
        self.store.create(run)
        with closing(sqlite3.connect(self.database)) as writer, writer:
            with patch("agentrelay.store.BUSY_TIMEOUT_SECONDS", 0.01):
                with self.assertRaisesRegex(Conflict, "original error"):
                    with self.store.execution_lease(run.id):
                        writer.execute("BEGIN IMMEDIATE")
                        raise Conflict("original error")

    def test_cli_reopens_checkpoint_and_publishes_only_after_approval(self):
        started = self.cli("start", str(self.example), "--run-id", "brief")
        self.assertEqual(started.returncode, 0, started.stderr)
        shown = self.cli("show", "brief")
        self.assertEqual(shown.returncode, 0, shown.stderr)
        pending = json.loads(shown.stdout)
        self.assertEqual(pending, json.loads(started.stdout))
        self.assertEqual(pending["phase"], "awaiting_approval")
        self.assertIsNone(pending["result"])
        args = ("--actor", "reviewer", "--rationale", "Checked evidence")
        stale = self.cli("decide", "brief", "approve", "--version", "2", *args)
        self.assertEqual(stale.returncode, 1)
        self.assertIn("stale", stale.stderr)
        approved = self.cli("decide", "brief", "approve", "--version", str(pending["version"]), *args)
        self.assertEqual(approved.returncode, 0, approved.stderr)
        shown = self.cli("show", "brief")
        self.assertEqual(shown.returncode, 0, shown.stderr)
        completed = json.loads(shown.stdout)
        self.assertEqual(completed, json.loads(approved.stdout))
        self.assertEqual(completed["phase"], "completed")
        self.assertEqual(completed["result"], pending["draft"])
        self.assertEqual(completed["approval"]["checkpoint"], pending["version"])
        self.assertEqual(completed["approval"]["actor"], "reviewer")
        self.assertEqual(completed["approval"]["rationale"], "Checked evidence")
        findings = completed["result"]["findings"]
        self.assertEqual([finding["alternative"] for finding in findings], list(self.request.alternatives))
        evidence = {item["id"]: item["alternative"] for item in completed["evidence"]}
        for finding in findings:
            self.assertTrue(finding["evidence_ids"])
            self.assertTrue(all(evidence[key] == finding["alternative"] for key in finding["evidence_ids"]))
        traced = self.cli("trace", "brief")
        self.assertEqual(traced.returncode, 0, traced.stderr)
        trace = json.loads(traced.stdout)
        self.assertEqual([item["version"] for item in trace], list(range(completed["version"] + 1)))
        self.assertEqual({event["run_id"] for event in trace}, {"brief"})
        self.assertEqual(
            [(event["kind"], event["previous_phase"], event["phase"]) for event in trace],
            [
                ("created", None, "plan"),
                ("planned", "plan", "research"),
                ("evidence_collected", "research", "analyze"),
                ("drafted", "analyze", "review"),
                ("approval_requested", "review", "awaiting_approval"),
                ("approved", "awaiting_approval", "completed"),
            ],
        )
        self.assertEqual(pending["version"], trace[-2]["version"])
        self.assertEqual([event["attempt"] for event in trace[1:5]], [1, 1, 1, 1])
        self.assertTrue(all(event["elapsed_ms"] >= 0 for event in trace[1:5]))
        for event in trace:
            self.assertEqual(datetime.fromisoformat(event["recorded_at"]).utcoffset(), timedelta(0))
        self.assertNotIn("Checked evidence", json.dumps(trace))
        self.assertNotIn(self.request.question, json.dumps(trace))
        self.assertNotIn(self.request.evidence[0].observation, json.dumps(trace))

    def test_recovery_starts_from_last_committed_stage(self):
        clock = FakeClock()
        run = Run("recover", self.request, deadline_at=clock.now() + timedelta(seconds=30))
        self.store.create(run)
        self.store.save(run, advance(run, Agents(), now=clock.now, elapsed_clock=clock.monotonic))

        def unexpected_plan(*_):
            self.fail("a committed stage must not run again")

        agents = replace(Agents(), plan=unexpected_plan)
        resumed = self.timed_runner(clock, agents, SQLiteStore(self.database)).drive("recover")
        self.assertEqual(resumed.phase, Phase.AWAITING_APPROVAL)
        self.assertEqual(sum(event["kind"] == "planned" for event in self.store.trace("recover")), 1)

    def test_cli_resumes_after_a_storage_failure_in_another_process(self):
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("""
                CREATE TRIGGER block_draft BEFORE INSERT ON events WHEN NEW.kind = 'drafted'
                BEGIN SELECT RAISE(ABORT, 'private storage error'); END
            """)
        stopped = self.cli("start", str(self.example), "--run-id", "resume")
        self.assertEqual(stopped.returncode, 1, stopped.stderr)
        self.assertIn("could not read or write", stopped.stderr)
        self.assertNotIn("private storage error", stopped.stderr)

        interrupted = self.store.get("resume")
        prior_events = self.store.trace("resume")
        self.assertEqual((interrupted.phase, interrupted.version), (Phase.ANALYZE, 2))
        self.assertIsNone(interrupted.draft)
        self.assertEqual([event["kind"] for event in prior_events], ["created", "planned", "evidence_collected"])

        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("DROP TRIGGER block_draft")
        resumed = self.cli("drive", "resume")
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        pending = json.loads(resumed.stdout)
        self.assertEqual((pending["phase"], pending["version"]), ("awaiting_approval", 4))
        self.assertEqual(pending["deadline_at"], interrupted.deadline_at.isoformat())
        self.assertIsNone(pending["result"])
        events = self.store.trace("resume")
        self.assertEqual(events[:len(prior_events)], prior_events)
        self.assertEqual([event["kind"] for event in events[len(prior_events):]], ["drafted", "approval_requested"])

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
        self.assertEqual([item["cause"] for item in trace], ["transient_agent_error"] * 3)
        self.assertEqual(failed.failure.cause, "transient_agent_error")
        self.assertNotIn("internal provider detail", json.dumps(trace))

    def test_revision_feedback_reaches_analyst_and_budget_is_bounded(self):
        feedback_seen = []
        local = Agents()

        def analyze(plan, evidence, feedback, deadline):
            feedback_seen.append(feedback)
            return local.analyze(plan, evidence, feedback, deadline)

        def revise(*_):
            return Review(Verdict.REVISE, "Clarify the evidence")

        runner = Runner(self.store, replace(local, analyze=analyze, review=revise))
        partial = runner.start(self.request, "review")
        self.assertEqual(partial.phase, Phase.PARTIAL)
        self.assertEqual(partial.failure.code, "revision_budget_exhausted")
        self.assertEqual(feedback_seen, [None, "Clarify the evidence"])
        self.assertIsNone(partial.result)

    def test_revised_draft_requires_a_fresh_review_before_approval(self):
        local = Agents()
        feedback_seen = []
        reviewed_drafts = []

        def analyze(plan, evidence, feedback, deadline):
            feedback_seen.append(feedback)
            draft = local.analyze(plan, evidence, feedback, deadline)
            if feedback is None:
                first, *rest = draft.findings
                return Draft((replace(first, summary=""), *rest))
            return draft

        def review(plan, evidence, draft, deadline):
            reviewed_drafts.append(draft)
            return local.review(plan, evidence, draft, deadline)

        runner = Runner(self.store, replace(local, analyze=analyze, review=review))
        pending = runner.start(self.request, "revised")
        self.assertEqual(pending.phase, Phase.AWAITING_APPROVAL)
        self.assertEqual(pending.review.verdict, Verdict.READY)
        self.assertTrue(pending.draft.findings[0].summary.strip())
        self.assertEqual(feedback_seen, [None, "Ground each finding in evidence for its own alternative."])
        first_reviewed, second_reviewed = reviewed_drafts
        self.assertEqual(first_reviewed.findings[0].summary, "")
        self.assertEqual(second_reviewed, pending.draft)
        self.assertEqual([event["kind"] for event in self.store.trace(pending.id)][-4:], [
            "drafted", "revision_requested", "drafted", "approval_requested",
        ])
        completed = runner.decide(pending.id, Approval(pending.version, True, "reviewer", "Checked revision"))
        self.assertEqual(completed.result, pending.draft)

    def test_conflicting_decisions_cannot_both_commit(self):
        pending = self.runner.start(self.request, "race")
        other_store = SQLiteStore(self.database)
        stale = other_store.get("race")
        accept = Approval(pending.version, True, "reviewer", "Accepted")
        reject = Approval(stale.version, False, "reviewer", "Rejected")
        barrier = Barrier(2, timeout=5)

        def save_decision(store, previous, approval):
            transition = decide(previous, approval)
            barrier.wait()
            try:
                return store.save(previous, transition)
            except Conflict:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            approved = pool.submit(save_decision, self.store, pending, accept)
            rejected = pool.submit(save_decision, other_store, stale, reject)
            committed = [run for run in (approved.result(), rejected.result()) if run is not None]
        self.assertEqual(len(committed), 1)
        self.assertEqual(other_store.get("race"), committed[0])
        decisions = [event for event in other_store.trace("race") if event["kind"] in ("approved", "rejected")]
        self.assertEqual(len(decisions), 1)

    def test_trace_write_failure_rolls_back_checkpoint(self):
        clock = FakeClock()
        run = Run("atomic", self.request, deadline_at=clock.now() + timedelta(seconds=30))
        self.store.create(run)
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("""
                CREATE TRIGGER block_event BEFORE INSERT ON events
                BEGIN SELECT RAISE(ABORT, 'simulated event write failure'); END
            """)
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.save(run, advance(run, Agents(), now=clock.now, elapsed_clock=clock.monotonic))
        self.assertEqual(self.store.get("atomic"), run)
        self.assertEqual(len(self.store.trace("atomic")), 1)

    def test_invalid_request_duplicate_id_and_stale_decision_leave_store_unchanged(self):
        invalid = self.database.with_name("invalid.json")
        invalid.write_text('{"question": "missing alternatives"}', encoding="utf-8")
        response = self.cli("start", str(invalid), "--run-id", "boundaries")
        self.assertEqual(response.returncode, 1)
        self.assertEqual(self.cli("show", "boundaries").returncode, 1)

        pending = self.runner.start(self.request, "boundaries")
        events = self.store.trace("boundaries")
        with self.assertRaises(Conflict):
            self.runner.start(self.request, "boundaries")
        with self.assertRaises(Conflict):
            self.runner.decide("boundaries", Approval(pending.version - 1, True, "a", "r"))
        self.assertEqual(self.store.get("boundaries"), pending)
        self.assertEqual(self.store.trace("boundaries"), events)

    def test_retry_can_recover_after_reopening_and_preserves_attempt(self):
        clock = FakeClock()
        local = Agents()

        def interrupt_after_retry(*_):
            if self.store.get("interrupted").attempt == 0:
                raise RetryableAgentError
            raise KeyboardInterrupt

        runner = self.timed_runner(clock, replace(local, research=interrupt_after_retry))
        with self.assertRaises(KeyboardInterrupt):
            runner.start(self.request, "interrupted")
        reopened = SQLiteStore(self.database)
        self.assertEqual(reopened.get("interrupted").attempt, 1)
        resumed = self.timed_runner(clock, store=reopened).drive("interrupted")
        self.assertEqual(resumed.phase, Phase.AWAITING_APPROVAL)
        collected = next(event for event in reopened.trace("interrupted") if event["kind"] == "evidence_collected")
        self.assertEqual(collected["attempt"], 2)

    def test_stage_timeout_retries_and_pending_approval_has_no_deadline(self):
        clock = FakeClock()
        local = Agents()
        calls = 0

        def sometimes_slow(request, deadline):
            nonlocal calls
            calls += 1
            if calls == 1:
                clock.seconds += 5
            return local.plan(request, deadline)

        runner = self.timed_runner(clock, replace(local, plan=sometimes_slow))
        pending = runner.start(self.request, "stage-timeout")
        self.assertEqual(pending.phase, Phase.AWAITING_APPROVAL)
        retry = self.store.trace(pending.id)[1]
        self.assertEqual((retry["kind"], retry["cause"], retry["elapsed_ms"]), ("stage_retry", "stage_timeout", 5000))
        clock.seconds += 60
        completed = runner.decide(pending.id, Approval(pending.version, True, "reviewer", "Checked"))
        self.assertEqual(completed.phase, Phase.COMPLETED)

    def test_expired_run_rejects_late_output_without_retrying(self):
        clock = FakeClock()
        local = Agents()

        def late_return(request, deadline):
            plan = local.plan(request, deadline)
            clock.seconds += 30
            return plan

        runner = self.timed_runner(clock, replace(local, plan=late_return))
        failed = runner.start(self.request, "late")
        self.assertEqual(failed.failure.code, "run_deadline_exceeded")
        self.assertEqual(failed.failure.phase, Phase.PLAN)
        self.assertIsNone(failed.plan)
        self.assertIsNone(failed.result)
        self.assertEqual([event["kind"] for event in self.store.trace("late")], ["created", "stage_failed"])

    def test_expired_run_cannot_dispatch_after_reopen(self):
        clock = FakeClock()
        invoked = []

        def interrupt(*_):
            invoked.append(True)
            raise KeyboardInterrupt

        agents = replace(Agents(), plan=interrupt)
        with self.assertRaises(KeyboardInterrupt):
            self.timed_runner(clock, agents).start(self.request, "expired")
        clock.seconds += 30
        reopened = SQLiteStore(self.database)
        self.assertEqual(reopened.get("expired").deadline_at, clock.now())
        failed = self.timed_runner(clock, agents, reopened).drive("expired")
        self.assertEqual(failed.failure.code, "run_deadline_exceeded")
        self.assertEqual(len(invoked), 1)
        self.assertIsNone(reopened.trace("expired")[-1]["elapsed_ms"])

    def test_permanent_errors_and_malformed_outputs_fail_without_retries(self):
        clock = FakeClock()

        def permanent(*_):
            clock.seconds += 5
            raise RuntimeError("private failure")

        for run_id, plan in (("error", permanent), ("malformed", lambda *_: None)):
            with self.subTest(run_id=run_id):
                failed = self.timed_runner(clock, replace(Agents(), plan=plan)).start(self.request, run_id)
                self.assertEqual(failed.phase, Phase.FAILED)
                self.assertEqual(failed.failure.code, "stage_error")
                self.assertEqual(failed.failure.phase, Phase.PLAN)
                self.assertIsNone(failed.result)
                events = self.store.trace(run_id)
                self.assertEqual([event["kind"] for event in events], ["created", "stage_failed"])
                self.assertNotIn("private failure", json.dumps(events))

    def test_late_agent_output_is_classified_before_applying_stage_timeout(self):
        clock = FakeClock()
        local = Agents()

        def late_research(*_):
            clock.seconds += 5
            return (None,)

        def late_draft(*_):
            clock.seconds += 5
            return Draft((None,))

        def blank_summary(*args):
            draft = local.analyze(*args)
            first, *rest = draft.findings
            return Draft((replace(first, summary=""), *rest))

        def late_ready(*_):
            clock.seconds += 5
            return Review(Verdict.READY, "Accepted")

        for phase, agents in (
            (Phase.RESEARCH, replace(local, research=late_research)),
            (Phase.ANALYZE, replace(local, analyze=late_draft)),
            (Phase.REVIEW, replace(local, analyze=blank_summary, review=late_ready)),
        ):
            with self.subTest(phase=phase):
                failed = self.timed_runner(clock, agents).start(self.request, phase.value)
                self.assertEqual(failed.phase, Phase.FAILED)
                self.assertEqual(failed.failure.code, "stage_error")
                self.assertEqual(failed.failure.phase, phase)
                self.assertIsNone(failed.result)
                events = self.store.trace(failed.id)
                self.assertNotIn("stage_retry", [event["kind"] for event in events])
                self.assertEqual((events[-1]["attempt"], events[-1]["elapsed_ms"]), (1, 5000))

        def late_plan(*args):
            plan = local.plan(*args)
            clock.seconds += 5
            return plan

        runner = self.timed_runner(clock, replace(local, plan=late_plan))
        failed = runner.start(self.request, "late-valid", retry_limit=0)
        self.assertEqual(failed.failure.code, "retry_budget_exhausted")
        self.assertEqual(failed.failure.cause, "stage_timeout")
        self.assertIsNone(failed.plan)

    def test_migration_preserves_pending_version_and_initializes_legacy_active_deadline(self):
        clock = FakeClock()
        pending = self.timed_runner(clock).start(self.request, "pending-v1")
        active = Run("active-v1", self.request)
        self.store.create(active)
        terminal = self.timed_runner(clock).start(replace(self.request, evidence=()), "partial-v1")
        legacy = self.database.with_name("legacy.sqlite3")
        with closing(sqlite3.connect(legacy)) as db, db:
            db.execute("""
                CREATE TABLE runs (id TEXT PRIMARY KEY, version INTEGER NOT NULL, checkpoint TEXT NOT NULL)
            """)
            db.execute("""
                CREATE TABLE events (
                    run_id TEXT NOT NULL REFERENCES runs(id),
                    version INTEGER NOT NULL,
                    kind TEXT NOT NULL,
                    previous_phase TEXT,
                    phase TEXT NOT NULL,
                    attempt INTEGER NOT NULL,
                    failure_code TEXT,
                    recorded_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
                    PRIMARY KEY (run_id, version)
                )
            """)
            for run in (pending, active, terminal):
                old_checkpoint = run.to_dict()
                del old_checkpoint["deadline_at"]
                del old_checkpoint["provider"]
                del old_checkpoint["stage_timeout_seconds"]
                if old_checkpoint["failure"] is not None:
                    del old_checkpoint["failure"]["cause"]
                db.execute("INSERT INTO runs VALUES (?, ?, ?)", (run.id, run.version, json.dumps(old_checkpoint)))
                db.executemany("""
                    INSERT INTO events VALUES (
                        :run_id, :version, :kind, :previous_phase, :phase, :attempt, :failure_code, :recorded_at
                    )
                """, self.store.trace(run.id))
            db.execute("PRAGMA user_version = 1")

        reopened = SQLiteStore(legacy)
        runner = self.timed_runner(clock, store=reopened)
        self.assertEqual(reopened.get(pending.id).version, pending.version)
        self.assertIsNone(reopened.get(pending.id).deadline_at)
        self.assertIsNone(reopened.trace(pending.id)[1]["elapsed_ms"])
        approved = runner.decide(pending.id, Approval(pending.version, True, "reviewer", "Checked"))
        self.assertEqual(approved.phase, Phase.COMPLETED)
        self.assertEqual(reopened.get(terminal.id), replace(terminal, deadline_at=None))
        self.assertIsNone(reopened.get(terminal.id).result)
        resumed = runner.drive(active.id)
        self.assertEqual(resumed.phase, Phase.AWAITING_APPROVAL)
        self.assertEqual(resumed.deadline_at, clock.now() + timedelta(seconds=30))
        self.assertEqual(reopened.trace(active.id)[1]["kind"], "deadline_initialized")
