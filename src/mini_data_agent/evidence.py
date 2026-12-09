"""Append-only evidence and audit records.

Payloads are redacted, then hashed as canonical UTF-8 JSON with sorted keys.
The audit stream stores outcomes and identifiers. It does not store result rows.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from mini_data_agent.contracts import canonical_dumps, canonical_hash, normalize
from mini_data_agent.fixtures import FixtureError, workspace_file
from mini_data_agent.secure_fs import create_private_text, make_private_dir, open_private_append

_SECRET = re.compile(
    r"(?i)\b(password|passwd|secret|token|api[_-]?key|authorization)\b(\s*[:=]\s*)(\S+)"
)


def redact_text(value: str) -> str:
    return _SECRET.sub(lambda match: f"{match.group(1)}{match.group(2)}[REDACTED]", value)


def redact(value: Any) -> Any:
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, list):
        return [redact(item) for item in value]
    if isinstance(value, dict):
        return {str(key): redact(item) for key, item in value.items()}
    return value


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class Evidence:
    evidence_id: str
    task_id: str
    call_id: str
    snapshot_id: str
    source_ref: str
    statement: str
    result_ref: str
    content_hash: str
    captured_at: str
    truncated: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "evidence_id": self.evidence_id,
            "task_id": self.task_id,
            "call_id": self.call_id,
            "snapshot_id": self.snapshot_id,
            "source_ref": self.source_ref,
            "statement": self.statement,
            "result_ref": self.result_ref,
            "content_hash": self.content_hash,
            "captured_at": self.captured_at,
            "truncated": self.truncated,
        }


class OutputLimitError(Exception):
    """The final tool payload cannot fit in the declared byte budget."""

    def __init__(self) -> None:
        super().__init__("output_limit")
        self.code = "output_limit"
        self.safe_message = "output_limit"


def payload_size(payload: dict[str, Any]) -> int:
    """Byte length of the canonical tool payload, excluding audit and transport."""

    return len(canonical_dumps(payload).encode("utf-8"))


def fit_payload(payload: dict[str, Any], max_bytes: int, *, shrink_keys: tuple[str, ...]) -> dict[str, Any]:
    """Shrink list or object fields until the canonical payload fits.

    The budget is the canonical UTF-8 form of the final tool data only.
    Evidence metadata, audit records, and the worker transport envelope are
    outside this budget. If the payload with those fields emptied still does
    not fit, raise OutputLimitError instead of storing an oversized result.
    """

    if type(max_bytes) is not int or max_bytes < 1:
        raise OutputLimitError()
    current = redact(normalize(payload))
    if not isinstance(current, dict):
        raise OutputLimitError()
    if payload_size(current) <= max_bytes:
        return current
    current = dict(current)
    current["truncated"] = True
    _sync_result_metadata(current)
    for key in shrink_keys:
        value = current.get(key)
        if isinstance(value, list):
            value = list(value)
            while value:
                trial = dict(current)
                trial[key] = value
                _sync_result_metadata(trial)
                if payload_size(trial) <= max_bytes:
                    break
                value.pop()
            else:
                value = []
            current[key] = value
            _sync_result_metadata(current)
        elif isinstance(value, dict):
            value = dict(value)
            while value:
                trial = dict(current)
                trial[key] = value
                _sync_result_metadata(trial)
                if payload_size(trial) <= max_bytes:
                    break
                value.pop(next(iter(value)))
            else:
                value = {}
            current[key] = value
            _sync_result_metadata(current)
    _sync_result_metadata(current)
    if payload_size(current) > max_bytes:
        raise OutputLimitError()
    return current


def _sync_result_metadata(payload: dict[str, Any]) -> None:
    """Keep count and cardinality fields inside the measured payload."""

    if isinstance(payload.get("rows"), list):
        payload["returned_rows"] = len(payload["rows"])
    if isinstance(payload.get("assets"), list):
        payload["returned_rows"] = len(payload["assets"])
    if payload.get("truncated"):
        payload.pop("aggregate_row_count", None)


class EvidenceStore:
    def __init__(self, workspace: Path) -> None:
        self.workspace = workspace
        self.directory = workspace / "evidence"
        make_private_dir(self.directory)
        if self.directory.is_symlink() or self.directory.resolve().parent != workspace.resolve():
            raise FixtureError("path_escape", "evidence directory escapes the workspace")

    def write(
        self,
        *,
        task_id: str,
        call_id: str,
        snapshot_id: str,
        source_ref: str,
        statement: str,
        payload: dict[str, Any],
        truncated: bool,
        max_output_bytes: int,
    ) -> Evidence:
        safe_payload = redact(normalize(payload))
        if not isinstance(safe_payload, dict) or payload_size(safe_payload) > max_output_bytes:
            raise OutputLimitError()
        digest = canonical_hash(safe_payload)
        evidence_id = f"ev-{uuid.uuid4().hex}"
        result_name = f"{evidence_id}.payload.json"
        meta_name = f"{evidence_id}.json"
        result_ref = f"evidence/{result_name}"
        record = Evidence(
            evidence_id=evidence_id,
            task_id=task_id,
            call_id=call_id,
            snapshot_id=snapshot_id,
            source_ref=redact_text(source_ref),
            statement=redact_text(statement),
            result_ref=result_ref,
            content_hash=digest,
            captured_at=utc_now(),
            truncated=truncated,
        )
        self._create(result_name, canonical_dumps(safe_payload) + "\n")
        self._create(meta_name, canonical_dumps(record.to_dict()) + "\n")
        return record

    def _create(self, name: str, text: str) -> None:
        path = self.directory / name
        if path.parent != self.directory or path.exists() or path.is_symlink():
            raise FixtureError("evidence_exists", "evidence records are append-only")
        try:
            create_private_text(path, text)
        except FileExistsError as exc:
            raise FixtureError("evidence_exists", "evidence records are append-only") from exc

    def read(self, evidence_id: str) -> tuple[Evidence, dict[str, Any]]:
        if not evidence_id.startswith("ev-") or "/" in evidence_id or "\\" in evidence_id:
            raise FixtureError("evidence_missing", "evidence id is invalid")
        meta_path = self.directory / f"{evidence_id}.json"
        payload_path = self.directory / f"{evidence_id}.payload.json"
        if not meta_path.is_file() or not payload_path.is_file():
            raise FixtureError("evidence_missing", "evidence record is missing")
        import json

        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        payload = json.loads(payload_path.read_text(encoding="utf-8"))
        if canonical_hash(payload) != meta.get("content_hash"):
            raise FixtureError("evidence_corrupt", "evidence hash does not match the payload")
        evidence = Evidence(
            evidence_id=meta["evidence_id"],
            task_id=meta["task_id"],
            call_id=meta["call_id"],
            snapshot_id=meta["snapshot_id"],
            source_ref=meta["source_ref"],
            statement=meta["statement"],
            result_ref=meta["result_ref"],
            content_hash=meta["content_hash"],
            captured_at=meta["captured_at"],
            truncated=bool(meta["truncated"]),
        )
        return evidence, payload


class AuditLog:
    def __init__(self, workspace: Path) -> None:
        self.path = workspace_file(workspace, "audit.jsonl")
        if not self.path.exists():
            try:
                create_private_text(self.path, "")
            except FileExistsError:
                pass

    def append(self, record: dict[str, Any]) -> None:
        line = canonical_dumps(redact(normalize(record)))
        with open_private_append(self.path) as handle:
            handle.write(line + "\n")

    def read_all(self) -> list[dict[str, Any]]:
        import json

        if not self.path.is_file():
            return []
        rows = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rows.append(json.loads(line))
        return rows
