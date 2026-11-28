"""Central transition policy for the decision-brief lifecycle."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from time import monotonic

from .agents import Agents, ModelCall, RetryableAgentError, StageDeadline, StageTimeout, review_brief
from .domain import ACTIVE_PHASES, Approval, Draft, Evidence, Failure, Finding, Phase, Plan, Review, Run, Verdict

RUN_TIMEOUT = timedelta(seconds=30)
STAGE_TIMEOUT_SECONDS = 5.0


def utc_now() -> datetime:
    return datetime.now(UTC)


def stage_timeout_for(run: Run) -> float:
    return run.stage_timeout_seconds or STAGE_TIMEOUT_SECONDS


class Conflict(RuntimeError):
    """The version or phase no longer matches the requested operation."""


@dataclass(frozen=True)
class Transition:
    run: Run
    event: str
    elapsed_ms: float | None = None
    cause: str | None = None
    model_calls: tuple[ModelCall, ...] = ()


def _move(run: Run, phase: Phase, event: str, **updates: object) -> Transition:
    attempt = run.attempt if phase == run.phase else 0
    return Transition(
        replace(run, phase=phase, version=run.version + 1, attempt=attempt, **updates),
        event,
    )


def initialize_deadline(run: Run, now: datetime) -> Transition:
    if run.phase not in ACTIVE_PHASES or run.deadline_at is not None:
        raise Conflict("run does not need a deadline")
    return _move(run, run.phase, "deadline_initialized", deadline_at=now + RUN_TIMEOUT)


def advance(
    run: Run, agents: Agents, *, now: Callable[[], datetime] = utc_now,
    elapsed_clock: Callable[[], float] = monotonic,
) -> Transition:
    if run.phase not in ACTIVE_PHASES:
        raise Conflict("run has no executable stage")
    if run.deadline_at is None:
        raise ValueError("active run requires an execution deadline")
    remaining = (run.deadline_at - now()).total_seconds()
    if remaining <= 0:
        return _fail(run, "run_deadline_exceeded")

    started = elapsed_clock()
    stage_timeout = stage_timeout_for(run)
    model_calls: list[ModelCall] = []
    deadline = StageDeadline(
        started + min(remaining, stage_timeout), elapsed_clock, model_calls.append,
    )
    # Finish classifying late output within the run budget so stage expiry cannot mask a permanent error.
    validation_deadline = StageDeadline(started + remaining, elapsed_clock)
    transition = None
    cause = None
    try:
        transition = _advance_stage(run, agents, deadline, validation_deadline)
    except StageTimeout:
        cause = "stage_timeout"
    except RetryableAgentError:
        cause = "transient_agent_error"
    except Exception:
        cause = "stage_error"

    elapsed = elapsed_clock() - started
    elapsed_ms = elapsed * 1000
    if now() >= run.deadline_at or elapsed >= remaining:
        transition = _fail(run, "run_deadline_exceeded")
    elif cause == "stage_error":
        transition = _fail(run, cause)
    else:
        if elapsed >= stage_timeout:
            cause = "stage_timeout"
        if cause is not None:
            transition = _retry(run, cause)
    assert transition is not None
    return replace(transition, elapsed_ms=elapsed_ms, model_calls=tuple(model_calls))


def _retry(run: Run, cause: str) -> Transition:
    if run.attempt >= run.retry_limit:
        return _fail(run, "retry_budget_exhausted", cause=cause)
    transition = _move(run, run.phase, "stage_retry")
    return replace(transition, run=replace(transition.run, attempt=run.attempt + 1), cause=cause)


def _fail(run: Run, code: str, *, cause: str | None = None) -> Transition:
    transition = _move(run, Phase.FAILED, "stage_failed", failure=Failure(code, run.phase, cause=cause))
    return replace(transition, cause=cause)


def _advance_stage(
    run: Run, agents: Agents, deadline: StageDeadline, validation_deadline: StageDeadline,
) -> Transition:
    if run.phase == Phase.PLAN:
        plan = agents.plan(run.request, deadline)
        if not isinstance(plan, Plan) or plan != Plan(run.request.question, run.request.alternatives):
            raise ValueError("invalid plan")
        return _move(run, Phase.RESEARCH, "planned", plan=plan)

    plan = run.plan
    if plan is None:
        raise ValueError("the current stage requires a plan")

    if run.phase == Phase.RESEARCH:
        evidence = agents.research(plan, run.request.evidence, deadline)
        covered = _validate_evidence(run.request.evidence, plan, evidence, validation_deadline)
        missing = tuple(name for name in plan.alternatives if name not in covered)
        if missing:
            return _move(
                run, Phase.PARTIAL, "evidence_incomplete", evidence=evidence,
                failure=Failure("insufficient_evidence", run.phase, missing),
            )
        return _move(run, Phase.ANALYZE, "evidence_collected", evidence=evidence)

    if run.phase == Phase.ANALYZE:
        feedback = run.review.feedback if run.review is not None else None
        draft = agents.analyze(plan, run.evidence, feedback, deadline)
        _validate_draft(draft, validation_deadline)
        return _move(run, Phase.REVIEW, "drafted", draft=draft)

    if run.draft is None:
        raise ValueError("review requires a draft")
    review = agents.review(plan, run.evidence, run.draft, deadline)
    if not isinstance(review, Review) or not (
        isinstance(review.verdict, Verdict) and isinstance(review.feedback, str)
    ):
        raise ValueError("invalid review")
    if review.verdict == Verdict.READY:
        if review_brief(plan, run.evidence, run.draft, validation_deadline).verdict != Verdict.READY:
            raise ValueError("review accepted an invalid draft")
        return _move(run, Phase.AWAITING_APPROVAL, "approval_requested", review=review)
    if review.verdict != Verdict.REVISE:
        raise ValueError("unknown review verdict")
    if run.revisions >= run.revision_limit:
        return _move(
            run, Phase.PARTIAL, "review_exhausted", review=review,
            failure=Failure("revision_budget_exhausted", run.phase),
        )
    return _move(
        run, Phase.ANALYZE, "revision_requested", review=review, revisions=run.revisions + 1,
    )


def _validate_evidence(
    supplied: tuple[Evidence, ...], plan: Plan, selected: tuple[Evidence, ...], deadline: StageDeadline,
) -> set[str]:
    if not isinstance(selected, tuple):
        raise ValueError("evidence must be an immutable sequence")
    by_id = {item.id: item for item in supplied}
    order = {alternative: index for index, alternative in enumerate(plan.alternatives)}
    covered = set()
    previous = None
    for item in selected:
        deadline.check()
        if not isinstance(item, Evidence) or by_id.get(item.id) != item:
            raise ValueError("evidence differs from the request")
        key = (order[item.alternative], item.id)
        if previous is not None and key <= previous:
            raise ValueError("evidence must be unique and ordered")
        covered.add(item.alternative)
        previous = key
    return covered


def _validate_draft(draft: Draft, deadline: StageDeadline) -> None:
    if not isinstance(draft, Draft) or not isinstance(draft.findings, tuple):
        raise ValueError("invalid draft")
    for finding in draft.findings:
        deadline.check()
        if not isinstance(finding, Finding) or not (
            isinstance(finding.alternative, str)
            and isinstance(finding.summary, str)
            and isinstance(finding.evidence_ids, tuple)
        ):
            raise ValueError("invalid finding")
        for reference in finding.evidence_ids:
            deadline.check()
            if not isinstance(reference, str):
                raise ValueError("invalid evidence ID")


def decide(run: Run, approval: Approval) -> Transition:
    if run.phase != Phase.AWAITING_APPROVAL:
        raise Conflict("run is not awaiting approval")
    if approval.checkpoint != run.version:
        raise Conflict("approval checkpoint is stale")
    if approval.approved:
        return _move(run, Phase.COMPLETED, "approved", approval=approval)
    return _move(run, Phase.REJECTED, "rejected", approval=approval)
