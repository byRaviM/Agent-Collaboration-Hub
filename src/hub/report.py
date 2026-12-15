"""Consolidated user-facing report models and Markdown renderer."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True, slots=True)
class ExchangeEntry:
    """Single visible message exchange preserved with author, task, and timestamp."""

    author: str
    role: str
    task_name: str
    timestamp: str
    body: str


@dataclass(frozen=True, slots=True)
class ConsolidatedReport:
    """Single consolidated report produced at the end of a collaboration run."""

    run_id: str
    project_id: str
    objective: str
    lead_profile_id: str
    contributors: tuple[str, ...]
    stop_reason: str
    recommendation: str
    evidence: tuple[str, ...] = ()
    dissent: tuple[str, ...] = ()
    remaining_decisions: tuple[str, ...] = ()
    exchanges: tuple[ExchangeEntry, ...] = ()
    usage_summary: dict[str, int | None] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize report into a plain JSON-safe dictionary."""
        return {
            "run_id": self.run_id,
            "project_id": self.project_id,
            "objective": self.objective,
            "lead_profile_id": self.lead_profile_id,
            "contributors": list(self.contributors),
            "stop_reason": self.stop_reason,
            "recommendation": self.recommendation,
            "evidence": list(self.evidence),
            "dissent": list(self.dissent),
            "remaining_decisions": list(self.remaining_decisions),
            "exchanges": [asdict(ex) for ex in self.exchanges],
            "usage_summary": dict(self.usage_summary),
        }


def render_report_markdown(report: ConsolidatedReport) -> str:
    """Render one concise human-readable Markdown report."""
    lines = [
        f"# Collaboration Report · `{report.run_id}`",
        "",
        f"- **Objective:** {report.objective}",
        f"- **Lead:** `{report.lead_profile_id}`",
        f"- **Contributors:** {', '.join(f'`{c}`' for c in report.contributors) or 'none'}",
        f"- **Stop reason:** `{report.stop_reason}`",
        "",
        "## Recommendation",
        report.recommendation or "_No final recommendation produced._",
        "",
        "## Evidence",
    ]
    if report.evidence:
        lines.extend(f"- {item}" for item in report.evidence)
    else:
        lines.append("- _None recorded._")

    lines.extend(["", "## Dissent"])
    if report.dissent:
        lines.extend(f"- {item}" for item in report.dissent)
    else:
        lines.append("- _No unresolved dissent._")

    lines.extend(["", "## Remaining Decisions"])
    if report.remaining_decisions:
        lines.extend(f"- {item}" for item in report.remaining_decisions)
    else:
        lines.append("- _None._")

    lines.extend(["", "## Exchanges"])
    for ex in report.exchanges:
        lines.append(f"- **[{ex.timestamp}] {ex.author} ({ex.role} · {ex.task_name}):** {ex.body}")

    return "\n".join(lines) + "\n"
