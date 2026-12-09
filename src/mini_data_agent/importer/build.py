"""Build a sealed, private workspace from operator-selected local sources (MDA-01 C).

Order of work, all inside a private staging directory next to the target:

1. validate the target (new, or an existing empty owner-private directory);
2. copy each source with ``copy_source`` (no symlinks, size bound, hash);
3. load each staged copy in an isolated worker into one DuckDB snapshot;
4. verify the snapshot in a fresh worker (exact table set, no other objects);
5. seal: manifest, policy and snapshot hash in the existing kernel format;
6. check the finished tree with the kernel loaders and the permission check;
7. rename the staging directory to the target.

Any failure removes the staging directory. Nothing is written to the target
until step 7, an existing target is never overwritten, and no source file is
modified.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mini_data_agent.connector import worker_environment
from mini_data_agent.contracts import SCHEMA_VERSION, sha256_file
from mini_data_agent.fixtures import (
    DATABASE_FILENAME,
    MANIFEST_FILENAME,
    POLICY_FILENAME,
    POLICY_VERSION,
    FixtureError,
    load_sealed_workspace,
)
from mini_data_agent.importer.config import IMPORT_SCHEMA, ImportConfig, ImportRefused
from mini_data_agent.importer.sources import copy_source
from mini_data_agent.policy import PolicyDenied, load_policy
from mini_data_agent.secure_fs import (
    PRIVATE_FILE_MODE,
    create_private_text,
    entry_problem,
    problem_message,
    workspace_permission_problem,
)

FIXTURE_VERSION = "mda-import.1"
_WORKER_STDOUT_LIMIT = 1_000_000


@dataclass
class ImportReport:
    workspace: Path
    scope_id: str
    dataset_id: str
    snapshot_id: str
    snapshot_sha256: str
    assets: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": "ok",
            "workspace": str(self.workspace),
            "scope_id": self.scope_id,
            "dataset_id": self.dataset_id,
            "snapshot_id": self.snapshot_id,
            "snapshot_sha256": self.snapshot_sha256,
            "assets": self.assets,
            "warnings": self.warnings,
        }


def _check_target(target: Path) -> Path:
    """Absolute target path. The directory is new or an empty owner-private one."""

    absolute = Path(os.path.abspath(target))
    if "\x00" in str(target):
        raise ImportRefused("workspace_path_invalid", "workspace path is invalid")
    parent = absolute.parent
    if not parent.is_dir():
        raise ImportRefused("workspace_parent_missing", "the parent directory of the workspace does not exist")
    try:
        info = os.lstat(absolute)
    except FileNotFoundError:
        return absolute
    if stat.S_ISLNK(info.st_mode):
        raise ImportRefused("workspace_symlink", "workspace path is a symlink")
    if not stat.S_ISDIR(info.st_mode):
        raise ImportRefused("workspace_exists", "workspace path exists and is not a directory")
    problem = entry_problem(absolute, directory=True)
    if problem is not None:
        raise ImportRefused(problem, problem_message(problem))
    if any(True for _ in os.scandir(absolute)):
        raise ImportRefused("workspace_exists", "workspace directory is not empty; import never overwrites")
    return absolute


def _worker(job: dict[str, Any], cwd: Path, timeout_s: int) -> dict[str, Any]:
    process = subprocess.Popen(
        [sys.executable, "-m", "mini_data_agent.importer.worker"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=worker_environment(),
        cwd=str(cwd),
        start_new_session=True,
        umask=0o077,
    )
    try:
        stdout, _ = process.communicate(json.dumps(job).encode("utf-8"), timeout=timeout_s)
    except subprocess.TimeoutExpired as exc:
        try:
            os.killpg(process.pid, 9)
        except ProcessLookupError:
            pass
        process.wait()
        raise ImportRefused("import_timeout", "the import worker exceeded timeout_s") from exc
    if process.returncode != 0 or len(stdout) > _WORKER_STDOUT_LIMIT:
        raise ImportRefused("import_failed", "the import worker stopped before it finished (resource limit or crash)")
    try:
        payload = json.loads(stdout.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ImportRefused("import_failed", "the import worker returned an unreadable result") from exc
    if not isinstance(payload, dict):
        raise ImportRefused("import_failed", "the import worker returned an unreadable result")
    if payload.get("ok") is not True:
        raise ImportRefused(str(payload.get("code") or "import_failed"), str(payload.get("message") or "import failed"))
    return payload


def _policy_document(catalog: str, scope_id: str, authorized: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "policy_version": POLICY_VERSION,
        "catalog_name": catalog,
        "default_schema": "main",
        "scopes": [
            {
                "scope_id": scope_id,
                "assets": [
                    {
                        "asset_id": f"main.{item['asset']}",
                        "catalog": catalog,
                        "schema": "main",
                        "name": item["asset"],
                        "columns": [{"name": c["name"], "type": c["type"]} for c in item["columns"]],
                    }
                    for item in authorized
                ],
            }
        ],
    }


def _json_text(payload: dict[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, indent=2, ensure_ascii=True) + "\n"


def import_workspace(config: ImportConfig, target: str | Path, *, importer_version: str | None = None) -> ImportReport:
    """Import ``config.sources`` into a new private workspace at ``target``."""

    if importer_version is None:
        from mini_data_agent import __version__ as importer_version
    final = _check_target(Path(target))
    try:
        staging = Path(tempfile.mkdtemp(prefix=".mda-import-", dir=str(final.parent)))
    except OSError as exc:
        raise ImportRefused("workspace_parent_unwritable", "the parent directory of the workspace is not writable") from exc
    try:
        os.chmod(staging, 0o700)
        return _build(config, final, staging, importer_version)
    except ImportRefused:
        raise
    except (OSError, FixtureError, PolicyDenied) as exc:
        raise ImportRefused("import_failed", "the import failed and was rolled back") from exc
    finally:
        if staging.exists() and not staging.is_symlink():
            shutil.rmtree(staging, ignore_errors=True)


def _build(config: ImportConfig, final: Path, staging: Path, importer_version: str) -> ImportReport:
    limits = config.limits
    forbidden = (Path(os.path.realpath(final)), Path(os.path.realpath(staging)))
    scratch = staging / ".src"
    os.mkdir(scratch, 0o700)
    database = staging / DATABASE_FILENAME
    loaded: list[dict[str, Any]] = []
    for index, spec in enumerate(config.sources):
        copy = copy_source(
            spec.path,
            scratch / f"source-{index}.bin",
            fmt=spec.format,
            max_bytes=limits.max_file_bytes,
            forbidden_roots=forbidden,
        )
        job = {
            "op": "load",
            "format": spec.format,
            "source": str(copy.staged),
            "db": str(database),
            "asset": spec.asset,
            "table": spec.table,
            "exclude": list(spec.exclude_columns),
            "types": dict(spec.column_types),
            "delimiter": spec.delimiter,
            "max_rows": limits.max_rows,
            "max_columns": limits.max_columns,
            "timeout_s": limits.timeout_s,
            "max_file_bytes": limits.max_snapshot_bytes,
        }
        result = _worker(job, staging, limits.timeout_s)
        if database.exists() and database.stat().st_size > limits.max_snapshot_bytes:
            raise ImportRefused("snapshot_too_large", "snapshot exceeds max_snapshot_bytes")
        loaded.append(
            {
                "asset": spec.asset,
                "visibility": spec.visibility,
                "format": spec.format,
                "source_name": copy.display_name,
                "source_sha256": copy.sha256,
                "source_bytes": copy.size,
                "table": spec.table,
                "row_count": result["row_count"],
                "excluded_columns": result["excluded"],
                "columns": result["columns"],
            }
        )
        copy.staged.unlink()
    check = _worker(
        {"op": "verify", "db": str(database), "timeout_s": limits.timeout_s, "max_file_bytes": limits.max_snapshot_bytes},
        staging,
        limits.timeout_s,
    )
    expected = sorted(item["asset"] for item in loaded)
    if check["tables"] != expected or any(check["counts"][i["asset"]] != i["row_count"] for i in loaded):
        raise ImportRefused("snapshot_mismatch", "the staged snapshot does not match what was imported")
    if check["extras"]["views"] or check["extras"]["sequences"] or check["extras"]["schemas"] not in ([], ["main"]):
        raise ImportRefused("snapshot_mismatch", "the staged snapshot holds objects that were not imported")
    catalog = str(check["catalog"])
    shutil.rmtree(scratch)
    for leftover in staging.iterdir():
        if leftover.name != DATABASE_FILENAME:
            if leftover.is_dir() and not leftover.is_symlink():
                shutil.rmtree(leftover)
            else:
                leftover.unlink()
    os.chmod(database, PRIVATE_FILE_MODE)
    digest = sha256_file(database)
    authorized = [item for item in loaded if item["visibility"] == "authorized"]
    hidden = [item["asset"] for item in loaded if item["visibility"] == "hidden"]
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "fixture_version": FIXTURE_VERSION,
        "policy_version": POLICY_VERSION,
        "database_file": DATABASE_FILENAME,
        "catalog_name": catalog,
        "snapshot_sha256": digest,
        "snapshot_id": f"snap-{digest}",
        "scope_id": config.scope_id,
        "dataset": config.dataset_id,
        "unauthorized_assets": hidden,
        "import": {
            "schema": IMPORT_SCHEMA,
            "importer": f"mini-data-agent {importer_version}",
            "limits": limits.as_dict(),
            "sources": loaded,
            "notes": [
                "source files were copied, never modified",
                "column names, values and comments are untrusted data",
                "path of each source is not recorded; the source hash is",
            ],
        },
    }
    create_private_text(staging / POLICY_FILENAME, _json_text(_policy_document(catalog, config.scope_id, authorized)))
    create_private_text(staging / MANIFEST_FILENAME, _json_text(manifest))
    if sha256_file(database) != digest:
        raise ImportRefused("snapshot_unstable", "snapshot changed while it was sealed")
    _database, sealed_manifest, policy_payload = load_sealed_workspace(staging)
    load_policy(policy_payload).scope(str(sealed_manifest["scope_id"]))
    problem = workspace_permission_problem(staging)
    if problem is not None:
        raise ImportRefused(problem, problem_message(problem))
    try:
        os.rename(staging, final)
    except OSError as exc:
        raise ImportRefused("workspace_exists", "the workspace could not be created; nothing was written") from exc
    problem = workspace_permission_problem(final)
    if problem is not None:
        shutil.rmtree(final, ignore_errors=True)
        raise ImportRefused(problem, problem_message(problem))
    warnings = [
        "imported columns are untrusted data; sanitized identifiers may differ from source names",
        "no semantic definition is bound; metrics need an operator-confirmed semantic document",
    ]
    if hidden:
        warnings.append("hidden sources are stored in the snapshot but are outside the authorized scope")
    return ImportReport(
        workspace=final,
        scope_id=config.scope_id,
        dataset_id=config.dataset_id,
        snapshot_id=f"snap-{digest}",
        snapshot_sha256=digest,
        assets=[
            {
                "asset_id": f"main.{item['asset']}",
                "visibility": item["visibility"],
                "format": item["format"],
                "rows": item["row_count"],
                "columns": [{k: c[k] for k in ("name", "type", "renamed")} for c in item["columns"]],
                "source_sha256": item["source_sha256"],
                "source_bytes": item["source_bytes"],
            }
            for item in loaded
        ],
        warnings=warnings,
    )
