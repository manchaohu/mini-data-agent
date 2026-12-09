"""Dynamic agent loop.

Each round asks the configured adapter for one action. The loop does not
contain a dataset plan. Tool calls go through the P1 gateway. The model
request is only the bounded context: no manifest, oracle, connector, or
database handle.
"""

from __future__ import annotations

import hashlib
import time
import uuid
from pathlib import Path
from typing import Any, Protocol

from mini_data_agent.acceptance import acceptance_from_goal, public_acceptance
from mini_data_agent.actions import (
    Abstain,
    ActionError,
    CallTool,
    Clarify,
    Finish,
    LoadSkill,
    action_name,
    field_error,
    parse_action,
    sanitize_field_error,
)
from mini_data_agent.budgets import (
    NO_PROGRESS_LIMIT,
    QUERY_CLEANUP_GRACE_S,
    QUERY_TRANSPORT_GRACE_S,
    AgentBudget,
    checked_budget,
)
from mini_data_agent.context_builder import ContextOverflow, build_request, schemas_for_dispatch
from mini_data_agent.contracts import (
    RUN_MODE_REAL,
    RUN_MODE_SCRIPTED,
    SCHEMA_VERSION,
    CanonicalError,
    Claim,
    ContractError,
    Task,
    TaskResult,
)
from mini_data_agent.evidence import redact_text, utc_now
from mini_data_agent.fixtures import FixtureError, load_sealed_workspace, workspace_lock
from mini_data_agent.model_protocol import ModelTurn, ProviderFailure, transport_envelope
from mini_data_agent.observation import ObservationOverflow, build_observation, protocol_observation
from mini_data_agent.preflight import PreflightError
from mini_data_agent.session import TaskSession, bounded_model_version
from mini_data_agent.skills_registry import SkillError, SkillRegistry
from mini_data_agent.verifier import verify_finish

_POLICY_DENIALS = frozenset(
    {
        "relation_not_allowed",
        "unknown_asset",
        "unknown_column",
        "system_relation",
        "table_function",
        "unknown_function",
        "unsupported_syntax",
        "recursive_cte",
        "multi_statement",
        "invalid_identifier",
    }
)


class Clock(Protocol):
    def now(self) -> float: ...


class MonotonicClock:
    def now(self) -> float:
        return time.monotonic()


def run_agent(
    workspace: Path,
    *,
    goal: str,
    run_mode: str,
    adapter: Any,
    task_id: str | None = None,
    budget: AgentBudget | None = None,
    clock: Clock | None = None,
    model_version: str | None = None,
    connector: Any = None,
    operator_fault: str | None = None,
    registry: SkillRegistry | None = None,
    acceptance: dict[str, Any] | None = None,
    semantic_config: str | None = None,
    execution_mode: str | None = None,
) -> TaskResult:
    if execution_mode not in {None, "autonomous"}:
        raise FixtureError("invalid_run_mode", "the agent loop runs only the autonomous execution mode")
    if run_mode not in {RUN_MODE_SCRIPTED, RUN_MODE_REAL}:
        raise FixtureError("invalid_run_mode", "run mode is not available")
    chosen_budget = budget or checked_budget()
    chosen_id = task_id or f"task-{uuid.uuid4().hex[:12]}"
    label = model_version if run_mode == RUN_MODE_REAL else "scripted-model"
    try:
        with workspace_lock(workspace):
            return _run_locked(
                workspace,
                goal=goal,
                run_mode=run_mode,
                adapter=adapter,
                task_id=chosen_id,
                budget=chosen_budget,
                clock=clock or MonotonicClock(),
                model_version=label,
                connector=connector,
                operator_fault=operator_fault,
                registry=registry,
                acceptance=acceptance,
                semantic_config=semantic_config,
                execution_mode=execution_mode,
            )
    except (FixtureError, PreflightError, CanonicalError, ContractError, OSError) as exc:
        message = getattr(exc, "safe_message", "run_error")
        return _task_result(chosen_id, "run_error", [], [], [str(message)], None, run_mode)


