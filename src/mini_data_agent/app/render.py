"""Plain-text rendering shared by the CLI. Text from data is shown as data, redacted."""

from __future__ import annotations

from typing import Any, Iterable

from mini_data_agent.app.analysis import ExplorationReport
from mini_data_agent.app.evidence import RunEvidence
from mini_data_agent.app.session import Observation
from mini_data_agent.evidence import redact_text

STATUS_MEANING = {
    "completed": "completed: the kernel finished the task; see 'certified' for whether a value is a business result",
    "needs_verification": "needs_verification: no certified result; read the limitations",
    "rejected": "rejected: a policy denial stopped the task",
    "run_error": "run_error: the task failed before a result",
    "budget_exhausted": "budget_exhausted: a hard budget stopped the task",
    "BLOCKED": "BLOCKED: required credentials or authorization are missing; nothing ran",
    "REFUSED": "REFUSED: an explicit operator opt-in was not given; nothing ran",
}

EXIT_CODES = {"completed": 0, "run_error": 1, "rejected": 2, "needs_verification": 3, "budget_exhausted": 4}


def exit_code_for(status: str) -> int:
    """Same mapping as the kernel CLI: 0 completed, 1 run_error, 2 rejected/input, 3 needs_verification, 4 budget."""

    return EXIT_CODES.get(status, 2)


def clean(text: Any, limit: int = 300) -> str:
    """Redacted, single-line, printable rendering of untrusted text."""

    value = redact_text(str(text)).replace("\n", " ").replace("\r", " ")
    value = "".join(ch if ch.isprintable() else "?" for ch in value)
    return value if len(value) <= limit else value[: limit - 1] + "…"


def table(rows: Iterable[dict[str, Any]], columns: list[str]) -> list[str]:
    rows = list(rows)
    widths = {c: max([len(c)] + [len(clean(r.get(c, ""))) for r in rows]) for c in columns}
    out = ["  " + "  ".join(c.ljust(widths[c]) for c in columns), "  " + "  ".join("-" * widths[c] for c in columns)]
    for row in rows:
        out.append("  " + "  ".join(clean(row.get(c, "")).ljust(widths[c]) for c in columns))
    return out


def evidence_section(evidence: RunEvidence | None) -> list[str]:
    lines = ["", "Evidence (content hash re-checked by the kernel EvidenceStore):"]
    if evidence is None or not evidence.evidence:
        lines.append("  (none)")
    else:
        for item in evidence.evidence:
            lines.append(f"  - {item.evidence_id}  tool={item.tool_name}  sha256={item.content_hash[:16]}…  snapshot={item.snapshot_id[:17]}…")
    for error in (evidence.integrity_errors if evidence else []):
        lines.append(f"  ! integrity error: {clean(error)}")
    return lines


def observation_text(observation: Observation, *, title: str | None = None) -> str:
    lines = [title or observation.tool, "=" * len(title or observation.tool)]
    lines.append(f"Mode          : {observation.mode}")
    lines.append(f"Status        : {STATUS_MEANING.get(observation.status, observation.status)}")
    lines.append(f"Certified     : {observation.certified}")
    if observation.task_id:
        lines.append(f"Task id       : {observation.task_id}")
    lines.append(f"Snapshot      : {observation.snapshot_id}")
    if observation.config_hash:
        lines.append(f"Semantic hash : {observation.config_hash}")
    if observation.tool == "data_agent_compute_metric":
        result = observation.result or {}
        if observation.certified:
            lines += [
                "",
                f"CERTIFIED VALUE: {result.get('value')} {result.get('unit')}",
                f"  metric={result.get('metric_id')} version={result.get('version')}",
                f"  plan_hash={result.get('plan_hash')}",
            ]
            components = result.get("components") or {}
            lines.append(
                f"  components: base={components.get('base')} child={components.get('child')} reported={components.get('reported')}"
            )
            lines += ["", "Data-quality rules:"]
            lines += table(result.get("rule_verdicts") or [], ["rule_id", "status"])
        else:
            lines += ["", "NO VALUE PUBLISHED."]
            failed = [v.get("rule_id") for v in (result.get("rule_verdicts") or []) if v.get("status") != "pass"]
            if failed:
                lines.append(f"  failing rules: {', '.join(str(item) for item in failed)}")
    if observation.limitations:
        lines += ["", "Limitations:"] + [f"  - {clean(item, 500)}" for item in observation.limitations]
    lines += evidence_section(observation.evidence)
    return "\n".join(lines)


def exploration_text(report: ExplorationReport) -> str:
    lines = ["Exploration report", "=================="]
    lines.append(f"Mode          : {report.mode}")
    lines.append(f"Status        : {STATUS_MEANING.get(report.status, report.status)}")
    lines.append("Certified     : False (observations are not business results)")
    lines.append(f"Snapshot      : {report.snapshot_id}")
    lines.append(f"Evidence      : {len(report.evidence_ids)} records, hashes re-verified: {report.evidence_verified}")
    for asset in report.assets:
        lines += ["", f"{asset.asset_id}  rows={asset.rows}  evidence={', '.join(asset.evidence_ids[:3])}"]
        rows = [
            {
                "column": c.name,
                "type": c.type,
                "non_null": c.non_null,
                "nulls": c.nulls,
                "distinct": c.distinct,
                "min": c.minimum,
                "max": c.maximum,
                "flags": "; ".join(c.flags),
            }
            for c in asset.columns
        ]
        lines += table(rows, ["column", "type", "non_null", "nulls", "distinct", "min", "max", "flags"])
    lines += ["", "Observed relationships (counts only, unconfirmed):"]
    if not report.relationships:
        lines.append("  (none probed)")
    for rel in report.relationships:
        lines.append(
            f"  - {rel.left}.{rel.left_column} -> {rel.right}.{rel.right_column}: cardinality={rel.observed_cardinality} "
            f"unmatched_child_keys={rel.unmatched_child_keys} flags={rel.flags or '-'} evidence={rel.evidence_id} [{rel.status}]"
        )
        lines.append(f"      counts={rel.counts}")
    if report.limitations:
        lines += ["", "Limitations:"] + [f"  - {clean(item, 500)}" for item in report.limitations]
    return "\n".join(lines)
