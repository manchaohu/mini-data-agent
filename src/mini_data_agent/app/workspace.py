"""Permission-gated workspace access and the operator semantic install (MDA-01 B/D)."""

from __future__ import annotations

import json
import os
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mini_data_agent.app import AppError
from mini_data_agent.contracts import CanonicalError, parse_json_strict
from mini_data_agent.fixtures import FixtureError, load_sealed_workspace
from mini_data_agent.policy import PolicyDenied, load_policy
from mini_data_agent.secure_fs import (
    create_private_text,
    problem_message,
    replace_private_text,
    workspace_permission_problem,
)
from mini_data_agent.semantic_model import SemanticError, seal_semantic_document, validate_model

SEMANTIC_FILENAME = "semantic.json"
_MAX_DOCUMENT_BYTES = 256 * 1024


def check_workspace(path: str | Path, *, semantic_config: str | None = None) -> Path:
    """Resolved workspace root, or ``AppError``. Never creates, chmods or rewrites anything.

    Existing workspaces that are group/other accessible, foreign-owned or
    contain symlinks are refused with the migration hint; the operator
    migrates them, the application does not.
    """

    candidate = Path(path)
    try:
        info = os.lstat(candidate)
    except OSError as exc:
        raise AppError("workspace_missing", "workspace directory does not exist") from exc
    if not stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode):
        raise AppError("workspace_invalid", "workspace is not a directory")
    try:
        root = candidate.resolve(strict=True)
    except OSError as exc:
        raise AppError("workspace_missing", "workspace directory does not exist") from exc
    if not root.is_dir():
        raise AppError("workspace_invalid", "workspace is not a directory")
    problem = workspace_permission_problem(root, semantic_config=semantic_config)
    if problem is not None:
        raise AppError(problem, problem_message(problem))
    return root


@dataclass(frozen=True)
class AssetSummary:
    asset_id: str
    columns: tuple[tuple[str, str], ...]
    rows: int | None = None
    source_format: str | None = None
    source_sha256: str | None = None
    renamed_columns: int = 0


@dataclass
class WorkspaceSummary:
    root: Path
    scope_id: str
    snapshot_id: str
    dataset: str | None
    fixture_version: str | None
    assets: list[AssetSummary] = field(default_factory=list)
    hidden_assets: list[str] = field(default_factory=list)
    imported: bool = False
    semantic_present: bool = False
    limits: dict[str, Any] = field(default_factory=dict)


def summarize(path: str | Path) -> WorkspaceSummary:
    root = check_workspace(path)
    try:
        _database, manifest, policy_doc = load_sealed_workspace(root)
        scope = load_policy(policy_doc).scope(str(manifest["scope_id"]))
    except (FixtureError, PolicyDenied, KeyError) as exc:
        raise AppError("workspace_invalid", "workspace is not a sealed Mini Data Agent workspace") from exc
    imported = manifest.get("import") if isinstance(manifest.get("import"), dict) else None
    by_asset: dict[str, dict[str, Any]] = {}
    if imported:
        for item in imported.get("sources", []):
            by_asset[f"main.{item.get('asset')}"] = item
    assets = []
    for asset in scope.assets:
        meta = by_asset.get(asset.asset_id, {})
        assets.append(
            AssetSummary(
                asset_id=asset.asset_id,
                columns=tuple((column.name, column.type_name) for column in asset.columns),
                rows=meta.get("row_count"),
                source_format=meta.get("format"),
                source_sha256=meta.get("source_sha256"),
                renamed_columns=sum(1 for c in meta.get("columns", []) if c.get("renamed")),
            )
        )
    hidden = [str(name) for name in manifest.get("unauthorized_assets", []) if isinstance(name, str)]
    return WorkspaceSummary(
        root=root,
        scope_id=str(manifest["scope_id"]),
        snapshot_id=str(manifest["snapshot_id"]),
        dataset=manifest.get("dataset"),
        fixture_version=manifest.get("fixture_version"),
        assets=assets,
        hidden_assets=hidden,
        imported=imported is not None,
        semantic_present=(root / SEMANTIC_FILENAME).is_file(),
        limits=dict(imported.get("limits", {})) if imported else {},
    )


def read_document(path: str | Path) -> dict[str, Any]:
    """Strict JSON of an operator-authored semantic document. Not a symlink, bounded."""

    candidate = Path(path)
    try:
        info = os.lstat(candidate)
    except OSError as exc:
        raise AppError("document_unreadable", "semantic document is not readable") from exc
    if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_DOCUMENT_BYTES:
        raise AppError("document_unreadable", "semantic document must be a regular file under 256 KiB")
    try:
        document = parse_json_strict(candidate.read_text(encoding="utf-8"), reject_duplicate_keys=True)
    except (OSError, UnicodeError, CanonicalError) as exc:
        raise AppError("document_invalid", "semantic document is not strict JSON") from exc
    if not isinstance(document, dict):
        raise AppError("document_invalid", "semantic document must be a JSON object")
    return document


def install_semantic(
    workspace: str | Path,
    document: dict[str, Any],
    *,
    filename: str = SEMANTIC_FILENAME,
    replace: bool = False,
) -> dict[str, Any]:
    """Seal and install an operator-confirmed semantic document.

    This is the approval step and it is an explicit operator action. The
    kernel validator is the only judge: a candidate proposal, an unknown
    field, raw SQL, an unauthorized asset or a metric shape the compiler does
    not support is refused and nothing is written.
    """

    if filename != Path(filename).name or filename.startswith(".") or not filename.endswith(".json"):
        raise AppError("document_name_invalid", "semantic file name must be a plain *.json name")
    root = check_workspace(workspace)
    try:
        _database, manifest, policy_doc = load_sealed_workspace(root)
        scope = load_policy(policy_doc).scope(str(manifest["scope_id"]))
    except (FixtureError, PolicyDenied, KeyError) as exc:
        raise AppError("workspace_invalid", "workspace is not a sealed Mini Data Agent workspace") from exc
    try:
        sealed = seal_semantic_document(document)
        model = validate_model(sealed, scope)
    except SemanticError as exc:
        raise AppError("semantic_rejected", f"the kernel rejected the document: {exc}") from exc
    target = root / filename
    exists = os.path.lexists(target)
    if exists and not replace:
        raise AppError("semantic_exists", "a semantic file already exists; use --replace to overwrite it")
    if exists and target.is_symlink():
        raise AppError("semantic_symlink", "the semantic file path is a symlink")
    text = json.dumps(sealed, sort_keys=True, indent=2, ensure_ascii=True) + "\n"
    try:
        if exists:
            replace_private_text(target, text)
        else:
            create_private_text(target, text)
    except OSError as exc:
        raise AppError("semantic_write_failed", "the semantic file could not be written") from exc
    return {
        "file": filename,
        "canonical_hash": model.config_hash,
        "metrics": [
            {"metric_id": metric_id, "version": version, "operation": item["operation"]}
            for (metric_id, version), item in sorted(model.metrics.items())
        ],
    }
