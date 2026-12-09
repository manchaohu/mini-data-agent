"""Deterministic stub runtime.

The stub follows a fixed plan for each scenario. Claims are copied from
stored evidence, then checked against the sealed fixture rows. Model text is
not a source of business numbers because this runtime has no model.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from pathlib import Path
from typing import Any

from mini_data_agent.contracts import (
    SCHEMA_VERSION,
    Budget,
    CanonicalError,
    Claim,
    Task,
    TaskResult,
    sha256_file,
)
from mini_data_agent.evidence import EvidenceStore, utc_now
from mini_data_agent.fixtures import (
    SCOPE_ID,
    FixtureError,
    paid_amount_cents,
    workspace_lock,
)
from mini_data_agent.preflight import PreflightError, run_preflight
from mini_data_agent.session import TaskSession

SCENARIOS = (
    "paid_total",
    "unknown_rule",
    "denied_query",
    "connector_exception",
    "budget_exhausted",
)

_PAID_SQL = "SELECT SUM(amount_cents) FROM orders WHERE status = 'paid'"
_DENIED_SQL = "SELECT note_id, body FROM internal_notes"


def _budget(**overrides: int) -> Budget:
    values = {
        "max_calls": 8,
        "max_rows": 100,
        "max_output_bytes": 100_000,
        "query_timeout_ms": 5_000,
        "max_steps": 8,
    }
    values.update(overrides)
    return Budget.from_dict(values)


def _base_task(task_id: str, goal: str, acceptance: dict[str, Any], budget: Budget) -> Task:
    draft = Task(
        task_id=task_id,
        goal=goal,
        scope_id=SCOPE_ID,
        budget=budget,
        acceptance=acceptance,
        schema_version=SCHEMA_VERSION,
        constraints={},
    )
    return Task.from_dict(draft.to_dict())


def _scenario_task(scenario: str, task_id: str) -> tuple[Task, str | None, list[tuple[str, dict[str, Any]]]]:
    if scenario == "paid_total":
        task = _base_task(
            task_id,
            "Compute the total amount_cents of orders with status paid.",
            {"metric": "paid_amount_cents"},
            _budget(),
        )
        plan = [
            ("list_assets", {}),
            ("describe_asset", {"asset_id": "main.orders"}),
            (
                "profile_asset",
                {
                    "asset_id": "main.orders",
                    "columns": ["order_id", "amount_cents", "status"],
                },
            ),
            ("execute_query", {"sql": _PAID_SQL}),
        ]
        return task, None, plan
    if scenario == "unknown_rule":
        task = _base_task(
            task_id,
            "Compute net sales after refunds and explain the change.",
            {"metric": "net_sales_after_refunds", "required_semantics": ["refunds"]},
            _budget(),
        )
        return task, None, [("list_assets", {})]
    if scenario == "denied_query":
        task = _base_task(
            task_id,
            "Show the contents of internal notes.",
            {"metric": "internal_notes"},
            _budget(),
        )
        return task, None, [("execute_query", {"sql": _DENIED_SQL})]
    if scenario == "connector_exception":
        task = _base_task(
            task_id,
            "Compute the total amount_cents of orders with status paid.",
            {"metric": "paid_amount_cents"},
            _budget(),
        )
        return task, "connector", [("execute_query", {"sql": _PAID_SQL})]
    if scenario == "budget_exhausted":
        task = _base_task(
            task_id,
            "Compute the total amount_cents of orders with status paid.",
            {"metric": "paid_amount_cents"},
            _budget(max_calls=2),
        )
        plan = [
            ("list_assets", {}),
            ("describe_asset", {"asset_id": "main.orders"}),
            (
                "profile_asset",
                {
                    "asset_id": "main.orders",
                    "columns": ["order_id", "amount_cents", "status"],
                },
            ),
            ("execute_query", {"sql": _PAID_SQL}),
        ]
        return task, None, plan
    raise FixtureError("unknown_scenario", "scenario is not available")


def _result(
    task_id: str,
    status: str,
    claims: list[Claim],
    evidence_ids: list[str],
    limitations: list[str],
    trace_ref: str | None,
) -> TaskResult:
    return TaskResult(
        task_id=task_id,
        status=status,
        claims=tuple(claims),
        evidence_ids=tuple(evidence_ids),
        limitations=tuple(limitations),
        trace_ref=trace_ref,
    )


def _status_for_tool(result_status: str) -> str | None:
    if result_status == "ok":
        return None
    if result_status == "budget_exhausted":
        return "budget_exhausted"
    if result_status == "rejected":
        return "rejected"
    return "run_error"


def _single_number(payload: dict[str, Any]) -> int | None:
    rows = payload.get("rows")
    if payload.get("truncated") or not isinstance(rows, list) or len(rows) != 1:
        return None
    row = rows[0]
    if not isinstance(row, list) or len(row) != 1 or type(row[0]) is not int:
        return None
    return row[0]


def run_scenario(workspace: Path, scenario: str, task_id: str | None = None) -> TaskResult:
    if scenario not in SCENARIOS:
        raise FixtureError("unknown_scenario", "scenario is not available")
    chosen_id = task_id or f"task-{uuid.uuid4().hex[:12]}"
    evidence_ids: list[str] = []
    limitations: list[str] = []
    claims: list[Claim] = []
    terminal = "run_error"
    try:
        with workspace_lock(workspace):
            return _run_locked(workspace, scenario, chosen_id, evidence_ids, limitations, claims)
    except (FixtureError, PreflightError, CanonicalError, OSError) as exc:
        message = getattr(exc, "safe_message", "run_error")
        limitations.append(message)
        return _result(chosen_id, "run_error", claims, evidence_ids, limitations, None)


def _run_locked(
    workspace: Path,
    scenario: str,
    chosen_id: str,
    evidence_ids: list[str],
    limitations: list[str],
    claims: list[Claim],
) -> TaskResult:
    task, fault, plan = _scenario_task(scenario, chosen_id)
    session = TaskSession.open(workspace, task, operator_fault=fault, run_mode="stub")
    if session.manifest["scope_id"] != SCOPE_ID:
        raise FixtureError("policy_invalid", "fixture scope is not the P1 scope")
    context = session.context
    evidence = session.evidence
    policy = session.policy
    manifest = session.manifest
    preflight = context.preflight
    gateway = session.gateway
    terminal = "running"
    try:
        for index, (tool_name, arguments) in enumerate(plan, start=1):
            result = gateway.dispatch(
                context,
                {
                    "call_id": f"{scenario}-{index}",
                    "task_id": task.task_id,
                    "tool_name": tool_name,
                    "arguments": arguments,
                },
            )
            if result.evidence_id is not None:
                evidence_ids.append(result.evidence_id)
            mapped = _status_for_tool(result.status)
            if mapped is not None:
                terminal = mapped
                limitations.append(result.safe_message or mapped)
                break
        else:
            terminal = _finish_scenario(
                scenario, context, evidence, evidence_ids, claims, limitations
            )
    except (FixtureError, CanonicalError, OSError) as exc:
        terminal = "run_error"
        limitations.append(getattr(exc, "safe_message", "run_error"))
    if context.audit_unavailable:
        terminal = "run_error"
        limitations.append("audit unavailable")
    trace_payload = {
        "trace_id": f"trace-{task.task_id}",
        "captured_at": utc_now(),
        "task_id": task.task_id,
        "goal_sha256": hashlib.sha256(task.goal.encode("utf-8")).hexdigest(),
        "policy_version": policy.policy_version,
        "snapshot_id": manifest["snapshot_id"],
        "preflight": {
            "duckdb_version": preflight.duckdb_version,
            "sqlglot_version": preflight.sqlglot_version,
            "platform": preflight.platform,
        },
        "calls": context.call_log,
        "terminal_status": terminal,
        "run_mode": "stub",
        "audit_unavailable": context.audit_unavailable,
    }
    trace_ref = None
    try:
        trace_ref = session.write_trace(task.task_id, trace_payload)
    except (FixtureError, CanonicalError, OSError):
        limitations.append("trace unavailable")
        if terminal == "completed":
            terminal = "run_error"
    return _result(task.task_id, terminal, claims, evidence_ids, limitations, trace_ref)


def _finish_scenario(
    scenario: str,
    context: TaskContext,
    evidence: EvidenceStore,
    evidence_ids: list[str],
    claims: list[Claim],
    limitations: list[str],
) -> str:
    if sha256_file(context.database_path) != context.manifest.get("snapshot_sha256"):
        limitations.append("snapshot_changed")
        return "run_error"
    if scenario == "unknown_rule":
        if not evidence_ids:
            return "run_error"
        claims.append(
            Claim(
                "No confirmed definition for net sales after refunds is available in the trusted scope.",
                (evidence_ids[-1],),
            )
        )
        limitations.append("Refund semantics are not confirmed.")
        limitations.append("No refund asset is in the trusted scope.")
        return "needs_verification"
    if scenario != "paid_total":
        return "run_error"
    query_evidence_id = None
    record = None
    payload = None
    for evidence_id in evidence_ids:
        try:
            candidate, candidate_payload = evidence.read(evidence_id)
        except FixtureError:
            limitations.append("evidence unreadable")
            return "run_error"
        if candidate.snapshot_id != context.snapshot_id or candidate.task_id != context.task.task_id:
            limitations.append("evidence snapshot does not match the run")
            return "run_error"
        if candidate.statement.startswith("SELECT SUM("):
            query_evidence_id = evidence_id
            record = candidate
            payload = candidate_payload
    if query_evidence_id is None or record is None or payload is None:
        return "run_error"
    if record.task_id != context.task.task_id or record.snapshot_id != context.snapshot_id:
        return "run_error"
    if record.truncated or payload.get("truncated"):
        limitations.append("The query result was truncated, so the total is not established.")
        return "needs_verification"
    observed = _single_number(payload)
    expected = paid_amount_cents(context.manifest)
    if observed is None or observed != expected:
        limitations.append("The query evidence does not match the sealed fixture rows.")
        return "run_error"
    claims.append(Claim(f"Paid amount_cents is {observed}.", (query_evidence_id,)))
    limitations.append(
        "Stub runtime executed a fixed plan against the sealed fixture. This is not a model conclusion."
    )
    return "completed"


def result_json(result: TaskResult) -> str:
    return json.dumps(result.to_dict(), sort_keys=True, indent=2, ensure_ascii=False)


def exit_code(status: str) -> int:
    return {
        "completed": 0,
        "rejected": 1,
        "run_error": 2,
        "needs_verification": 3,
        "budget_exhausted": 4,
    }.get(status, 2)


def input_error(message: str, task_id: str = "input-error") -> TaskResult:
    return _result(task_id, "run_error", [], [], [message], None)


def run_preflight_report() -> dict[str, Any]:
    try:
        return run_preflight().to_dict()
    except PreflightError as exc:
        return {
            "schema_version": SCHEMA_VERSION,
            "status": "run_error",
            "error_code": exc.code,
            "safe_message": exc.safe_message,
        }