def _run_locked(
    workspace: Path,
    *,
    goal: str,
    run_mode: str,
    adapter: Any,
    task_id: str,
    budget: AgentBudget,
    clock: Clock,
    model_version: str | None,
    connector: Any,
    operator_fault: str | None,
    registry: SkillRegistry | None,
    acceptance: dict[str, Any] | None = None,
    semantic_config: str | None = None,
    execution_mode: str | None = None,
) -> TaskResult:
    _database, manifest, _policy_payload = load_sealed_workspace(workspace)
    task = _agent_task(task_id, goal, str(manifest["scope_id"]), budget, acceptance)
    session = TaskSession.open(
        workspace,
        task,
        operator_fault=operator_fault,
        run_mode=run_mode,
        model_version=model_version,
        connector=connector,
    )
    session.execution_mode = execution_mode
    if semantic_config:
        from mini_data_agent.semantic_model import SemanticError, bind_workspace_config

        try:
            model, binding, path, digest = bind_workspace_config(
                workspace,
                semantic_config,
                session.scope,
                session.context.snapshot_id,
            )
        except SemanticError as exc:
            return _finish_session(
                session, "needs_verification", [], [], [exc.safe_message], run_mode, [], budget, None
            )
        session.context.semantic_model = model
        session.context.semantic_binding = binding
        session.context.semantic_config_path = path
        session.context.semantic_config_digest = digest
    try:
        skills = registry or SkillRegistry()
    except SkillError as exc:
        return _finish_session(session, "run_error", [], [], [exc.safe_message], run_mode, [], budget, None)
    return _loop(session, skills, adapter, budget, clock, run_mode)


