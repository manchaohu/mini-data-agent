"""Execution gateway.

Every tool call is validated, budgeted, authorized, and audited here.
Policy denial is a call result. The runtime decides whether the task stops.
"""

from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mini_data_agent.connector import ConnectorError, MalformedResult, QueryTimeout
from mini_data_agent.contracts import (
    RUN_MODE_STUB,
    BudgetMeter,
    CanonicalError,
    ContractError,
    Task,
    ToolCall,
    ToolResult,
    canonical_hash,
    sha256_file,
)
from mini_data_agent.semantic_model import config_digest_ok
from mini_data_agent.evidence import AuditLog, EvidenceStore, OutputLimitError, utc_now
from mini_data_agent.fixtures import FixtureError
from mini_data_agent.policy import Policy, PolicyDenied, Scope
from mini_data_agent.preflight import PreflightReport
from mini_data_agent.tools import REGISTRY_VERSION, ToolRegistry


@dataclass
class TaskContext:
    task: Task
    policy: Policy
    scope: Scope
    snapshot_id: str
    database_path: Path
    manifest: dict[str, Any]
    meter: BudgetMeter
    evidence: EvidenceStore
    audit: AuditLog
    preflight: PreflightReport
    connector: Any
    operator_fault: str | None = None
    run_mode: str = RUN_MODE_STUB
    model_version: str | None = None
    seen_call_ids: set[str] = field(default_factory=set)
    call_log: list[dict[str, Any]] = field(default_factory=list)
    last_worker_controls: dict[str, Any] | None = None
    audit_unavailable: bool = False
    query_timeout_ms_override: int | None = None
    semantic_model: Any = None
    semantic_binding: Any = None
    semantic_config_path: Path | None = None
    semantic_config_digest: str | None = None


class Gateway:
    def __init__(self, registry: ToolRegistry | None = None) -> None:
        self.registry = registry or ToolRegistry()

    def dispatch(self, ctx: TaskContext, call: ToolCall | dict[str, Any]) -> ToolResult:
        started = time.perf_counter()
        started_at = utc_now()
        parsed: ToolCall | None = None
        parse_error: ContractError | None = None
        try:
            parsed = call if isinstance(call, ToolCall) else ToolCall.from_dict(call)
        except ContractError as exc:
            parse_error = exc
        try:
            call_id = _call_id(call, parsed)
            if ctx.meter.exhausted():
                result = ToolResult(
                    call_id,
                    "budget_exhausted",
                    error_code="budget_exhausted",
                    safe_message="budget_exhausted",
                )
            else:
                ctx.meter.consume()
                result = self._dispatch_counted(ctx, parsed, parse_error, call_id)
        except (PolicyDenied, ContractError) as exc:
            code = exc.reason if isinstance(exc, PolicyDenied) else exc.code
            result = ToolResult(_call_id(call, parsed), "rejected", error_code=code, safe_message=exc.safe_message)
        except (QueryTimeout, MalformedResult, ConnectorError, OutputLimitError) as exc:
            code = getattr(exc, "code", None) or "run_error"
            result = ToolResult(_call_id(call, parsed), "error", error_code=code, safe_message=code)
        except (FixtureError, CanonicalError, OSError) as exc:
            message = getattr(exc, "safe_message", "run_error")
            result = ToolResult(_call_id(call, parsed), "error", error_code="run_error", safe_message=message)
        except Exception:
            result = ToolResult(_call_id(call, parsed), "error", error_code="run_error", safe_message="run_error")
        latency_ms = max(0, int(round((time.perf_counter() - started) * 1000)))
        self._audit(ctx, parsed, result, latency_ms, started_at)
        return result

    def _dispatch_counted(
        self,
        ctx: TaskContext,
        call: ToolCall | None,
        parse_error: ContractError | None,
        call_id: str,
    ) -> ToolResult:
        if parse_error is not None or call is None:
            code = parse_error.code if parse_error is not None else "malformed_arguments"
            return ToolResult(call_id, "rejected", error_code=code, safe_message=code)
        if call.task_id != ctx.task.task_id:
            return ToolResult(call.call_id, "rejected", error_code="malformed_arguments", safe_message="malformed_arguments")
        if call.call_id in ctx.seen_call_ids:
            return ToolResult(call.call_id, "rejected", error_code="duplicate_call_id", safe_message="duplicate_call_id")
        ctx.seen_call_ids.add(call.call_id)
        if not self.registry.known(call.tool_name):
            return ToolResult(call.call_id, "rejected", error_code="unknown_tool", safe_message="unknown_tool")
        arguments = self.registry.validate_arguments(call.tool_name, call.arguments)
        if not _snapshot_still_bound(ctx):
            return ToolResult(call.call_id, "error", error_code="snapshot_changed", safe_message="snapshot_changed")
        if not config_digest_ok(ctx.semantic_config_path, ctx.semantic_config_digest):
            return ToolResult(
                call.call_id,
                "error",
                error_code="semantic_config_changed",
                safe_message="semantic_config_changed",
            )
        return self.registry.execute(ctx, call, arguments)

    def _audit(
        self,
        ctx: TaskContext,
        parsed: ToolCall | None,
        result: ToolResult,
        latency_ms: int,
        started_at: str,
    ) -> None:
        statement = ""
        argument_hash = None
        if parsed is not None:
            try:
                argument_hash = canonical_hash(parsed.arguments)
            except CanonicalError:
                argument_hash = None
            sql = parsed.arguments.get("sql")
            if isinstance(sql, str):
                statement = sql
        record = {
            "task_id": ctx.task.task_id,
            "call_id": result.call_id,
            "tool_name": parsed.tool_name if parsed is not None else None,
            "policy_version": ctx.policy.policy_version,
            "snapshot_id": ctx.snapshot_id,
            "outcome": result.status,
            "error_code": result.error_code,
            "latency_ms": latency_ms,
            "started_at": started_at,
            "finished_at": utc_now(),
            "evidence_id": result.evidence_id,
            "duckdb_version": ctx.preflight.duckdb_version,
            "sqlglot_version": ctx.preflight.sqlglot_version,
            "registry_version": REGISTRY_VERSION,
            "run_mode": ctx.run_mode,
            "argument_sha256": argument_hash,
            "statement_sha256": hashlib.sha256(statement.encode("utf-8")).hexdigest(),
            "model_version": ctx.model_version,
            "calls_used": ctx.meter.calls_used,
            "steps_used": ctx.meter.steps_used,
        }
        try:
            ctx.audit.append(record)
        except (OSError, FixtureError, CanonicalError):
            ctx.audit_unavailable = True
        ctx.call_log.append(
            {
                "call_id": result.call_id,
                "tool_name": parsed.tool_name if parsed is not None else None,
                "argument_sha256": argument_hash,
                "statement_sha256": record["statement_sha256"],
                "status": result.status,
                "error_code": result.error_code,
                "evidence_id": result.evidence_id,
                "latency_ms": latency_ms,
            }
        )


def _snapshot_still_bound(ctx: TaskContext) -> bool:
    digest = sha256_file(ctx.database_path)
    return digest == ctx.manifest.get("snapshot_sha256") and ctx.snapshot_id == f"snap-{digest}"


def _call_id(raw_call: ToolCall | dict[str, Any], parsed: ToolCall | None) -> str:
    if parsed is not None:
        return parsed.call_id
    if isinstance(raw_call, dict):
        value = raw_call.get("call_id")
        if isinstance(value, str) and value and len(value) <= 80:
            return value
    return "invalid"
