"""Render a stable Markdown decision brief from an approved checkpoint."""

import html
import re

from .domain import Run
from .workflow import Conflict


def _inline(value: str) -> str:
    value = re.sub(r"[\ud800-\udfff]", "\ufffd", value)
    escaped = html.escape(" ".join(value.split()), quote=False)
    return re.sub(r"([\\`*_{}\[\]()#+.!|~-])", r"\\\1", escaped)


def markdown_report(run: Run) -> str:
    result, approval = run.result, run.approval
    if result is None or approval is None or not approval.approved:
        raise Conflict("an approved run is required to export a decision brief")

    links = {item.id: f"evidence-{index + 1}" for index, item in enumerate(run.evidence)}
    lines = [
        "# Decision brief", "", _inline(run.request.question), "",
        f"Approved checkpoint version: **{approval.checkpoint}**", "",
        f"Approved by: {_inline(approval.actor)}", "",
        f"Rationale: {_inline(approval.rationale)}", "",
        "## Findings", "",
    ]
    for finding in result.findings:
        citations = ", ".join(f"[{_inline(key)}](#{links[key]})" for key in finding.evidence_ids)
        lines.extend((
            f"### {_inline(finding.alternative)}", "", _inline(finding.summary),
            "", f"Evidence: {citations}", "",
        ))
    lines.extend(("## Evidence", ""))
    for item in run.evidence:
        lines.extend((
            f'<a id="{links[item.id]}"></a>',
            f"- **{_inline(item.id)}** · {_inline(item.source)} · {_inline(item.observation)}",
            "",
        ))
    return "\n".join(lines)