def _loop(
    session: TaskSession,
    skills: SkillRegistry,
    adapter: Any,
    budget: AgentBudget,
    clock: Clock,
    run_mode: str,
) -> TaskResult:
    started = clock.now()
    deadline = started + float(budget.run_deadline_s)
    observations: list[dict[str, Any]] = []
    loaded: list[dict[str, Any]] = []
    rounds: list[dict[str, Any]] = []
    evidence_ids: list[str] = []
    known_calls: set[str] = set()
    truncated_ids: set[str] = set()
    limitations: list[str] = []
    claims: list[Claim] = []
    tool_attempts = 0
    actions = 0
    reported_tokens = 0
    repeat_count = 0
    last_fingerprint: str | None = None
    policy_denial = False
    terminal = "run_error"
    try:
        while True:
            now = clock.now()
            if now >= deadline:
                terminal = "budget_exhausted"
                limitations.append("run deadline exhausted")
                break
            if actions >= budget.max_actions or len(rounds) >= budget.max_rounds:
                terminal = "budget_exhausted"
                limitations.append("action budget exhausted")
                break
            if reported_tokens >= budget.max_reported_tokens:
                terminal = "budget_exhausted"
                limitations.append("reported token budget exhausted")
                break
            published = public_acceptance(session.task.acceptance)
            try:
                request = build_request(
                    goal=session.task.goal,
                    skill_summaries=skills.summaries(),
                    loaded_skills=tuple(loaded),
                    observations=tuple(observations),
                    limits=_limits(budget, tool_attempts),
                    max_bytes=budget.max_context_bytes,
                    acceptance=published,
                    schemas=schemas_for_dispatch(_dispatch_of(adapter), published),
                    transport=_transport_of(adapter, budget),
                )
            except ContextOverflow:
                terminal = "needs_verification"
                limitations.append("context budget exceeded; request a narrower query")
                break
            model_deadline = min(deadline, now + float(budget.model_deadline_s))
            try:
                turn = adapter.next_action(request, model_deadline)
            except ProviderFailure as exc:
                rounds.append(_failure_round(len(rounds) + 1, exc, getattr(adapter, "label", "custom")))
                if exc.code == "model_deadline":
                    terminal = "budget_exhausted"
                    limitations.append("model deadline exhausted")
                else:
                    terminal = "run_error"
                    limitations.append(exc.safe_message)
                break
            if not isinstance(turn, ModelTurn):
                terminal = "run_error"
                limitations.append("malformed_model_turn")
                break
            actions += 1
            reported_tokens += _reported(turn)
            version = bounded_model_version(turn.model_id)
            if version:
                session.context.model_version = version
            if clock.now() >= deadline:
                late_action = _action_label(turn)
                rounds.append(
                    _turn_round(len(rounds) + 1, turn, "run_deadline", late_action[0], late_action[1])
                )
                terminal = "budget_exhausted"
                limitations.append("run deadline exhausted before the action was applied")
                break
            if turn.action is None:
                detail = _field_detail(turn, None)
                protocol_code = turn.error_code or "malformed_action"
                if detail is not None and protocol_code in {"malformed_action", "schema_error"}:
                    protocol_code = detail["code"]
                record = _turn_round(len(rounds) + 1, turn, protocol_code, None, None)
                rounds.append(_attach_field_error(record, detail))
                observations.append(protocol_observation(len(observations), protocol_code, detail))
                continue
            try:
                action = parse_action(turn.action)
            except ActionError as exc:
                detail = _field_detail(turn, exc)
                code = detail["code"] if detail is not None else "malformed_action"
                record = _turn_round(len(rounds) + 1, turn, code, None, None)
                rounds.append(_attach_field_error(record, detail))
                observations.append(protocol_observation(len(observations), code, detail))
                continue
            fingerprint = _fingerprint(action)
            if fingerprint:
                if fingerprint == last_fingerprint:
                    repeat_count += 1
                else:
                    last_fingerprint = fingerprint
                    repeat_count = 1
                if repeat_count > NO_PROGRESS_LIMIT:
                    rounds.append(_turn_round(len(rounds) + 1, turn, "no_progress", _tool_of(action), _skill_of(action)))
                    terminal = "budget_exhausted"
                    limitations.append("no progress")
                    break
            if clock.now() >= deadline:
                rounds.append(_turn_round(len(rounds) + 1, turn, "run_deadline", _tool_of(action), _skill_of(action)))
                terminal = "budget_exhausted"
                limitations.append("run deadline exhausted before the action was applied")
                break
            outcome = _apply_action(
                session,
                skills,
                action,
                turn,
                observations,
                loaded,
                evidence_ids,
                known_calls,
                truncated_ids,
                budget,
                tool_attempts,
                policy_denial,
                clock=clock,
                deadline=deadline,
            )
            tool_attempts = outcome["tool_attempts"]
            policy_denial = outcome["policy_denial"]
            rounds.append(
                _turn_round(
                    len(rounds) + 1,
                    turn,
                    outcome["status"],
                    _tool_of(action),
                    _skill_of(action),
                )
            )
            if outcome["stop"]:
                terminal = outcome["terminal"]
                claims = outcome["claims"]
                limitations.extend(outcome["limitations"])
                break
    except (FixtureError, CanonicalError, OSError) as exc:
        terminal = "run_error"
        limitations.append(getattr(exc, "safe_message", "run_error"))
    if session.context.audit_unavailable:
        terminal = "run_error"
        claims = []
        limitations.append("audit unavailable")
    if not session.snapshot_ok():
        terminal = "run_error"
        claims = []
        limitations.append("snapshot_changed")
    from mini_data_agent.semantic_model import config_digest_ok

    if not config_digest_ok(session.context.semantic_config_path, session.context.semantic_config_digest):
        terminal = "run_error"
        claims = []
        limitations.append("semantic_config_changed")
    if terminal != "completed":
        claims = []
    return _finish_session(
        session,
        terminal,
        claims,
        evidence_ids,
        limitations,
        run_mode,
        rounds,
        budget,
        reported_tokens,
    )


