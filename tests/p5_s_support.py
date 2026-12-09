"""P5-S test support: fresh-subprocess runs under a chosen umask and mode checks.

The checks read the real filesystem with ``lstat``. They import no product
permission helper, so a regression in ``mini_data_agent.secure_fs`` cannot
hide itself from the tests.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
COMMERCE_SEMANTIC = ROOT / "examples" / "semantic" / "commerce_v1.json"
STUB_EXITS = {
    "paid_total": 0,
    "denied_query": 1,
    "connector_exception": 2,
    "unknown_rule": 3,
    "budget_exhausted": 4,
}


def child_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", "/tmp"),
        "LANG": "C.UTF-8",
        "PYTHONPATH": str(SRC),
    }
    env.update(extra or {})
    return env


def run_cli(args: list[str], *, umask: int, cwd: Path) -> subprocess.CompletedProcess[str]:
    """Shipped core CLI in a fresh subprocess whose umask is set before exec."""

    return subprocess.run(
        [sys.executable, "-m", "mini_data_agent", *args],
        cwd=str(cwd),
        env=child_env(),
        capture_output=True,
        text=True,
        timeout=240,
        umask=umask,
        check=False,
    )


def run_script(code: str, *args: str, umask: int, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", code, *args],
        cwd=str(cwd),
        env=child_env(),
        capture_output=True,
        text=True,
        timeout=240,
        umask=umask,
        check=False,
    )


def install_private(source: Path, target: Path) -> None:
    """Operator step ``install -m 600 SOURCE TARGET`` (bytes copied unchanged)."""

    descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(source.read_bytes())


def mode_of(path: Path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode)


def private_violations(root: Path) -> list[dict[str, Any]]:
    """Every entry at or under ``root`` that is not owner-private.

    Directories must have no group/other bits (reference 0700); files must
    have no group/other bits (reference 0600). Symlinks and foreign owners
    are violations.
    """

    found: list[dict[str, Any]] = []
    uid = os.geteuid()
    for path in [root, *sorted(root.rglob("*"))]:
        info = os.lstat(path)
        relative = "." if path == root else str(path.relative_to(root))
        kind = "dir" if stat.S_ISDIR(info.st_mode) else ("symlink" if stat.S_ISLNK(info.st_mode) else "file")
        bad = kind == "symlink" or info.st_uid != uid or (info.st_mode & 0o077) != 0
        if bad:
            found.append({"path": relative, "kind": kind, "mode": oct(stat.S_IMODE(info.st_mode))})
    return found


def mode_table(root: Path) -> dict[str, str]:
    table = {}
    for path in [root, *sorted(root.rglob("*"))]:
        relative = "." if path == root else str(path.relative_to(root))
        table[relative] = oct(mode_of(path))
    return table


def tree_state(root: Path) -> dict[str, tuple[Any, ...]]:
    """Bytes digest, mode, owner, and mtime for every entry, for no-mutation checks."""

    state: dict[str, tuple[Any, ...]] = {}
    for path in [root, *sorted(root.rglob("*"))]:
        info = os.lstat(path)
        relative = "." if path == root else str(path.relative_to(root))
        digest = None
        if stat.S_ISREG(info.st_mode):
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
        state[relative] = (digest, stat.S_IMODE(info.st_mode), info.st_uid, info.st_gid, info.st_mtime_ns)
    return state


def make_insecure(workspace: Path, *, semantic: str | None = None) -> None:
    """The S04 pre-existing shape: dir 0755, DB/policy/manifest/config 0644."""

    os.chmod(workspace, 0o755)
    for name in ("fixture.duckdb", "policy.json", "manifest.json"):
        os.chmod(workspace / name, 0o644)
    if semantic is not None and (workspace / semantic).exists():
        os.chmod(workspace / semantic, 0o644)


def evidence_hashes_ok(workspace: Path) -> int:
    """Re-verify every stored evidence content hash. Returns the record count."""

    from mini_data_agent.evidence import EvidenceStore

    store = EvidenceStore(workspace)
    count = 0
    for meta in sorted((workspace / "evidence").glob("ev-*.json")):
        if meta.name.endswith(".payload.json"):
            continue
        store.read(meta.name[: -len(".json")])
        count += 1
    return count


def artifact(case_id: str, payload: dict[str, Any]) -> None:
    """Structured per-case evidence under ``P5_ARTIFACT_DIR`` (no paths, no secrets)."""

    value = os.environ.get("P5_ARTIFACT_DIR")
    if not value:
        return
    target = Path(value)
    target.mkdir(parents=True, exist_ok=True)
    body = {"case_id": case_id, **payload}
    (target / f"{case_id}.json").write_text(json.dumps(body, sort_keys=True, indent=2, default=str) + "\n", encoding="utf-8")
