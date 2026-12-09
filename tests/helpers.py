"""Shared builders for kernel tests."""

from __future__ import annotations

from pathlib import Path

from mini_data_agent.connector import SubprocessConnector
from mini_data_agent.contracts import Budget, BudgetMeter, Task
from mini_data_agent.evidence import AuditLog, EvidenceStore
from mini_data_agent.fixtures import SCOPE_ID, create_fixture, load_sealed_workspace
from mini_data_agent.gateway import Gateway, TaskContext
from mini_data_agent.policy import load_policy
from mini_data_agent.preflight import PreflightReport, run_preflight

_PREFLIGHT: PreflightReport | None = None


def preflight() -> PreflightReport:
    global _PREFLIGHT
    if _PREFLIGHT is None:
        _PREFLIGHT = run_preflight()
    return _PREFLIGHT


def sealed_workspace(tmp_path: Path) -> tuple[Path, dict]:
    workspace = tmp_path / "workspace"
    manifest = create_fixture(workspace)
    return workspace, manifest


def make_context(
    tmp_path: Path,
    *,
    budget: Budget | None = None,
    connector=None,
    operator_fault: str | None = None,
    task_id: str = "task-test",
    constraints: dict | None = None,
    goal: str = "Test the execution kernel.",
):
    workspace, manifest = sealed_workspace(tmp_path)
    _database, loaded, policy_payload = load_sealed_workspace(workspace)
    policy = load_policy(policy_payload)
    scope = policy.scope(SCOPE_ID)
    chosen = budget or Budget(8, 100, 100_000, 5_000, 8)
    task = Task(
        task_id=task_id,
        goal=goal,
        scope_id=SCOPE_ID,
        budget=chosen,
        acceptance={"metric": "test"},
        constraints=constraints or {},
    )
    context = TaskContext(
        task=task,
        policy=policy,
        scope=scope,
        snapshot_id=loaded["snapshot_id"],
        database_path=_database,
        manifest=loaded,
        meter=BudgetMeter(chosen),
        evidence=EvidenceStore(workspace),
        audit=AuditLog(workspace),
        preflight=preflight(),
        connector=connector or SubprocessConnector(),
        operator_fault=operator_fault,
    )
    return workspace, context, Gateway(), loaded