def _apply_action(
    session: TaskSession,
    skills: SkillRegistry,
    action: Any,
    turn: ModelTurn,
    observations: list[dict[str, Any]],
    loaded: list[dict[str, Any]],
    evidence_ids: list[str],
    known_calls: set[str],
    truncated_ids: set[str],
    budget: AgentBudget,
    tool_attempts: int,
    policy_denial: bool,
    clock: Clock,
    deadline: float,
) -> dict[str, Any]:
    del turn
    if isinstance(action, CallTool):
        if clock.now() >= deadline:
            return _stopped(
                "budget_exhausted",
                ["run deadline exhausted before the action was applied"],
                tool_attempts,
                policy_denial,
            )
        if tool_attempts >= budget.max_tool_attempts:
            return _stopped("budget_exhausted", ["tool budget exhausted"], tool_attempts, policy_denial)
        blocked = _clamp_query_timeout(session, budget, clock, deadline, action.name)
        if blocked is not None:
            return _stopped("budget_exhausted", [blocked], tool_attempts, policy_denial)
        tool_attempts += 1
        call_id = f"c-{tool_attempts:04d}"
        result = session.gateway.dispatch(
            session.context,
            {
                "call_id": call_id,
                "task_id": session.task.task_id,
                "tool_name": action.name,
                "arguments": action.arguments,
            },
        )
        if session.context.audit_unavailable:
            return _stopped("run_error", ["audit unavailable"], tool_attempts, policy_denial)
        if result.evidence_id:
            evidence_ids.append(result.evidence_id)
        if result.status == "budget_exhausted":
            return _stopped("budget_exhausted", ["budget_exhausted"], tool_attempts, policy_denial)
        if result.status == "error":
            return _stopped("run_error", [result.error_code or "run_error"], tool_attempts, policy_denial)
        if result.status == "rejected" and result.error_code in _POLICY_DENIALS:
            policy_denial = True
        try:
            observation = build_observation(
                store=session.evidence,
                task_id=session.task.task_id,
                snapshot_id=session.context.snapshot_id,
                call_id=result.call_id,
                tool_name=action.name,
                status=result.status,
                error_code=result.error_code,
                evidence_id=result.evidence_id,
                observation_index=len(observations),
                max_bytes=budget.max_observation_bytes,
            )
        except ObservationOverflow as exc:
            return _stopped("needs_verification", [exc.safe_message], tool_attempts, policy_denial)
        except FixtureError:
            return _stopped("run_error", ["evidence_unreadable"], tool_attempts, policy_denial)
        observations.append(observation)
        if result.status == "ok" and result.evidence_id:
            known_calls.add(result.call_id)
        if observation.get("model_visible_truncated") or observation.get("truncated"):
            if observation.get("evidence_id"):
                truncated_ids.add(observation["evidence_id"])
        return _continued(tool_attempts, policy_denial)
    if isinstance(action, LoadSkill):
        try:
            skill = skills.load(action.skill_id)
        except SkillError:
            observations.append(
                build_observation(
                    store=session.evidence,
                    task_id=session.task.task_id,
                    snapshot_id=session.context.snapshot_id,
                    call_id="",
                    tool_name="load_skill",
                    status="error",
                    error_code="invalid_skill",
                    evidence_id=None,
                    observation_index=len(observations),
                    max_bytes=budget.max_observation_bytes,
                    skill_id=action.skill_id,
                )
            )
            return _continued(tool_attempts, policy_denial)
        loaded.append(skill)
        observations.append(
            build_observation(
                store=session.evidence,
                task_id=session.task.task_id,
                snapshot_id=session.context.snapshot_id,
                call_id="",
                tool_name="load_skill",
                status="ok",
                error_code=None,
                evidence_id=None,
                observation_index=len(observations),
                max_bytes=budget.max_observation_bytes,
                skill_id=skill["id"],
                skill_version=skill["version"],
            )
        )
        return _continued(tool_attempts, policy_denial)
    if isinstance(action, Finish):
        if clock.now() >= deadline:
            return _stopped(
                "budget_exhausted",
                ["run deadline exhausted before the action was applied"],
                tool_attempts,
                policy_denial,
            )
        from mini_data_agent.semantic_model import config_digest_ok

        if not session.snapshot_ok():
            return _stopped("run_error", ["snapshot_changed"], tool_attempts, policy_denial)
        if not config_digest_ok(session.context.semantic_config_path, session.context.semantic_config_digest):
            return _stopped("run_error", ["semantic_config_changed"], tool_attempts, policy_denial)
        verified = verify_finish(
            store=session.evidence,
            task_id=session.task.task_id,
            snapshot_id=session.context.snapshot_id,
            known_call_ids=known_calls,
            acceptance=session.task.acceptance,
            claims=action.claims,
            model_limitations=action.limitations,
            truncated_evidence_ids=truncated_ids,
            policy_denial=policy_denial,
            catalog_evidence_ids=action.catalog_evidence_ids,
            visible_evidence_ids=_visible_evidence_ids(observations),
            profile_evidence_ids=action.profile_evidence_ids,
            proposals=action.proposals,
            metric_evidence_id=action.metric_evidence_id,
            semantic_model=session.context.semantic_model,
            semantic_binding=session.context.semantic_binding,
        )
        return _stopped(verified.status, list(verified.limitations), tool_attempts, policy_denial, list(verified.claims))
    if isinstance(action, Clarify):
        lines = [f"clarification required: {action.question}"]
        lines.extend(f"missing: {item}" for item in action.missing)
        return _stopped("needs_verification", lines, tool_attempts, policy_denial)
    if isinstance(action, Abstain):
        return _stopped("needs_verification", [f"abstained: {action.reason}"], tool_attempts, policy_denial)
    return _stopped("run_error", ["malformed_action"], tool_attempts, policy_denial)


