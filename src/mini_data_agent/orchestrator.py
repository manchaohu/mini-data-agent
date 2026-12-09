"""Task-bound orchestration shared by the P3-H workflow and hybrid modes.

The orchestrator runs a finite plan that comes from the trusted task contract
and the observed registry. It never opens the database itself: every data
operation is one metered ``Gateway.dispatch`` on the same ``TaskSession`` the
autonomous loop uses. It holds the workspace lock, re-checks the snapshot and
semantic config before publication, and lets only the shared verifiers in
``semantic_verify`` decide completion.

Every step is recorded with ``source`` (``orchestrator`` or ``model``), a step
id, outcome, call/evidence ids, budget, and timing. Model ``rounds`` are only
written for real adapter calls; no round is forged for a deterministic step.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable

from mini_data_agent.acceptance import acceptance_for_task_kind
from mini_data_agent.agent_loop import (
    _POLICY_DENIALS,
    Clock,
    MonotonicClock,
    _agent_task,
    _clamp_query_timeout,
    _failure_round,
    _finish_session,
    _task_result,
)
from mini_data_agent.budgets import AgentBudget, checked_budget
from mini_data_agent.contracts import (
    RUN_MODE_NONE,
    CanonicalError,
    Claim,
    ContractError,
    TaskResult,
)
from mini_data_agent.fixtures import FixtureError, load_sealed_workspace, workspace_lock
from mini_data_agent.model_protocol import ModelRequest, ModelTurn, ProviderFailure, request_context_bytes
from mini_data_agent.observation import ObservationOverflow, build_observation
from mini_data_agent.preflight import PreflightError
from mini_data_agent.session import TaskSession, bounded_model_version

TRACE_EXTENSION = "p3h.1"

# Fixed, runtime-generated limitation codes. Messages never contain model
# text, raw data values, or provider replies.
LIMITATIONS = {
    "workflow_evidence": (
        "evidence_exposure: workflow evidence was collected by the orchestrator and was not shown to a model"
    ),
    "workflow_no_model": "execution: deterministic workflow; no model was initialized or called",
    "hybrid_no_approval": (
        "hybrid_candidate: model judgments are unverified hypotheses; nothing was approved or written to the semantic config"
    ),
    "hybrid_profile_review": (
        "model_review: the model acknowledged the profile; its interpretation is non-authoritative and is not part of the deliverable"
    ),
    "run_deadline": "budget: run deadline exhausted before the step",
    "tool_budget": "budget: tool attempt budget exhausted before the step",
    "round_budget": "budget: model round budget exhausted before the step",
    "token_budget": "budget: reported token threshold reached before the step",
    "coverage_budget": "budget: required coverage does not fit in the remaining tool attempts; no partial result",
    "model_deadline": "budget: model deadline exhausted",
    "context_limit": "context: the required observations do not fit in the context budget; no partial result",
    "audit_unavailable": "audit unavailable",
    "snapshot_changed": "snapshot_changed",
    "semantic_config_changed": "semantic_config_changed",
    "evidence_unreadable": "evidence_unreadable",
    "coverage_truncated": "coverage: required evidence was truncated; no partial result",
    "malformed_turn": "model_response: the adapter returned no usable turn",
}


class StepStop(Exception):
    """Stop the plan with a terminal status and fixed limitation lines."""

    def __init__(self, terminal: str, *limitations: str) -> None:
        super().__init__(terminal)
        self.terminal = terminal
        self.limitations = list(limitations)


@dataclass
class RunState:
    session: TaskSession
    budget: AgentBudget
    clock: Clock
    started: float
    deadline: float
    execution_mode: str
    run_mode: str
    steps: list[dict[str, Any]] = field(default_factory=list)
    rounds: list[dict[str, Any]] = field(default_factory=list)
    evidence_ids: list[str] = field(default_factory=list)
    known_calls: set[str] = field(default_factory=set)
    truncated_ids: set[str] = field(default_factory=set)
    collected: dict[str, dict[str, Any]] = field(default_factory=dict)
    model_visible: set[str] = field(default_factory=set)
    tool_attempts: int = 0
    reported_tokens: int = 0
    policy_denial: bool = False
    adapter_label: str | None = None
    sent_without_reply: set[str] = field(default_factory=set)

    def elapsed_ms(self) -> int:
        return max(0, int(round((self.clock.now() - self.started) * 1000)))

    def remaining_tools(self) -> int:
        return max(0, self.budget.max_tool_attempts - self.tool_attempts)


def open_state(
    session: TaskSession,
    budget: AgentBudget,
    clock: Clock,
    execution_mode: str,
    run_mode: str,
) -> RunState:
    started = clock.now()
    session.execution_mode = execution_mode
    return RunState(
        session=session,
        budget=budget,
        clock=clock,
        started=started,
        deadline=started + float(budget.run_deadline_s),
        execution_mode=execution_mode,
        run_mode=run_mode,
    )


def record_step(state: RunState, step_id: str, kind: str, outcome: str, **fields: Any) -> dict[str, Any]:
    record: dict[str, Any] = {
        "step_id": step_id,
        "source": fields.pop("source", "orchestrator"),
        "execution_mode": state.execution_mode,
        "kind": kind,
        "outcome": outcome,
        "tool_attempts_used": state.tool_attempts,
        "remaining_tool_attempts": state.remaining_tools(),
        "model_rounds_used": len(state.rounds),
        "elapsed_ms": state.elapsed_ms(),
    }
    record.update({key: value for key, value in fields.items() if value is not None})
    state.steps.append(record)
    return record


def require_time(state: RunState) -> None:
    if state.clock.now() >= state.deadline:
        raise StepStop("budget_exhausted", LIMITATIONS["run_deadline"])


def require_tools(state: RunState, needed: int) -> None:
    if needed > state.remaining_tools():
        raise StepStop("budget_exhausted", LIMITATIONS["coverage_budget"])


def require_rounds(state: RunState, needed: int) -> None:
    """Refuse before data work when the model phases cannot all run."""

    ceiling = min(state.budget.max_rounds, state.budget.max_actions)
    if needed > ceiling - len(state.rounds):
        raise StepStop("budget_exhausted", LIMITATIONS["round_budget"])


def dispatch_tool(
    state: RunState,
    step_id: str,
    tool_name: str,
    arguments: dict[str, Any],
    *,
    selected_by: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """One metered gateway call. Returns (evidence_id, stored payload) or stops."""

    session = state.session
    require_time(state)
    if state.tool_attempts >= state.budget.max_tool_attempts:
        record_step(state, step_id, "tool", "budget_exhausted", tool_name=tool_name)
        raise StepStop("budget_exhausted", LIMITATIONS["tool_budget"])
    blocked = _clamp_query_timeout(session, state.budget, state.clock, state.deadline, tool_name)
    if blocked is not None:
        record_step(state, step_id, "tool", "budget_exhausted", tool_name=tool_name)
        raise StepStop("budget_exhausted", LIMITATIONS["run_deadline"])
    state.tool_attempts += 1
    call_id = f"c-{state.tool_attempts:04d}"
    before = state.clock.now()
    result = session.gateway.dispatch(
        session.context,
        {
            "call_id": call_id,
            "task_id": session.task.task_id,
            "tool_name": tool_name,
            "arguments": arguments,
        },
    )
    latency_ms = max(0, int(round((state.clock.now() - before) * 1000)))
    if result.evidence_id:
        state.evidence_ids.append(result.evidence_id)
    base = {
        "tool_name": tool_name,
        "call_id": result.call_id,
        "evidence_id": result.evidence_id,
        "error_code": result.error_code,
        "latency_ms": latency_ms,
        "selected_by": selected_by,
    }
    if session.context.audit_unavailable:
        record_step(state, step_id, "tool", "run_error", **base)
        raise StepStop("run_error", LIMITATIONS["audit_unavailable"])
    if result.status == "budget_exhausted":
        record_step(state, step_id, "tool", "budget_exhausted", **base)
        raise StepStop("budget_exhausted", LIMITATIONS["tool_budget"])
    if result.status == "error":
        record_step(state, step_id, "tool", "error", **base)
        code = result.error_code or "run_error"
        raise StepStop("run_error", LIMITATIONS.get(code, f"tool_error: {code}"))
    if result.status == "rejected":
        record_step(state, step_id, "tool", "rejected", **base)
        if result.error_code in _POLICY_DENIALS:
            state.policy_denial = True
            raise StepStop("rejected", f"policy_denied: {result.error_code}")
        raise StepStop("needs_verification", f"tool_rejected: {result.error_code or 'rejected'}")
    if result.status != "ok" or not result.evidence_id:
        record_step(state, step_id, "tool", "run_error", **base)
        raise StepStop("run_error", "tool_error: no evidence")
    try:
        evidence, payload = session.evidence.read(result.evidence_id)
    except FixtureError:
        record_step(state, step_id, "tool", "run_error", **base)
        raise StepStop("run_error", LIMITATIONS["evidence_unreadable"]) from None
    if evidence.task_id != session.task.task_id or evidence.call_id != result.call_id:
        record_step(state, step_id, "tool", "run_error", **base)
        raise StepStop("run_error", LIMITATIONS["evidence_unreadable"])
    state.known_calls.add(result.call_id)
    truncated = bool(evidence.truncated or payload.get("truncated") is True)
    if truncated:
        state.truncated_ids.add(result.evidence_id)
    state.collected[result.evidence_id] = {
        "step_id": step_id,
        "call_id": result.call_id,
        "tool_name": tool_name,
        "truncated": truncated,
    }
    record_step(state, step_id, "tool", "ok", truncated=truncated, model_visible=False, **base)
    return result.evidence_id, payload


def observation_for(state: RunState, evidence_id: str, index: int) -> dict[str, Any]:
    """The bounded untrusted projection the autonomous loop would show."""

    meta = state.collected[evidence_id]
    try:
        return build_observation(
            store=state.session.evidence,
            task_id=state.session.task.task_id,
            snapshot_id=state.session.context.snapshot_id,
            call_id=meta["call_id"],
            tool_name=meta["tool_name"],
            status="ok",
            error_code=None,
            evidence_id=evidence_id,
            observation_index=index,
            max_bytes=state.budget.max_observation_bytes,
        )
    except ObservationOverflow as exc:
        raise StepStop("needs_verification", "observation: " + exc.safe_message) from None
    except FixtureError:
        raise StepStop("run_error", LIMITATIONS["evidence_unreadable"]) from None


def call_model(
    state: RunState,
    adapter: Any,
    request: ModelRequest,
    *,
    step_id: str,
    phase: str,
    envelope_check: Callable[[Any], Any],
    transport: dict[str, Any] | None,
    action_label: Callable[[ModelTurn], str],
) -> ModelTurn:
    """One real adapter call for one hybrid state. No retry, no fallback."""

    require_time(state)
    if len(state.rounds) >= state.budget.max_rounds or len(state.rounds) >= state.budget.max_actions:
        record_step(state, step_id, "model", "budget_exhausted", source="model", phase=phase)
        raise StepStop("budget_exhausted", LIMITATIONS["round_budget"])
    if state.reported_tokens >= state.budget.max_reported_tokens:
        record_step(state, step_id, "model", "budget_exhausted", source="model", phase=phase)
        raise StepStop("budget_exhausted", LIMITATIONS["token_budget"])
    if request_context_bytes(request, transport) > state.budget.max_context_bytes:
        record_step(state, step_id, "model", "context_limit", source="model", phase=phase)
        raise StepStop("needs_verification", LIMITATIONS["context_limit"])
    now = state.clock.now()
    model_deadline = min(state.deadline, now + float(state.budget.model_deadline_s))
    label = getattr(adapter, "label", "custom")
    delivered = _delivered_ids(request)
    try:
        turn = adapter.next_action(request, model_deadline, envelope_check=envelope_check)
    except ProviderFailure as exc:
        failure = _failure_round(len(state.rounds) + 1, exc, label)
        failure.update({"source": "model", "phase": phase, "step_id": step_id, "execution_mode": state.execution_mode})
        state.rounds.append(failure)
        if exc.request_sha256 and exc.code not in _PRE_SEND_FAILURES:
            # The body left the process, but no usable reply came back. This
            # is recorded as exposure without a reply. It is not counted as
            # model-visible evidence for verification.
            state.sent_without_reply.update(delivered)
        record_step(state, step_id, "model", exc.code, source="model", phase=phase)
        if exc.code == "model_deadline":
            raise StepStop("budget_exhausted", LIMITATIONS["model_deadline"]) from None
        raise StepStop("run_error", f"provider_failure: {exc.code}") from None
    if not _well_formed(turn):
        record_step(state, step_id, "model", "malformed_turn", source="model", phase=phase)
        raise StepStop("run_error", LIMITATIONS["malformed_turn"])
    if turn.action is not None:
        try:
            envelope_check(turn.action)
        except Exception:
            turn = replace(turn, action=None, error_code="schema_error")
    state.adapter_label = turn.adapter_label
    if turn.usage.get("status") == "reported" and type(turn.usage.get("total_tokens")) is int:
        state.reported_tokens += int(turn.usage["total_tokens"])
    version = bounded_model_version(turn.model_id)
    if version:
        state.session.context.model_version = version
    state.model_visible.update(delivered)
    for step in state.steps:
        if step.get("evidence_id") in delivered:
            step["model_visible"] = True
    status = "ok" if turn.action is not None else (turn.error_code or "malformed_action")
    record = {
        "round": len(state.rounds) + 1,
        "action": action_label(turn),
        "tool_name": None,
        "skill_id": None,
        "request_sha256": turn.request_sha256,
        "response_sha256": turn.response_sha256,
        "usage": turn.usage,
        "latency_ms": turn.latency_ms,
        "status": status,
        "model_version": bounded_model_version(turn.model_id),
        "adapter_label": turn.adapter_label,
        "source": "model",
        "phase": phase,
        "step_id": step_id,
        "execution_mode": state.execution_mode,
        "observation_count": len(request.observations),
    }
    if turn.diagnostics:
        record["diagnostics"] = turn.diagnostics
    state.rounds.append(record)
    if state.clock.now() >= state.deadline:
        record_step(state, step_id, "model", "run_deadline", source="model", phase=phase)
        raise StepStop("budget_exhausted", "budget: run deadline exhausted before the reply was applied")
    return turn


_PRE_SEND_FAILURES = frozenset({"missing_credentials", "malformed_request"})


def _well_formed(turn: Any) -> bool:
    """Type gate for any adapter, so a custom adapter cannot crash the plan."""

    if not isinstance(turn, ModelTurn):
        return False
    if turn.action is not None and not isinstance(turn.action, dict):
        return False
    if not isinstance(turn.usage, dict):
        return False
    if turn.error_code is not None and not isinstance(turn.error_code, str):
        return False
    if turn.diagnostics is not None and not isinstance(turn.diagnostics, dict):
        return False
    for name in ("model_id", "request_sha256", "response_sha256", "adapter_label"):
        if not isinstance(getattr(turn, name), str):
            return False
    return type(turn.latency_ms) is int


def _delivered_ids(request: ModelRequest) -> set[str]:
    found: set[str] = set()
    for item in request.observations:
        if item.get("status") != "ok":
            continue
        if item.get("truncated") is True or item.get("model_visible_truncated") is True:
            continue
        evidence_id = item.get("evidence_id")
        if isinstance(evidence_id, str):
            found.add(evidence_id)
    return found


def finalize(
    state: RunState,
    terminal: str,
    claims: list[Claim],
    limitations: list[str],
    *,
    model_id: str | None,
) -> TaskResult:
    """Shared publication check, trace, and result."""

    session = state.session
    from mini_data_agent.semantic_model import config_digest_ok

    if session.context.audit_unavailable:
        terminal, claims = "run_error", []
        limitations.append(LIMITATIONS["audit_unavailable"])
    if not session.snapshot_ok():
        terminal, claims = "run_error", []
        limitations.append(LIMITATIONS["snapshot_changed"])
    if not config_digest_ok(session.context.semantic_config_path, session.context.semantic_config_digest):
        terminal, claims = "run_error", []
        limitations.append(LIMITATIONS["semantic_config_changed"])
    if terminal != "completed":
        claims = []
    record_step(state, "final", "publish", terminal)
    usage = token_usage(state.rounds, state.execution_mode)
    model_calls = len(state.rounds)
    # Every gateway attempt in these modes is issued by the orchestrator,
    # including the relationship call whose endpoints the model selected.
    orchestrator_attempts = state.tool_attempts
    collected_only = sorted(set(state.collected) - state.model_visible)
    exposure = {
        "model_visible": sorted(state.model_visible),
        "sent_without_reply": sorted(state.sent_without_reply - state.model_visible),
        "collected_only": sorted(set(collected_only) - state.sent_without_reply),
    }
    # The legacy trace "usage" field keeps its P2 meaning. token_usage is the
    # P3-H per-field total (zero by design for workflow).
    extension = {
        "trace_extension": TRACE_EXTENSION,
        "execution_mode": state.execution_mode,
        "steps": state.steps,
        "model_calls": model_calls,
        "token_usage": usage,
        "tool_attempts": {"orchestrator": orchestrator_attempts, "model": 0},
        "evidence_exposure": exposure,
        "adapter_label": state.adapter_label,
    }
    if state.execution_mode == "workflow":
        extension["model_id"] = None
        extension["model_version"] = None
    execution = {
        "execution_mode": state.execution_mode,
        "model_calls": model_calls,
        "token_usage": usage,
        "model_id": model_id if model_calls else None,
        "tool_attempts": {"orchestrator": orchestrator_attempts, "model": 0},
        "adapter_label": state.adapter_label,
        "trace_extension": TRACE_EXTENSION,
    }
    return _finish_session(
        session,
        terminal,
        claims,
        state.evidence_ids,
        limitations,
        state.run_mode,
        state.rounds,
        state.budget,
        state.reported_tokens,
        extension=extension,
        execution=execution,
    )


def token_usage(rounds: list[dict[str, Any]], execution_mode: str) -> dict[str, Any]:
    if not rounds:
        if execution_mode == "workflow":
            return {"status": "none", "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        return {"status": "unknown"}
    totals = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    for item in rounds:
        usage = item.get("usage") or {}
        if usage.get("status") != "reported":
            return {"status": "unknown"}
        for key in totals:
            value = usage.get(key)
            if type(value) is not int:
                if key == "total_tokens":
                    return {"status": "unknown"}
                continue
            totals[key] += value
    return {"status": "reported", **totals}


def autonomous_extension(
    session: TaskSession, rounds: list[dict[str, Any]], run_mode: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Additive labels for an explicitly selected autonomous run."""

    usage = token_usage(rounds, "autonomous") if run_mode != "stub" else {"status": "unknown"}
    model_tools = sum(1 for item in session.context.call_log if item.get("call_id"))
    extension = {
        "trace_extension": TRACE_EXTENSION,
        "execution_mode": "autonomous",
        "model_calls": len(rounds),
        "tool_attempts": {"orchestrator": 0, "model": model_tools},
    }
    execution = {
        "execution_mode": "autonomous",
        "model_calls": len(rounds),
        "token_usage": usage,
        "model_id": session.context.model_version,
        "tool_attempts": {"orchestrator": 0, "model": model_tools},
        "trace_extension": TRACE_EXTENSION,
    }
    return extension, execution


