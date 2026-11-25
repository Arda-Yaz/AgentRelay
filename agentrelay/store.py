"""SQLite checkpoints and an append-only transition log."""

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict
from pathlib import Path

from .domain import ACTIVE_PHASES, Approval, BriefRequest, Draft, Evidence, Failure, Finding, Phase, Plan, Review, Run, Verdict
from .workflow import Conflict, Transition


def _decode(payload: str) -> Run:
    state = json.loads(payload)
    state["phase"] = Phase(state["phase"])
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
        )
    return Run(**state)


class RunNotFound(LookupError):
    pass


class SQLiteStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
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
                        recorded_at TEXT NOT NULL DEFAULT (
                            strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                        ),
                        PRIMARY KEY (run_id, version)
                    )
                """)
                db.execute("PRAGMA user_version = 1")
            elif version != 1:
                raise ValueError(f"unsupported checkpoint schema version: {version}")

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            yield db

    def create(self, run: Run) -> None:
        with self._connection() as db:
            result = db.execute(
                "INSERT INTO runs VALUES (?, ?, ?) ON CONFLICT(id) DO NOTHING",
                (run.id, run.version, json.dumps(asdict(run))),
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

    def save(self, previous: Run, transition: Transition) -> Run:
        run = transition.run
        if previous.id != run.id or run.version != previous.version + 1:
            raise ValueError("transition must increment the version of the same run")
        with self._connection() as db:
            updated = db.execute(
                "UPDATE runs SET version = ?, checkpoint = ? WHERE id = ? AND version = ?",
                (run.version, json.dumps(asdict(run)), run.id, previous.version),
            )
            if updated.rowcount != 1:
                raise Conflict("run changed before the transition could be saved")
            self._insert_event(db, run, transition.event, previous)
        return run

    @staticmethod
    def _insert_event(
        db: sqlite3.Connection, run: Run, kind: str, previous: Run | None,
    ) -> None:
        db.execute("""
            INSERT INTO events (run_id, version, kind, previous_phase, phase, attempt, failure_code)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (
            run.id, run.version, kind, previous.phase if previous else None, run.phase,
            previous.attempt + 1 if previous and previous.phase in ACTIVE_PHASES else 0,
            run.failure.code if run.failure else None,
        ))

    def trace(self, run_id: str) -> list[dict]:
        with self._connection() as db:
            rows = db.execute(
                "SELECT * FROM events WHERE run_id = ? ORDER BY version", (run_id,),
            ).fetchall()
        if not rows:
            raise RunNotFound(f"unknown run: {run_id}")
        return [dict(row) for row in rows]
