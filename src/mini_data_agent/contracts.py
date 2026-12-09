"""P1 data contracts.

The required P1 objects come from P1_EXECUTION_KERNEL.md. CORE_PROTOCOLS.md
also requires Task.constraints and ToolCall.idempotency_key. Those two fields
are accepted and recorded. They never grant permissions. Any other unknown
field is rejected. See ADR-0003.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any

SCHEMA_VERSION = "0.1"
RUN_MODE_STUB = "stub"
RUN_MODE_SCRIPTED = "scripted"
RUN_MODE_REAL = "real"
# P3-H workflow runs use no model at all. "none" is the model mode label, so
# a deterministic run is never recorded as real or scripted. See ADR-0008.
RUN_MODE_NONE = "none"
RUN_MODES = frozenset({RUN_MODE_STUB, RUN_MODE_SCRIPTED, RUN_MODE_REAL, RUN_MODE_NONE})

TASK_FIELDS = {
    "task_id",
    "goal",
    "scope_id",
    "budget",
    "acceptance",
    "schema_version",
    "constraints",
}
TOOL_CALL_FIELDS = {
    "call_id",
    "task_id",
    "tool_name",
    "arguments",
    "idempotency_key",
}
BUDGET_FIELDS = {
    "max_calls",
    "max_rows",
    "max_output_bytes",
    "query_timeout_ms",
    "max_steps",
}

_ID_CHARS = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.:-")


class ContractError(Exception):
    def __init__(self, code: str, safe_message: str) -> None:
        super().__init__(safe_message)
        self.code = code
        self.safe_message = safe_message


class CanonicalError(Exception):
    def __init__(self, safe_message: str) -> None:
        super().__init__(safe_message)
        self.safe_message = safe_message


def _require_id(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value or len(value) > 80:
        raise ContractError("malformed_arguments", f"{field_name} is not a valid identifier")
    if any(ch not in _ID_CHARS for ch in value):
        raise ContractError("malformed_arguments", f"{field_name} is not a valid identifier")
    return value


def _require_text(value: Any, field_name: str, *, max_len: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > max_len:
        raise ContractError("malformed_arguments", f"{field_name} is invalid")
    return value


def _positive_int(value: Any, field_name: str) -> int:
    if type(value) is not int or isinstance(value, bool) or value < 1:
        raise ContractError("malformed_arguments", f"{field_name} must be a positive integer")
    return value


def _reject_unknown(payload: dict[str, Any], allowed: set[str]) -> None:
    unknown = sorted(set(payload) - allowed)
    if unknown:
        raise ContractError("unknown_field", "unknown field")


def normalize(value: Any) -> Any:
    """Convert a value to a canonical JSON-ready structure.

    Decimals are strings, dates are ISO-8601, and non-finite floats are
    rejected. Object key order is applied by the serializer.
    """

    if value is None or isinstance(value, str):
        return value
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise CanonicalError("non-finite float")
        return value
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, dict):
        if any(not isinstance(key, str) for key in value):
            raise CanonicalError("non-string object key")
        return {key: normalize(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [normalize(item) for item in value]
    raise CanonicalError("unsupported value type")


def _reject_constant(name: str) -> None:
    raise CanonicalError(name)


def canonical_dumps(value: Any) -> str:
    normalized = normalize(value)
    return json.dumps(
        normalized,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def canonical_hash(value: Any) -> str:
    payload = canonical_dumps(value).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise CanonicalError("duplicate key")
        result[key] = value
    return result


def parse_json_strict(raw: str, *, reject_duplicate_keys: bool = False) -> Any:
    """Strict JSON parse. ``reject_duplicate_keys`` (MDA-01-R m1) refuses a repeated key in any
    object, nested ones included, instead of keeping the last. Off by default so the
    model-reply and kernel call sites behave exactly as before."""

    try:
        if reject_duplicate_keys:
            return json.loads(raw, parse_constant=_reject_constant, object_pairs_hook=_unique_pairs)
        return json.loads(raw, parse_constant=_reject_constant)
    except CanonicalError as exc:
        raise CanonicalError(exc.safe_message) from None
    except json.JSONDecodeError as exc:
        raise CanonicalError("invalid json") from exc


@dataclass
class Budget:
    max_calls: int
    max_rows: int
    max_output_bytes: int
    query_timeout_ms: int
    max_steps: int

    @classmethod
    def from_dict(cls, payload: Any) -> "Budget":
        if not isinstance(payload, dict):
            raise ContractError("malformed_arguments", "budget must be an object")
        _reject_unknown(payload, BUDGET_FIELDS)
        missing = BUDGET_FIELDS - set(payload)
        if missing:
            raise ContractError("malformed_arguments", "budget is missing a field")
        return cls(
            max_calls=_positive_int(payload["max_calls"], "max_calls"),
            max_rows=_positive_int(payload["max_rows"], "max_rows"),
            max_output_bytes=_positive_int(payload["max_output_bytes"], "max_output_bytes"),
            query_timeout_ms=_positive_int(payload["query_timeout_ms"], "query_timeout_ms"),
            max_steps=_positive_int(payload["max_steps"], "max_steps"),
        )

    def to_dict(self) -> dict[str, int]:
        return {
            "max_calls": self.max_calls,
            "max_rows": self.max_rows,
            "max_output_bytes": self.max_output_bytes,
            "query_timeout_ms": self.query_timeout_ms,
            "max_steps": self.max_steps,
        }


@dataclass
class BudgetMeter:
    budget: Budget
    calls_used: int = 0
    steps_used: int = 0

    def exhausted(self) -> bool:
        return (
            self.calls_used >= self.budget.max_calls
            or self.steps_used >= self.budget.max_steps
        )

    def consume(self) -> None:
        """Count one gateway dispatch attempt as one call and one step.

        Malformed, unknown, duplicate, and denied attempts count. An attempt
        that finds the meter already exhausted is budget_exhausted and is not
        executed. max_steps and max_calls are both attempt ceilings in P1.
        """

        self.calls_used += 1
        self.steps_used += 1


@dataclass
class Task:
    task_id: str
    goal: str
    scope_id: str
    budget: Budget
    acceptance: dict[str, Any]
    schema_version: str = SCHEMA_VERSION
    constraints: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, payload: Any) -> "Task":
        if not isinstance(payload, dict):
            raise ContractError("malformed_arguments", "task must be an object")
        _reject_unknown(payload, TASK_FIELDS)
        for required in ("task_id", "goal", "scope_id", "budget", "acceptance"):
            if required not in payload:
                raise ContractError("malformed_arguments", "task is missing a field")
        schema_version = payload.get("schema_version", SCHEMA_VERSION)
        if schema_version != SCHEMA_VERSION:
            raise ContractError("malformed_arguments", "unsupported schema_version")
        acceptance = payload["acceptance"]
        if not isinstance(acceptance, dict):
            raise ContractError("malformed_arguments", "acceptance must be an object")
        constraints = payload.get("constraints", {})
        if not isinstance(constraints, dict):
            raise ContractError("malformed_arguments", "constraints must be an object")
        return cls(
            task_id=_require_id(payload["task_id"], "task_id"),
            goal=_require_text(payload["goal"], "goal", max_len=2000),
            scope_id=_require_id(payload["scope_id"], "scope_id"),
            budget=Budget.from_dict(payload["budget"]),
            acceptance=normalize(acceptance),
            schema_version=schema_version,
            constraints=normalize(constraints),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "task_id": self.task_id,
            "goal": self.goal,
            "scope_id": self.scope_id,
            "budget": self.budget.to_dict(),
            "acceptance": self.acceptance,
            "constraints": self.constraints,
        }


@dataclass(frozen=True)
class ToolCall:
    call_id: str
    task_id: str
    tool_name: str
    arguments: dict[str, Any]
    idempotency_key: str | None = None

    @classmethod
    def from_dict(cls, payload: Any) -> "ToolCall":
        if not isinstance(payload, dict):
            raise ContractError("malformed_arguments", "tool call must be an object")
        _reject_unknown(payload, TOOL_CALL_FIELDS)
        for required in ("call_id", "task_id", "tool_name", "arguments"):
            if required not in payload:
                raise ContractError("malformed_arguments", "tool call is missing a field")
        arguments = payload["arguments"]
        if not isinstance(arguments, dict):
            raise ContractError("malformed_arguments", "arguments must be an object")
        idempotency_key = payload.get("idempotency_key")
        if idempotency_key is not None:
            idempotency_key = _require_id(idempotency_key, "idempotency_key")
        return cls(
            call_id=_require_id(payload["call_id"], "call_id"),
            task_id=_require_id(payload["task_id"], "task_id"),
            tool_name=_require_id(payload["tool_name"], "tool_name"),
            arguments=arguments,
            idempotency_key=idempotency_key,
        )

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "call_id": self.call_id,
            "task_id": self.task_id,
            "tool_name": self.tool_name,
            "arguments": self.arguments,
        }
        if self.idempotency_key is not None:
            payload["idempotency_key"] = self.idempotency_key
        return payload


@dataclass(frozen=True)
class ToolResult:
    call_id: str
    status: str
    evidence_id: str | None = None
    error_code: str | None = None
    safe_message: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"call_id": self.call_id, "status": self.status}
        if self.evidence_id is not None:
            payload["evidence_id"] = self.evidence_id
        if self.error_code is not None:
            payload["error_code"] = self.error_code
        if self.safe_message is not None:
            payload["safe_message"] = self.safe_message
        return payload


@dataclass(frozen=True)
class Claim:
    text: str
    evidence_ids: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {"text": self.text, "evidence_ids": list(self.evidence_ids)}


@dataclass(frozen=True)
class TaskResult:
    task_id: str
    status: str
    claims: tuple[Claim, ...]
    evidence_ids: tuple[str, ...]
    limitations: tuple[str, ...]
    trace_ref: str | None
    run_mode: str = RUN_MODE_STUB
    schema_version: str = SCHEMA_VERSION
    # P3-H additive block. None keeps the legacy result object byte-for-byte.
    execution: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        payload = {
            "schema_version": self.schema_version,
            "task_id": self.task_id,
            "status": self.status,
            "claims": [claim.to_dict() for claim in self.claims],
            "evidence_ids": list(self.evidence_ids),
            "limitations": list(self.limitations),
            "trace_ref": self.trace_ref,
            "run_mode": self.run_mode,
        }
        if self.execution is not None:
            payload["execution_mode"] = self.execution.get("execution_mode")
            payload["execution"] = dict(self.execution)
        return payload


def sha256_bytes(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def sha256_file(path: Any) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()
