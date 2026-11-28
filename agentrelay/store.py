"""SQLite checkpoints and an append-only transition log."""

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager, suppress
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from time import time
from uuid import uuid4

from .domain import (
    ACTIVE_PHASES, Approval, BriefRequest, Draft, Evidence, Failure, Finding, Phase, Plan,
    ProviderConfig, Review, Run, Verdict,
)
from .workflow import Conflict, Transition

BUSY_TIMEOUT_SECONDS = 5.0
LEASE_SECONDS = 10.0
SCHEMA_VERSION = 3


def _decode(payload: str) -> Run:
    state = json.loads(payload)
    if deadline := state.get("deadline_at"):
        state["deadline_at"] = datetime.fromisoformat(deadline)
    state["phase"] = Phase(state["phase"])
    state["provider"] = ProviderConfig(**state.get("provider", {}))
    state["request"] = BriefRequest.parse(state["request"])
    state["evidence"] = tuple(Evidence(**item) for item in state["evidence"])
    if plan := state["plan"]:
        state["plan"] = Plan(plan["question"], tuple(plan["alternatives"]))
    if draft := state["draft"]:
        state["draft"] = Draft(tuple(
            Finding(item["alternative"], item["summary"], tuple(item["evidence_ids"]))
            for item in draft["findings"]
        ))
    if review := state["review"]:
        state["review"] = Review(Verdict(review["verdict"]), review["feedback"])
    if approval := state["approval"]:
        state["approval"] = Approval(**approval)
    if failure := state["failure"]:
        state["failure"] = Failure(
            failure["code"], Phase(failure["phase"]), tuple(failure["missing_alternatives"]),
            failure.get("cause"),
        )
    return Run(**state)


class RunNotFound(LookupError):
    pass


class SQLiteStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._connection() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == SCHEMA_VERSION:
                return
            db.execute("BEGIN IMMEDIATE")
            # Another process may have migrated while this one waited for the lock.
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                db.execute("""
                    CREATE TABLE runs (
                        id TEXT PRIMARY KEY,
                        version INTEGER NOT NULL,
                        checkpoint TEXT NOT NULL
                    )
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
                        elapsed_ms REAL,
                        cause TEXT,
                        recorded_at TEXT NOT NULL DEFAULT (
                            strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                        ),
                        PRIMARY KEY (run_id, version)
                    )
                """)
            elif version == 1:
                db.execute("ALTER TABLE events ADD COLUMN elapsed_ms REAL")
                db.execute("ALTER TABLE events ADD COLUMN cause TEXT")
            elif version not in (2, SCHEMA_VERSION):
                raise ValueError(f"unsupported checkpoint schema version: {version}")
            if version < SCHEMA_VERSION:
                db.execute("ALTER TABLE events ADD COLUMN model_calls TEXT")
                db.execute("""
                    CREATE TABLE execution_leases (
                        run_id TEXT PRIMARY KEY REFERENCES runs(id),
                        token TEXT NOT NULL,
                        expires_at REAL NOT NULL
                    )
                """)
                db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=BUSY_TIMEOUT_SECONDS)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            yield db

    def create(self, run: Run) -> None:
        with self._connection() as db:
            result = db.execute(
                "INSERT INTO runs VALUES (?, ?, ?) ON CONFLICT(id) DO NOTHING",
                (run.id, run.version, json.dumps(run.to_dict())),
            )
            if result.rowcount != 1:
                raise Conflict("run ID already exists")
            self._insert_event(db, run, "created", None)

    def get(self, run_id: str) -> Run:
        with self._connection() as db:
            row = db.execute("SELECT checkpoint FROM runs WHERE id = ?", (run_id,)).fetchone()
        if row is None:
            raise RunNotFound(f"unknown run: {run_id}")
        return _decode(row["checkpoint"])

    @contextmanager
    def execution_lease(self, run_id: str) -> Iterator[str]:
        token = uuid4().hex
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            now = time()
            acquired = db.execute("""
                INSERT INTO execution_leases (run_id, token, expires_at) VALUES (?, ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET
                    token = excluded.token, expires_at = excluded.expires_at
                WHERE execution_leases.expires_at <= ?
            """, (run_id, token, now + LEASE_SECONDS, now))
            if acquired.rowcount != 1:
                raise Conflict("run already has an active executor")
        try:
            yield token
        finally:
            # An unreleased lease expires on its own. Preserve the primary result or error.
            with suppress(sqlite3.Error), self._connection() as db:
                db.execute("DELETE FROM execution_leases WHERE run_id = ? AND token = ?", (run_id, token))

    def renew_execution_lease(self, run_id: str, token: str, *, stage_budget: float) -> None:
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            now = time()
            # The renewal commit and the checkpoint's write-lock acquisition can each wait.
            lease_seconds = max(LEASE_SECONDS, stage_budget + 2 * BUSY_TIMEOUT_SECONDS)
            renewed = db.execute("""
                UPDATE execution_leases SET expires_at = ?
                WHERE run_id = ? AND token = ? AND expires_at > ?
            """, (now + lease_seconds, run_id, token, now))
            if renewed.rowcount != 1:
                raise Conflict("execution lease expired or was replaced")

    def save(self, previous: Run, transition: Transition, *, lease: str | None = None) -> Run:
        run = transition.run
        if previous.id != run.id or run.version != previous.version + 1:
            raise ValueError("transition must increment the version of the same run")
        model_calls = None
        if transition.model_calls:
            model_calls = json.dumps([
                {"provider": run.provider.mode, "model": run.provider.model, **asdict(call)}
                for call in transition.model_calls
            ])
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if previous.phase in ACTIVE_PHASES:
                current = db.execute(
                    "SELECT token, expires_at FROM execution_leases WHERE run_id = ?", (run.id,),
                ).fetchone()
                if lease is not None and (
                    current is None or current["token"] != lease or current["expires_at"] <= time()
                ):
                    raise Conflict("execution lease expired or was replaced")
                if lease is None and current is not None:
                    raise Conflict("run requires its execution lease to save this transition")
            updated = db.execute(
                "UPDATE runs SET version = ?, checkpoint = ? WHERE id = ? AND version = ?",
                (run.version, json.dumps(run.to_dict()), run.id, previous.version),
            )
            if updated.rowcount != 1:
                raise Conflict("run changed before the transition could be saved")
            self._insert_event(
                db, run, transition.event, previous, transition.elapsed_ms, transition.cause, model_calls,
            )
        return run

    @staticmethod
    def _insert_event(
        db: sqlite3.Connection, run: Run, kind: str, previous: Run | None,
        elapsed_ms: float | None = None, cause: str | None = None, model_calls: str | None = None,
    ) -> None:
        db.execute("""
            INSERT INTO events (
                run_id, version, kind, previous_phase, phase, attempt, failure_code, elapsed_ms, cause,
                model_calls
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            run.id, run.version, kind, previous.phase if previous else None, run.phase,
            previous.attempt + 1 if previous is not None and elapsed_ms is not None else 0,
            run.failure.code if run.failure else None,
            elapsed_ms, cause, model_calls,
        ))

    def trace(self, run_id: str) -> list[dict]:
        with self._connection() as db:
            rows = db.execute(
                "SELECT * FROM events WHERE run_id = ? ORDER BY version", (run_id,),
            ).fetchall()
        if not rows:
            raise RunNotFound(f"unknown run: {run_id}")
        events = []
        for row in rows:
            event = dict(row)
            if model_calls := event.pop("model_calls"):
                event["model_calls"] = json.loads(model_calls)
            events.append(event)
        return events