def _continued(tool_attempts: int, policy_denial: bool) -> dict[str, Any]:
    return {
        "stop": False,
        "terminal": "running",
        "claims": [],
        "limitations": [],
        "tool_attempts": tool_attempts,
        "policy_denial": policy_denial,
        "status": "ok",
    }


def _stopped(
    terminal: str,
    limitations: list[str],
    tool_attempts: int,
    policy_denial: bool,
    claims: list[Claim] | None = None,
) -> dict[str, Any]:
    return {
        "stop": True,
        "terminal": terminal,
        "claims": claims or [],
        "limitations": limitations,
        "tool_attempts": tool_attempts,
        "policy_denial": policy_denial,
        "status": terminal,
    }


def _finish_session(
    session: TaskSession,
    terminal: str,
    claims: list[Claim],
    evidence_ids: list[str],
    limitations: list[str],
    run_mode: str,
    rounds: list[dict[str, Any]],
    budget: AgentBudget,
    reported_tokens: int | None,
    extension: dict[str, Any] | None = None,
    execution: dict[str, Any] | None = None,
) -> TaskResult:
    """Write the trace and build the result.

    extension and execution are the additive P3-H fields (ADR-0008). Both are
    None on the legacy path, so the legacy trace and result are unchanged.
    """

    if extension is None and getattr(session, "execution_mode", None) == "autonomous":
        from mini_data_agent.orchestrator import autonomous_extension

        extension, execution = autonomous_extension(session, rounds, run_mode)
    safe_limits = []
    for item in limitations:
        text = redact_text(str(item)).strip()
        if text and text not in safe_limits:
            safe_limits.append(text[:500])
    reported_rounds = [item for item in rounds if item.get("usage", {}).get("status") == "reported"]
    if rounds and len(reported_rounds) == len(rounds):
        usage = {"status": "reported", "reported_tokens": reported_tokens or 0}
    else:
        usage = {"status": "unknown"}
    trace_payload = {
        "trace_id": f"trace-{session.task.task_id}",
        "captured_at": utc_now(),
        "task_id": session.task.task_id,
        "goal_sha256": hashlib.sha256(session.task.goal.encode("utf-8")).hexdigest(),
        "policy_version": session.policy.policy_version,
        "snapshot_id": session.context.snapshot_id,
        "preflight": {
            "duckdb_version": session.context.preflight.duckdb_version,
            "sqlglot_version": session.context.preflight.sqlglot_version,
            "platform": session.context.preflight.platform,
        },
        "calls": session.context.call_log,
        "rounds": rounds,
        "terminal_status": terminal,
        "run_mode": run_mode,
        "model_id": session.context.model_version,
        "model_version": session.context.model_version,
        "adapter_label": rounds[-1].get("adapter_label") if rounds else None,
        "usage": usage,
        "audit_unavailable": session.context.audit_unavailable,
        "schema_version": SCHEMA_VERSION,
        "max_rounds": budget.max_rounds,
    }
    if extension:
        trace_payload.update(extension)
    trace_ref = None
    try:
        trace_ref = session.write_trace(session.task.task_id, trace_payload)
    except (FixtureError, CanonicalError, OSError):
        safe_limits.append("trace unavailable")
        if terminal == "completed":
            terminal = "run_error"
            claims = []
    if terminal != "completed":
        claims = []
    result = _task_result(session.task.task_id, terminal, claims, evidence_ids, safe_limits, trace_ref, run_mode)
    if execution is not None:
        from dataclasses import replace

        result = replace(result, execution=dict(execution, terminal_status=terminal))
    return result