def bind_semantic(state: RunState, workspace: Path, semantic_config: str | None) -> None:
    """Bind the operator config through the same function the agent loop uses."""

    if not semantic_config:
        record_step(state, "bind", "bind", "no_config")
        return
    from mini_data_agent.semantic_model import SemanticError, bind_workspace_config

    session = state.session
    try:
        model, binding, path, digest = bind_workspace_config(
            workspace, semantic_config, session.scope, session.context.snapshot_id
        )
    except SemanticError as exc:
        record_step(state, "bind", "bind", "invalid", error_code=exc.code)
        raise StepStop("needs_verification", f"semantic_config_invalid: {exc.code}") from None
    session.context.semantic_model = model
    session.context.semantic_binding = binding
    session.context.semantic_config_path = path
    session.context.semantic_config_digest = digest
    record_step(state, "bind", "bind", "bound", config_hash=binding.config_hash)


def run_bound(
    workspace: Path,
    *,
    goal: str,
    acceptance: dict[str, Any],
    execution_mode: str,
    run_mode: str,
    task_id: str | None,
    budget: AgentBudget | None,
    clock: Clock | None,
    connector: Any,
    operator_fault: str | None,
    model_version: str | None,
    plan: Callable[[RunState, Path], tuple[str, list[Claim], list[str], str | None]],
) -> TaskResult:
    """Lock, open the shared session, run the plan, and publish once."""

    chosen_budget = budget or checked_budget()
    chosen_id = task_id or f"task-{uuid.uuid4().hex[:12]}"
    chosen_clock = clock or MonotonicClock()
    try:
        with workspace_lock(workspace):
            _database, manifest, _policy = load_sealed_workspace(workspace)
            task = _agent_task(chosen_id, goal, str(manifest["scope_id"]), chosen_budget, acceptance)
            session = TaskSession.open(
                workspace,
                task,
                operator_fault=operator_fault,
                run_mode=run_mode,
                model_version=model_version,
                connector=connector,
            )
            state = open_state(session, chosen_budget, chosen_clock, execution_mode, run_mode)
            model_id: str | None = None
            try:
                if not session.snapshot_ok():
                    raise StepStop("run_error", LIMITATIONS["snapshot_changed"])
                terminal, claims, limitations, model_id = plan(state, workspace)
            except StepStop as stop:
                terminal, claims, limitations = stop.terminal, [], list(stop.limitations)
                model_id = session.context.model_version if state.rounds else None
            except (FixtureError, CanonicalError, OSError) as exc:
                terminal, claims = "run_error", []
                limitations = [str(getattr(exc, "safe_message", "run_error"))]
            except Exception:
                # Unexpected defect: fail closed, but still write the trace
                # for the calls that already ran.
                terminal, claims, limitations = "run_error", [], ["run_error: unexpected orchestration failure"]
            return finalize(state, terminal, claims, limitations, model_id=model_id)
    except (FixtureError, PreflightError, CanonicalError, ContractError, OSError) as exc:
        message = getattr(exc, "safe_message", "run_error")
        result = _task_result(chosen_id, "run_error", [], [], [str(message)], None, run_mode)
        from dataclasses import replace

        return replace(
            result,
            execution={
                "execution_mode": execution_mode,
                "model_calls": 0,
                "token_usage": token_usage([], execution_mode),
                "model_id": None,
                "tool_attempts": {"orchestrator": 0, "model": 0},
                "trace_extension": TRACE_EXTENSION,
                "terminal_status": "run_error",
            },
        )


