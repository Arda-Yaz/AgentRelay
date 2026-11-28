"""Checkpoint each transition and stop at approval or a terminal outcome."""

from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta
from time import monotonic
from uuid import uuid4

from .agents import Agents
from .domain import ACTIVE_PHASES, Approval, BriefRequest, ProviderConfig, Run
from .provider import OpenAIAnalyst
from .store import SQLiteStore
from .workflow import RUN_TIMEOUT, advance, decide, initialize_deadline, stage_timeout_for, utc_now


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
        provider: ProviderConfig = ProviderConfig(),
        run_timeout_seconds: int | None = None,
        stage_timeout_seconds: int | None = None,
    ) -> Run:
        if run_id is not None and not run_id.strip():
            raise ValueError("run ID must be non-empty")
        if (type(retry_limit) is not int or type(revision_limit) is not int
                or not 0 <= retry_limit <= 10 or not 0 <= revision_limit <= 10):
            raise ValueError("retry and revision limits must be integers between 0 and 10")
        for label, value, maximum in (
            ("run timeout", run_timeout_seconds, 900),
            ("stage timeout", stage_timeout_seconds, 120),
        ):
            if value is not None and (type(value) is not int or not 1 <= value <= maximum):
                raise ValueError(f"{label} must be an integer between 1 and {maximum} seconds")
        run_timeout = RUN_TIMEOUT if run_timeout_seconds is None else timedelta(seconds=run_timeout_seconds)
        run = Run(
            run_id or uuid4().hex, request, retry_limit=retry_limit, revision_limit=revision_limit,
            deadline_at=self.now() + run_timeout,
            provider=provider, stage_timeout_seconds=stage_timeout_seconds,
        )
        self.store.create(run)
        return self._drive(run)

    def drive(self, run_id: str) -> Run:
        return self._drive(self.store.get(run_id))

    def _drive(self, run: Run) -> Run:
        if run.phase not in ACTIVE_PHASES:
            return run
        with self.store.execution_lease(run.id) as lease:
            run = self.store.get(run.id)
            if run.phase in ACTIVE_PHASES and run.deadline_at is None:
                run = self.store.save(run, initialize_deadline(run, self.now()), lease=lease)
            agents = self.agents
            if run.provider.model is not None:
                agents = replace(agents, analyze=OpenAIAnalyst(run.provider.model))
            while run.phase in ACTIVE_PHASES:
                assert run.deadline_at is not None
                remaining = (run.deadline_at - self.now()).total_seconds()
                self.store.renew_execution_lease(
                    run.id, lease, stage_budget=max(0.0, min(stage_timeout_for(run), remaining)),
                )
                transition = advance(run, agents, now=self.now, elapsed_clock=self.elapsed_clock)
                run = self.store.save(run, transition, lease=lease)
            return run

    def decide(self, run_id: str, approval: Approval) -> Run:
        run = self.store.get(run_id)
        return self.store.save(run, decide(run, approval))
