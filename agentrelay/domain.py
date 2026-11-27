from dataclasses import asdict, dataclass
from datetime import datetime
from enum import StrEnum
import re


class Phase(StrEnum):
    PLAN = "plan"
    RESEARCH = "research"
    ANALYZE = "analyze"
    REVIEW = "review"
    AWAITING_APPROVAL = "awaiting_approval"
    COMPLETED = "completed"
    PARTIAL = "partial"
    FAILED = "failed"
    REJECTED = "rejected"


ACTIVE_PHASES = frozenset({Phase.PLAN, Phase.RESEARCH, Phase.ANALYZE, Phase.REVIEW})


class Verdict(StrEnum):
    READY = "ready"
    REVISE = "revise"


def _required_text(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value.strip()


@dataclass(frozen=True)
class Evidence:
    id: str
    alternative: str
    observation: str
    source: str


@dataclass(frozen=True)
class BriefRequest:
    question: str
    alternatives: tuple[str, ...]
    evidence: tuple[Evidence, ...]

    @classmethod
    def parse(cls, payload: object) -> "BriefRequest":
        if not isinstance(payload, dict):
            raise ValueError("request must be a JSON object")
        question = _required_text(payload.get("question"), "question")
        raw_alternatives = payload.get("alternatives")
        if not isinstance(raw_alternatives, list) or len(raw_alternatives) < 2:
            raise ValueError("at least two alternatives are required")
        alternatives = tuple(_required_text(value, "alternative") for value in raw_alternatives)
        names = {name.casefold(): name for name in alternatives}
        if len(names) != len(alternatives):
            raise ValueError("alternatives must be unique")

        raw_evidence = payload.get("evidence", [])
        if not isinstance(raw_evidence, list):
            raise ValueError("evidence must be a list")
        records = []
        seen = set()
        for item in raw_evidence:
            if not isinstance(item, dict):
                raise ValueError("each evidence item must be an object")
            evidence_id = _required_text(item.get("id"), "evidence id")
            alternative = _required_text(item.get("alternative"), "evidence alternative")
            if evidence_id in seen:
                raise ValueError("evidence IDs must be unique")
            if alternative.casefold() not in names:
                raise ValueError("evidence refers to an unknown alternative")
            records.append(Evidence(
                id=evidence_id,
                alternative=names[alternative.casefold()],
                observation=_required_text(item.get("observation"), "observation"),
                source=_required_text(item.get("source"), "source"),
            ))
            seen.add(evidence_id)
        return cls(question, alternatives, tuple(records))


@dataclass(frozen=True)
class Plan:
    question: str
    alternatives: tuple[str, ...]


@dataclass(frozen=True)
class Finding:
    alternative: str
    summary: str
    evidence_ids: tuple[str, ...]


@dataclass(frozen=True)
class Draft:
    findings: tuple[Finding, ...]


@dataclass(frozen=True)
class Review:
    verdict: Verdict
    feedback: str


@dataclass(frozen=True)
class Approval:
    checkpoint: int
    approved: bool
    actor: str
    rationale: str

    def __post_init__(self) -> None:
        if type(self.checkpoint) is not int or self.checkpoint < 0:
            raise ValueError("checkpoint must be a non-negative integer")
        if type(self.approved) is not bool:
            raise ValueError("approval decision must be a boolean")
        object.__setattr__(self, "actor", _required_text(self.actor, "actor"))
        object.__setattr__(self, "rationale", _required_text(self.rationale, "rationale"))


@dataclass(frozen=True)
class Failure:
    code: str
    phase: Phase
    missing_alternatives: tuple[str, ...] = ()
    cause: str | None = None


@dataclass(frozen=True)
class ProviderConfig:
    mode: str = "local"
    model: str | None = None

    def __post_init__(self) -> None:
        if self.mode == "local" and self.model is None:
            return
        if (self.mode == "openai" and isinstance(self.model, str)
                and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}", self.model)
                and not self.model.lower().startswith("sk-")):
            return
        raise ValueError("use local mode without a model or openai mode with a valid model identifier")


@dataclass(frozen=True)
class Run:
    id: str
    request: BriefRequest
    phase: Phase = Phase.PLAN
    version: int = 0
    retry_limit: int = 2
    revision_limit: int = 1
    attempt: int = 0
    revisions: int = 0
    plan: Plan | None = None
    evidence: tuple[Evidence, ...] = ()
    draft: Draft | None = None
    review: Review | None = None
    approval: Approval | None = None
    failure: Failure | None = None
    deadline_at: datetime | None = None
    provider: ProviderConfig = ProviderConfig()
    stage_timeout_seconds: int | None = None

    @property
    def result(self) -> Draft | None:
        return self.draft if self.phase == Phase.COMPLETED else None

    def to_dict(self) -> dict:
        checkpoint = asdict(self)
        if self.deadline_at is not None:
            checkpoint["deadline_at"] = self.deadline_at.isoformat()
        return checkpoint
