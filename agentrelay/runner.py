"""Checkpoint each transition and stop at approval or a terminal outcome."""

from collections.abc import Callable
from datetime import datetime
from time import monotonic
from uuid import uuid4

from .agents import Agents
from .domain import ACTIVE_PHASES, Approval, BriefRequest, Run
from .store import SQLiteStore
from .workflow import RUN_TIMEOUT, advance, decide, initialize_deadline, utc_now


class Runner:
    def __init__(
        self, store: SQLiteStore, agents: Agents | None = None, *,
        now: Callable[[], datetime] = utc_now, elapsed_clock: Callable[[], float] = monotonic,
    ) -> None:
        self.store = store
        self.agents = agents or Agents()
        self.now = now
        self.elapsed_clock = elapsed_clock

    def start(
        self,
        request: BriefRequest,
        run_id: str | None = None,
        *,
        retry_limit: int = 2,
        revision_limit: int = 1,
    ) -> Run:
        if run_id is not None and not run_id.strip():
            raise ValueError("run ID must be non-empty")
        if (type(retry_limit) is not int or type(revision_limit) is not int
                or not 0 <= retry_limit <= 10 or not 0 <= revision_limit <= 10):
            raise ValueError("retry and revision limits must be integers between 0 and 10")
        run = Run(
            run_id or uuid4().hex, request, retry_limit=retry_limit, revision_limit=revision_limit,
            deadline_at=self.now() + RUN_TIMEOUT,
        )
        self.store.create(run)
        return self._drive(run)

    def drive(self, run_id: str) -> Run:
        return self._drive(self.store.get(run_id))

    def _drive(self, run: Run) -> Run:
        if run.phase in ACTIVE_PHASES and run.deadline_at is None:
            run = self.store.save(run, initialize_deadline(run, self.now()))
        while run.phase in ACTIVE_PHASES:
            transition = advance(run, self.agents, now=self.now, elapsed_clock=self.elapsed_clock)
            run = self.store.save(run, transition)
        return run

    def decide(self, run_id: str, approval: Approval) -> Run:
        run = self.store.get(run_id)
        return self.store.save(run, decide(run, approval))
