"""Central transition policy for the decision-brief lifecycle."""

from dataclasses import dataclass, replace

from .agents import Agents, RetryableAgentError
from .domain import ACTIVE_PHASES, Approval, Failure, Phase, Run, Verdict


class Conflict(RuntimeError):
    """The version or phase no longer matches the requested operation."""


@dataclass(frozen=True)
class Transition:
    run: Run
    event: str


def _move(run: Run, phase: Phase, event: str, **updates: object) -> Transition:
    attempt = run.attempt if phase == run.phase else 0
    return Transition(
        replace(run, phase=phase, version=run.version + 1, attempt=attempt, **updates),
        event,
    )


def advance(run: Run, agents: Agents) -> Transition:
    if run.phase not in ACTIVE_PHASES:
        raise Conflict("run has no executable stage")
    try:
        return _advance_stage(run, agents)
    except RetryableAgentError:
        if run.attempt < run.retry_limit:
            return Transition(
                replace(run, version=run.version + 1, attempt=run.attempt + 1),
                "stage_retry",
            )
        return _fail(run, "retry_budget_exhausted")
    except Exception:
        return _fail(run, "stage_error")


def _fail(run: Run, code: str) -> Transition:
    return _move(run, Phase.FAILED, "stage_failed", failure=Failure(code, run.phase))


def _advance_stage(run: Run, agents: Agents) -> Transition:
    if run.phase == Phase.PLAN:
        return _move(run, Phase.RESEARCH, "planned", plan=agents.plan(run.request))

    plan = run.plan
    if plan is None:
        raise ValueError("the current stage requires a plan")

    if run.phase == Phase.RESEARCH:
        evidence = agents.research(plan, run.request.evidence)
        covered = {item.alternative for item in evidence}
        missing = tuple(name for name in plan.alternatives if name not in covered)
        if missing:
            return _move(
                run, Phase.PARTIAL, "evidence_incomplete", evidence=evidence,
                failure=Failure("insufficient_evidence", run.phase, missing),
            )
        return _move(run, Phase.ANALYZE, "evidence_collected", evidence=evidence)

    if run.phase == Phase.ANALYZE:
        feedback = run.review.feedback if run.review is not None else None
        draft = agents.analyze(plan, run.evidence, feedback)
        return _move(run, Phase.REVIEW, "drafted", draft=draft)

    if run.draft is None:
        raise ValueError("review requires a draft")
    review = agents.review(plan, run.evidence, run.draft)
    if review.verdict == Verdict.READY:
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


def decide(run: Run, approval: Approval) -> Transition:
    if run.phase != Phase.AWAITING_APPROVAL:
        raise Conflict("run is not awaiting approval")
    if approval.checkpoint != run.version:
        raise Conflict("approval checkpoint is stale")
    if approval.approved:
        return _move(run, Phase.COMPLETED, "approved", approval=approval)
    return _move(run, Phase.REJECTED, "rejected", approval=approval)
