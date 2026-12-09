"""Operator startup configuration for the MCP adapter.

The workspace, semantic config name, and budget ceilings are bound once,
from the server command line written by the operator in the host config.
No MCP request can supply or change any of them. The bound record keeps the
physical workspace path in memory only; it is never serialized. The public
``startup_config_digest`` hashes the sealed identities, not the path.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mini_data_agent.budgets import AgentBudget, BudgetConfigError, checked_budget
from mini_data_agent.contracts import canonical_hash, sha256_file
from mini_data_agent.fixtures import (
    MANIFEST_FILENAME,
    POLICY_FILENAME,
    FixtureError,
    load_sealed_workspace,
    workspace_file,
)
from mini_data_agent.policy import PolicyDenied, load_policy
from mini_data_agent.secure_fs import problem_message, workspace_permission_problem

from mini_data_agent.mcp_adapter import ADAPTER_SCHEMA_VERSION

_DISPLAY_CHARS = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-")
DEFAULT_DISPLAY_NAME = "mini-data-agent"


class StartupError(Exception):
    """Startup refused. ``code`` and ``safe_message`` never contain a path."""

    def __init__(self, code: str, safe_message: str) -> None:
        super().__init__(safe_message)
        self.code = code
        self.safe_message = safe_message


@dataclass(frozen=True)
class BoundConfig:
    workspace: Path
    semantic_config: str | None
    budget: AgentBudget
    display_name: str
    snapshot_id: str
    scope_id: str
    policy_sha256: str
    manifest_sha256: str
    semantic_config_sha256: str | None
    startup_config_digest: str

    def public(self) -> dict[str, Any]:
        """Safe summary. No physical path and no file bytes."""

        return {
            "adapter_schema": ADAPTER_SCHEMA_VERSION,
            "display_name": self.display_name,
            "snapshot_id": self.snapshot_id,
            "scope_id": self.scope_id,
            "semantic_config_bound": self.semantic_config is not None,
            "startup_config_digest": self.startup_config_digest,
        }


def bind_startup(
    workspace: str | Path,
    *,
    semantic_config: str | None = None,
    display_name: str | None = None,
    budget_overrides: dict[str, int | float] | None = None,
) -> BoundConfig:
    """Validate and pin the trusted startup binding. No file is written."""

    candidate = Path(workspace)
    # resolve_workspace() would create a missing directory. Startup must not.
    if not candidate.is_dir():
        raise StartupError("workspace_invalid", "workspace is not an existing directory")
    try:
        root = candidate.resolve(strict=True)
    except OSError:
        raise StartupError("workspace_invalid", "workspace is not a sealed fixture") from None
    # P5-S: refuse an insecure workspace before any workspace byte is read and
    # before any tool can run. Read-only: nothing is chmod-ed or rewritten.
    try:
        checked_name = _semantic_name(semantic_config)
    except StartupError:
        checked_name = None  # rejected below with the existing code
    problem = workspace_permission_problem(root, semantic_config=checked_name)
    if problem is not None:
        raise StartupError(problem, problem_message(problem))
    try:
        _database, manifest, policy_payload = load_sealed_workspace(root)
        policy = load_policy(policy_payload)
        scope = policy.scope(str(manifest["scope_id"]))
        policy_sha = sha256_file(workspace_file(root, POLICY_FILENAME))
        manifest_sha = sha256_file(workspace_file(root, MANIFEST_FILENAME))
    except FixtureError as exc:
        raise StartupError(exc.code, exc.safe_message) from None
    except PolicyDenied as exc:
        raise StartupError("policy_invalid", exc.safe_message) from None
    except (OSError, KeyError):
        raise StartupError("workspace_invalid", "workspace is not a sealed fixture") from None
    name = _semantic_name(semantic_config)
    semantic_sha = None
    if name is not None:
        semantic_sha = _optional_sha(root, name)
    try:
        budget = checked_budget(**(budget_overrides or {}))
    except (BudgetConfigError, TypeError) as exc:
        raise StartupError("invalid_budget", getattr(exc, "safe_message", "invalid budget")) from None
    shown = _display_name(display_name)
    digest = canonical_hash(
        {
            "adapter_schema": ADAPTER_SCHEMA_VERSION,
            "snapshot_id": manifest["snapshot_id"],
            "scope_id": scope.scope_id,
            "policy_sha256": policy_sha,
            "manifest_sha256": manifest_sha,
            "semantic_config": name,
            "semantic_config_sha256": semantic_sha,
            "budget": {
                "max_tool_attempts": budget.max_tool_attempts,
                "query_timeout_ms": budget.query_timeout_ms,
                "run_deadline_s": budget.run_deadline_s,
                "max_rows": budget.max_rows,
                "max_output_bytes": budget.max_output_bytes,
            },
            "display_name": shown,
        }
    )
    return BoundConfig(
        workspace=root,
        semantic_config=name,
        budget=budget,
        display_name=shown,
        snapshot_id=str(manifest["snapshot_id"]),
        scope_id=scope.scope_id,
        policy_sha256=policy_sha,
        manifest_sha256=manifest_sha,
        semantic_config_sha256=semantic_sha,
        startup_config_digest=digest,
    )


def current_pin_problem(config: BoundConfig) -> str | None:
    """Re-check the pinned identities before a call. Returns a safe code."""

    # P5-S: cheap per-call re-check of the root and bound files (no directory scan).
    problem = workspace_permission_problem(
        config.workspace, semantic_config=config.semantic_config, scan_artifacts=False
    )
    if problem is not None:
        return problem
    try:
        _database, manifest, _policy = load_sealed_workspace(config.workspace)
    except FixtureError as exc:
        return exc.code
    if manifest.get("snapshot_id") != config.snapshot_id:
        return "snapshot_changed"
    try:
        if sha256_file(workspace_file(config.workspace, POLICY_FILENAME)) != config.policy_sha256:
            return "policy_changed"
        if sha256_file(workspace_file(config.workspace, MANIFEST_FILENAME)) != config.manifest_sha256:
            return "manifest_changed"
    except (FixtureError, OSError):
        return "workspace_unreadable"
    if config.semantic_config is not None:
        if _optional_sha(config.workspace, config.semantic_config) != config.semantic_config_sha256:
            return "semantic_config_changed"
    return None


def _semantic_name(value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value or value != Path(value).name or value.startswith("."):
        raise StartupError("semantic_config_invalid", "semantic config must be a file name inside the workspace")
    return value


def _optional_sha(root: Path, name: str) -> str | None:
    """Digest of the config bytes, or None when the file is absent."""

    try:
        path = workspace_file(root, name)
    except FixtureError:
        return "unreadable"
    if not path.is_file():
        return None
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return "unreadable"


def _display_name(value: str | None) -> str:
    if value is None:
        return DEFAULT_DISPLAY_NAME
    if not value or len(value) > 64 or any(ch not in _DISPLAY_CHARS for ch in value):
        raise StartupError("display_name_invalid", "display name must be 1-64 characters [A-Za-z0-9_.-]")
    return value