# ---------------------------------------------------------------- workflow


def run_workflow(
    workspace: Path,
    *,
    goal: str,
    metric_id: str,
    metric_version: str,
    semantic_config: str | None = None,
    task_id: str | None = None,
    budget: AgentBudget | None = None,
    clock: Clock | None = None,
    connector: Any = None,
    operator_fault: str | None = None,
) -> TaskResult:
    """Named-metric workflow. No adapter, credential, or provider is touched."""

    acceptance = acceptance_for_task_kind("metric", metric_id=metric_id, metric_version=metric_version)
    from mini_data_agent.contracts import _require_id

    _require_id(metric_id, "metric_id")
    _require_id(metric_version, "metric_version")

    def plan(state: RunState, root: Path) -> tuple[str, list[Claim], list[str], str | None]:
        return _metric_plan(state, root, metric_id, metric_version, semantic_config)

    return run_bound(
        workspace,
        goal=goal,
        acceptance=acceptance,
        execution_mode="workflow",
        run_mode=RUN_MODE_NONE,
        task_id=task_id,
        budget=budget,
        clock=clock,
        connector=connector,
        operator_fault=operator_fault,
        model_version=None,
        plan=plan,
    )


def _metric_plan(
    state: RunState,
    workspace: Path,
    metric_id: str,
    version: str,
    semantic_config: str | None,
) -> tuple[str, list[Claim], list[str], str | None]:
    fixed = [LIMITATIONS["workflow_no_model"], LIMITATIONS["workflow_evidence"]]
    try:
        bind_semantic(state, workspace, semantic_config)
    except StepStop as stop:
        stop.limitations.extend(fixed)
        raise
    require_tools(state, 2)
    try:
        dispatch_tool(state, "W1.get_semantics", "get_semantics", {"metric_id": metric_id})
        metric_ev, payload = dispatch_tool(
            state, "W2.compute_metric", "compute_metric", {"metric_id": metric_id, "version": version}
        )
    except StepStop as stop:
        stop.limitations.extend(fixed)
        raise
    terminal, claims, limitations = assemble_metric(state, metric_ev, payload, metric_id, version)
    record_step(state, "W3.assemble", "assemble", terminal, evidence_id=metric_ev)
    return terminal, claims, limitations + fixed, None


