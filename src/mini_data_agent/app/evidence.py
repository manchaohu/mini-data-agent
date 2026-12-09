"""Read back what a run left in its workspace, with the kernel's own checks.

Evidence is read through ``EvidenceStore.read``, which recomputes the content
hash of each payload. The audit log is read through ``AuditLog.read_all``. A
result JSON alone is never trusted. All text shown from payloads is data.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class EvidenceItem:
    evidence_id: str
    tool_name: str | None
    statement: str
    content_hash: str
    snapshot_id: str
    payload: dict[str, Any]


@dataclass
class RunEvidence:
    trace: dict[str, Any] | None
    audit: list[dict[str, Any]]
    evidence: list[EvidenceItem]
    integrity_errors: list[str] = field(default_factory=list)

    @property
    def all_verified(self) -> bool:
        return not self.integrity_errors

    def by_id(self, evidence_id: str) -> EvidenceItem | None:
        return next((item for item in self.evidence if item.evidence_id == evidence_id), None)

    def steps(self) -> list[dict[str, Any]]:
        return list((self.trace or {}).get("steps") or [])

    def step(self, step_id: str) -> dict[str, Any] | None:
        return next((s for s in self.steps() if s.get("step_id") == step_id), None)


def decode_claim(text: str) -> tuple[str, dict[str, Any] | None]:
    """Claims are ``"<prefix> {json}."``. Return the prefix and the object."""

    start = text.find("{")
    if start < 0 or not text.endswith("}."):
        return text, None
    try:
        payload = json.loads(text[start:-1])
    except json.JSONDecodeError:
        return text, None
    return text[:start].strip(), payload if isinstance(payload, dict) else None


def _trace_path(workspace: Path, trace_ref: Any) -> Path | None:
    if not isinstance(trace_ref, str) or not trace_ref.startswith("traces/") or ".." in trace_ref:
        return None
    path = (workspace / trace_ref).resolve()
    if path.parent != (workspace / "traces").resolve() or not path.is_file():
        return None
    return path


def load_run(
    workspace: Path,
    *,
    task_id: str | None,
    trace_ref: str | None,
    evidence_ids: list[str],
    snapshot_id: str | None = None,
) -> RunEvidence:
    from mini_data_agent.evidence import AuditLog, EvidenceStore
    from mini_data_agent.fixtures import FixtureError

    workspace = Path(workspace).resolve()
    errors: list[str] = []
    trace = None
    path = _trace_path(workspace, trace_ref)
    if path is not None:
        try:
            trace = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            errors.append("trace unreadable")
    audit: list[dict[str, Any]] = []
    if task_id and (workspace / "audit.jsonl").is_file():
        try:
            audit = [row for row in AuditLog(workspace).read_all() if row.get("task_id") == task_id]
        except (FixtureError, OSError, ValueError):
            errors.append("audit unreadable")
    ids: list[str] = []
    for evidence_id in evidence_ids:
        if isinstance(evidence_id, str) and evidence_id not in ids:
            ids.append(evidence_id)
    for call in (trace or {}).get("calls") or []:
        evidence_id = call.get("evidence_id") if isinstance(call, dict) else None
        if isinstance(evidence_id, str) and evidence_id not in ids:
            ids.append(evidence_id)
    tools = {
        call.get("evidence_id"): call.get("tool_name")
        for call in (trace or {}).get("calls") or []
        if isinstance(call, dict)
    }
    items: list[EvidenceItem] = []
    if ids and (workspace / "evidence").is_dir():
        store = EvidenceStore(workspace)
        for evidence_id in ids:
            try:
                record, payload = store.read(evidence_id)
            except (FixtureError, OSError, ValueError, KeyError) as exc:
                errors.append(f"{evidence_id}: {getattr(exc, 'safe_message', 'unreadable')}")
                continue
            if snapshot_id is not None and record.snapshot_id != snapshot_id:
                errors.append(f"{evidence_id}: snapshot mismatch")
                continue
            items.append(
                EvidenceItem(
                    evidence_id=evidence_id,
                    tool_name=tools.get(evidence_id),
                    statement=record.statement,
                    content_hash=record.content_hash,
                    snapshot_id=record.snapshot_id,
                    payload=payload,
                )
            )
    elif ids:
        errors.append("evidence directory is missing")
    return RunEvidence(trace=trace, audit=audit, evidence=items, integrity_errors=errors)
