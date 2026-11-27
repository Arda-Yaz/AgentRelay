"""Local agents and their data-only contracts."""

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum

from .domain import BriefRequest, Draft, Evidence, Finding, Plan, Review, Verdict


class RetryableAgentError(RuntimeError):
    """Temporary failure from a replay-safe agent."""


class StageTimeout(RetryableAgentError):
    """The cooperative execution deadline has elapsed."""


class ModelOutcome(StrEnum):
    SUCCESS = "success"
    TIMEOUT = "timeout"
    TRANSIENT_ERROR = "transient_error"
    PERMANENT_ERROR = "permanent_error"
    INVALID_RESPONSE = "invalid_response"
    CONFIGURATION_ERROR = "configuration_error"


@dataclass(frozen=True)
class ModelCall:
    outcome: ModelOutcome
    elapsed_ms: float
    input_tokens: int | None = None
    output_tokens: int | None = None


@dataclass(frozen=True)
class StageDeadline:
    expires_at: float
    monotonic: Callable[[], float]
    record_model_call: Callable[[ModelCall], None] | None = None

    def remaining(self) -> float:
        remaining = self.expires_at - self.monotonic()
        if remaining <= 0:
            raise StageTimeout
        return remaining

    def check(self) -> None:
        self.remaining()


def plan_brief(request: BriefRequest, deadline: StageDeadline) -> Plan:
    deadline.check()
    return Plan(request.question, request.alternatives)


def collect_evidence(
    plan: Plan, supplied: tuple[Evidence, ...], deadline: StageDeadline,
) -> tuple[Evidence, ...]:
    order = {}
    for index, alternative in enumerate(plan.alternatives):
        deadline.check()
        order[alternative] = index

    def sort_key(item: Evidence) -> tuple[int, str]:
        deadline.check()
        return order[item.alternative], item.id

    return tuple(sorted(supplied, key=sort_key))


def draft_brief(
    plan: Plan, evidence: tuple[Evidence, ...], feedback: str | None, deadline: StageDeadline,
) -> Draft:
    by_alternative: dict[str, list[Evidence]] = {}
    for item in evidence:
        deadline.check()
        by_alternative.setdefault(item.alternative, []).append(item)

    findings = []
    for alternative in plan.alternatives:
        deadline.check()
        records = by_alternative[alternative]
        findings.append(Finding(
            alternative,
            " ".join(item.observation for item in records),
            tuple(item.id for item in records),
        ))
    return Draft(tuple(findings))


def review_brief(
    plan: Plan, evidence: tuple[Evidence, ...], draft: Draft, deadline: StageDeadline,
) -> Review:
    if tuple(finding.alternative for finding in draft.findings) != plan.alternatives:
        return Review(Verdict.REVISE, "Provide one finding for each planned alternative in order.")
    sources = {}
    for item in evidence:
        deadline.check()
        sources[item.id] = item.alternative
    for finding in draft.findings:
        deadline.check()
        if not finding.summary.strip() or not finding.evidence_ids:
            return Review(Verdict.REVISE, "Ground each finding in evidence for its own alternative.")
        for reference in finding.evidence_ids:
            deadline.check()
            if sources.get(reference) != finding.alternative:
                return Review(Verdict.REVISE, "Ground each finding in evidence for its own alternative.")
    return Review(Verdict.READY, "Each alternative has a finding linked to its evidence.")


@dataclass(frozen=True)
class Agents:
    """The runner may repeat calls after interruption. Agents must be replay-safe."""

    plan: Callable[[BriefRequest, StageDeadline], Plan] = plan_brief
    research: Callable[[Plan, tuple[Evidence, ...], StageDeadline], tuple[Evidence, ...]] = collect_evidence
    analyze: Callable[[Plan, tuple[Evidence, ...], str | None, StageDeadline], Draft] = draft_brief
    review: Callable[[Plan, tuple[Evidence, ...], Draft, StageDeadline], Review] = review_brief