def assemble_metric(
    state: RunState,
    metric_evidence_id: str,
    payload: dict[str, Any],
    metric_id: str,
    version: str,
) -> tuple[str, list[Claim], list[str]]:
    """Deterministic result assembly through the shared metric verifier."""

    from mini_data_agent.semantic_verify import verify_metric_finish

    if metric_evidence_id not in state.collected:
        return "needs_verification", [], ["metric_reference_rejected: evidence was not collected by this task"]
    if not isinstance(payload, dict) or payload.get("kind") != "metric_result":
        return "needs_verification", [], ["metric_reference_rejected: evidence is not a metric result"]
    if payload.get("metric_id") != metric_id or payload.get("version") != version:
        return "needs_verification", [], ["metric_reference_rejected: evidence does not match the bound metric"]
    status = payload.get("status")
    if payload.get("certified") is not True:
        if status in {"unavailable", "stale_version"}:
            return (
                "needs_verification",
                [],
                [
                    f"metric_unavailable: no confirmed definition is bound for {metric_id} version {version}; "
                    f"compute_metric stored status {status}; no certified value"
                ],
            )
        failed = sorted(
            str(item.get("rule_id"))
            for item in payload.get("rule_verdicts") or []
            if isinstance(item, dict) and item.get("status") not in {"pass", None} and isinstance(item.get("rule_id"), str)
        )
        if failed:
            return (
                "needs_verification",
                [],
                [
                    "metric_rule_failed: mandatory rule did not pass: "
                    + ", ".join(failed)
                    + "; the result is not certified and no value is published"
                ],
            )
        return "needs_verification", [], ["metric_not_certified: the stored metric result is not certified"]
    session = state.session
    terminal, claims, limitations = verify_metric_finish(
        store=session.evidence,
        task_id=session.task.task_id,
        snapshot_id=session.context.snapshot_id,
        known_call_ids=state.known_calls,
        acceptance=session.task.acceptance,
        claims=(),
        model_limitations=(),
        truncated_evidence_ids=state.truncated_ids,
        policy_denial=state.policy_denial,
        metric_evidence_id=metric_evidence_id,
        proposals=(),
        profile_evidence_ids=(),
        catalog_evidence_ids=(),
        visible_evidence_ids=set(state.collected),
        semantic_model=session.context.semantic_model,
        semantic_binding=session.context.semantic_binding,
    )
    return terminal, list(claims), list(limitations)
