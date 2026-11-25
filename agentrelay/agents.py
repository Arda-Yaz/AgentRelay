"""Local agents and their data-only contracts."""

from collections.abc import Callable
from dataclasses import dataclass

from .domain import BriefRequest, Draft, Evidence, Finding, Plan, Review, Verdict


class RetryableAgentError(RuntimeError):
    """Temporary failure from a replay-safe agent."""


def plan_brief(request: BriefRequest) -> Plan:
    return Plan(request.question, request.alternatives)


def collect_evidence(plan: Plan, supplied: tuple[Evidence, ...]) -> tuple[Evidence, ...]:
    order = {alternative: index for index, alternative in enumerate(plan.alternatives)}
    return tuple(sorted(
        (item for item in supplied if item.alternative in order),
        key=lambda item: (order[item.alternative], item.id),
    ))


def draft_brief(plan: Plan, evidence: tuple[Evidence, ...], feedback: str | None) -> Draft:
    findings = []
    for alternative in plan.alternatives:
        records = [item for item in evidence if item.alternative == alternative]
        findings.append(Finding(
            alternative,
            " ".join(item.observation for item in records),
            tuple(item.id for item in records),
        ))
    return Draft(tuple(findings))


def review_brief(plan: Plan, evidence: tuple[Evidence, ...], draft: Draft) -> Review:
    if tuple(finding.alternative for finding in draft.findings) != plan.alternatives:
        return Review(Verdict.REVISE, "Provide one finding for each planned alternative in order.")
    sources = {item.id: item.alternative for item in evidence}
    for finding in draft.findings:
        if not finding.summary.strip() or not finding.evidence_ids or any(
            sources.get(reference) != finding.alternative for reference in finding.evidence_ids
        ):
            return Review(Verdict.REVISE, "Ground each finding in evidence for its own alternative.")
    return Review(Verdict.READY, "Each alternative has a finding linked to its evidence.")


@dataclass(frozen=True)
class Agents:
    """The runner may repeat calls after interruption. Agents must be replay-safe."""

    plan: Callable[[BriefRequest], Plan] = plan_brief
    research: Callable[[Plan, tuple[Evidence, ...]], tuple[Evidence, ...]] = collect_evidence
    analyze: Callable[[Plan, tuple[Evidence, ...], str | None], Draft] = draft_brief
    review: Callable[[Plan, tuple[Evidence, ...], Draft], Review] = review_brief