def _agent_task(
    task_id: str,
    goal: str,
    scope_id: str,
    budget: AgentBudget,
    acceptance: dict[str, Any] | None = None,
) -> Task:
    return Task.from_dict(
        {
            "task_id": task_id,
            "goal": goal,
            "scope_id": scope_id,
            "budget": {
                "max_calls": budget.max_tool_attempts,
                "max_rows": budget.max_rows,
                "max_output_bytes": budget.max_output_bytes,
                "query_timeout_ms": budget.query_timeout_ms,
                "max_steps": budget.max_tool_attempts,
            },
            "acceptance": acceptance if acceptance is not None else acceptance_from_goal(goal),
            "constraints": {},
            "schema_version": SCHEMA_VERSION,
        }
    )


def _clamp_query_timeout(
    session: TaskSession,
    budget: AgentBudget,
    clock: Clock,
    deadline: float,
    tool_name: str,
) -> str | None:
    """Refuse or shorten a SQL call so it cannot outlive the run deadline.

    The query parent waits query_timeout_ms plus QUERY_TRANSPORT_GRACE_S, then
    spends up to QUERY_CLEANUP_GRACE_S killing the worker. Both allowances are
    setup and cleanup, not extra result time.
    """

    session.context.query_timeout_ms_override = None
    if tool_name not in {"execute_query", "profile_asset", "inspect_relationship", "compute_metric", "plan_query"}:
        return None
    remaining = deadline - clock.now()
    grace = QUERY_TRANSPORT_GRACE_S + QUERY_CLEANUP_GRACE_S
    if remaining <= grace:
        return "run deadline exhausted before the query"
    allowed_ms = int((remaining - grace) * 1000)
    if allowed_ms < 1:
        return "run deadline exhausted before the query"
    session.context.query_timeout_ms_override = min(budget.query_timeout_ms, allowed_ms)
    return None


def _action_label(turn: ModelTurn) -> tuple[str | None, str | None]:
    if not isinstance(turn.action, dict):
        return None, None
    try:
        action = parse_action(turn.action)
    except ActionError:
        return None, None
    return _tool_of(action), _skill_of(action)


def _limits(budget: AgentBudget, tool_attempts: int) -> dict[str, Any]:
    return {
        "max_rounds": budget.max_rounds,
        "max_actions": budget.max_actions,
        "max_tool_attempts": budget.max_tool_attempts,
        "remaining_tool_attempts": max(0, budget.max_tool_attempts - tool_attempts),
        "max_observation_bytes": budget.max_observation_bytes,
        "max_context_bytes": budget.max_context_bytes,
        "query_timeout_ms": budget.query_timeout_ms,
        "model_deadline_s": budget.model_deadline_s,
    }


def _reported(turn: ModelTurn) -> int:
    if turn.usage.get("status") == "reported" and type(turn.usage.get("total_tokens")) is int:
        return int(turn.usage["total_tokens"])
    return 0


def _fingerprint(action: Any) -> str:
    from mini_data_agent.contracts import canonical_hash

    if isinstance(action, CallTool):
        try:
            return canonical_hash({"name": action.name, "arguments": action.arguments})
        except CanonicalError:
            return "call"
    if isinstance(action, LoadSkill):
        return canonical_hash({"skill_id": action.skill_id})
    return ""


