"""Shared task setup for the stub runtime and the agent loop.

The session binds the sealed workspace, policy, snapshot, and audit stream.
It does not choose tools and it does not read evaluation answers.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from mini_data_agent.connector import SubprocessConnector
from mini_data_agent.contracts import RUN_MODES, BudgetMeter, Task, canonical_dumps, sha256_file
from mini_data_agent.evidence import AuditLog, EvidenceStore, redact
from mini_data_agent.fixtures import FixtureError, load_sealed_workspace
from mini_data_agent.gateway import Gateway, TaskContext
from mini_data_agent.policy import PolicyDenied, load_policy
from mini_data_agent.preflight import run_preflight
from mini_data_agent.secure_fs import create_private_text, make_private_dir


class TaskSession:
    def __init__(
        self,
        workspace: Path,
        database: Path,
        manifest: dict[str, Any],
        policy: Any,
        scope: Any,
        task: Task,
        context: TaskContext,
        gateway: Gateway,
        evidence: EvidenceStore,
        audit: AuditLog,
    ) -> None:
        self.workspace = workspace
        self.database = database
        self.manifest = manifest
        self.policy = policy
        self.scope = scope
        self.task = task
        self.context = context
        self.gateway = gateway
        self.evidence = evidence
        self.audit = audit
        # P3-H label only. It grants nothing and is None on the legacy path.
        self.execution_mode: str | None = None

    @classmethod
    def open(
        cls,
        workspace: Path,
        task: Task,
        *,
        operator_fault: str | None = None,
        run_mode: str = "stub",
        model_version: str | None = None,
        connector: Any = None,
    ) -> "TaskSession":
        if run_mode not in RUN_MODES:
            raise FixtureError("invalid_run_mode", "run mode is not available")
        if model_version is not None:
            model_version = bounded_model_version(model_version)
        database, manifest, policy_payload = load_sealed_workspace(workspace)
        try:
            policy = load_policy(policy_payload)
            scope = policy.scope(manifest["scope_id"])
        except PolicyDenied as exc:
            raise FixtureError("policy_invalid", exc.safe_message) from exc
        if task.scope_id != scope.scope_id:
            raise FixtureError("policy_invalid", "task scope is not loaded")
        preflight = run_preflight()
        evidence = EvidenceStore(workspace)
        audit = AuditLog(workspace)
        context = TaskContext(
            task=task,
            policy=policy,
            scope=scope,
            snapshot_id=manifest["snapshot_id"],
            database_path=database,
            manifest=manifest,
            meter=BudgetMeter(task.budget),
            evidence=evidence,
            audit=audit,
            preflight=preflight,
            connector=connector or SubprocessConnector(),
            operator_fault=operator_fault,
            run_mode=run_mode,
            model_version=model_version,
        )
        return cls(
            workspace,
            database,
            manifest,
            policy,
            scope,
            task,
            context,
            Gateway(),
            evidence,
            audit,
        )

    def snapshot_ok(self) -> bool:
        digest = sha256_file(self.database)
        return digest == self.manifest.get("snapshot_sha256") and self.context.snapshot_id == f"snap-{digest}"

    def write_trace(self, task_id: str, payload: dict[str, Any]) -> str:
        root = self.workspace.resolve()
        traces = root / "traces"
        make_private_dir(traces)
        if traces.is_symlink() or traces.resolve() != traces:
            raise FixtureError("path_escape", "trace directory escapes the workspace")
        path = traces / f"{task_id}.json"
        if path.parent != traces or path.exists() or path.is_symlink():
            raise FixtureError("trace_exists", "trace path is not available")
        try:
            create_private_text(path, canonical_dumps(redact(payload)) + "\n")
        except FileExistsError as exc:
            raise FixtureError("trace_exists", "trace path is not available") from exc
        return f"traces/{task_id}.json"


def bounded_model_version(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or len(cleaned) > 128 or "\n" in cleaned or "\r" in cleaned:
        return None
    return cleaned