def _tool_of(action: Any) -> str | None:
    if isinstance(action, CallTool):
        return action.name
    return None


def _skill_of(action: Any) -> str | None:
    if isinstance(action, LoadSkill):
        return action.skill_id
    return None


def _dispatch_of(adapter: Any) -> str | None:
    config = getattr(adapter, "config", None)
    dispatch = getattr(config, "dispatch", None)
    return dispatch if dispatch == "submit_action" else None


def _transport_of(adapter: Any, budget: AgentBudget) -> dict[str, Any] | None:
    config = getattr(adapter, "config", None)
    if config is None or not getattr(config, "model_id", None):
        return None
    return transport_envelope(
        model_id=config.model_id,
        max_output_tokens=budget.max_output_tokens,
        thinking=getattr(config, "thinking", None),
        dispatch=_dispatch_of(adapter),
    )


def _visible_evidence_ids(observations: list[dict[str, Any]]) -> set[str]:
    found: set[str] = set()
    for item in observations:
        if item.get("status") != "ok":
            continue
        if item.get("truncated") is True or item.get("model_visible_truncated") is True:
            continue
        evidence_id = item.get("evidence_id")
        if isinstance(evidence_id, str):
            found.add(evidence_id)
    return found


def _field_detail(turn: ModelTurn, exc: ActionError | None) -> dict[str, str] | None:
    if exc is not None:
        detail = field_error(exc)
        if detail is not None:
            return detail
    if isinstance(turn.diagnostics, dict):
        return sanitize_field_error(turn.diagnostics.get("field_error"))
    return None


def _attach_field_error(record: dict[str, Any], detail: dict[str, str] | None) -> dict[str, Any]:
    if detail is None:
        return record
    diagnostics = dict(record.get("diagnostics") or {})
    diagnostics["field_error"] = sanitize_field_error(detail)
    record["diagnostics"] = diagnostics
    return record


def _turn_round(
    number: int, turn: ModelTurn, status: str, tool_name: str | None, skill_id: str | None
) -> dict[str, Any]:
    record = {
        "round": number,
        "action": "malformed_action" if turn.action is None and status == "malformed_action" else _safe_action(turn, status),
        "tool_name": tool_name,
        "skill_id": skill_id,
        "request_sha256": turn.request_sha256,
        "response_sha256": turn.response_sha256,
        "usage": turn.usage,
        "latency_ms": turn.latency_ms,
        "status": status,
        "model_version": bounded_model_version(turn.model_id),
        "adapter_label": turn.adapter_label,
    }
    if turn.diagnostics:
        record["diagnostics"] = turn.diagnostics
    return record


_KNOWN_ACTIONS = frozenset({"call_tool", "load_skill", "finish", "clarify", "abstain"})


def _safe_action(turn: ModelTurn, status: str) -> str:
    if turn.action is None:
        return status
    if isinstance(turn.action, dict) and turn.action.get("action") in _KNOWN_ACTIONS:
        try:
            return action_name(parse_action(turn.action))
        except ActionError:
            return str(turn.action.get("action"))
    try:
        return action_name(parse_action(turn.action))
    except ActionError:
        return "malformed_action"


def _failure_round(number: int, exc: ProviderFailure, label: str) -> dict[str, Any]:
    return {
        "round": number,
        "action": None,
        "tool_name": None,
        "skill_id": None,
        "request_sha256": exc.request_sha256,
        "response_sha256": exc.response_sha256,
        "usage": {"status": "unknown"},
        "latency_ms": exc.latency_ms,
        "status": exc.code,
        "model_version": bounded_model_version(exc.model_id),
        "adapter_label": label,
    }


def _task_result(
    task_id: str,
    status: str,
    claims: list[Claim],
    evidence_ids: list[str],
    limitations: list[str],
    trace_ref: str | None,
    run_mode: str,
) -> TaskResult:
    return TaskResult(
        task_id=task_id,
        status=status,
        claims=tuple(claims),
        evidence_ids=tuple(dict.fromkeys(evidence_ids)),
        limitations=tuple(limitations),
        trace_ref=trace_ref,
        run_mode=run_mode,
    )
