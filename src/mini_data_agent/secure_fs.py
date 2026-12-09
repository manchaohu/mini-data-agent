"""Owner-private file creation and permission checks for local workspaces (P5-S).

POSIX/Linux only. New workspace directories are created with mode 0700 and
new workspace files with mode 0600 through explicit creation modes, so the
result does not depend on the shell umask. The process-wide umask is never
changed here.

Existing files are never chmod-ed. ``workspace_permission_problem`` inspects
the real filesystem (``lstat``; no client metadata) and reports a safe code so
the MCP adapter can refuse an insecure pre-existing workspace before serving.

Out of scope: privileged users, other processes running as the same UID,
POSIX ACLs, encryption at rest, and the modes of ancestor directories above
the workspace root (for example ``/tmp``).
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

PRIVATE_DIR_MODE = 0o700
PRIVATE_FILE_MODE = 0o600
_FORBIDDEN_BITS = 0o077  # any group or other permission bit

_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_CLOEXEC = getattr(os, "O_CLOEXEC", 0)

# Remediation shown to operators. It names no path and no file content.
MIGRATION_HINT = (
    "as the workspace owner run: chmod 700 WORKSPACE && chmod -R go-rwx WORKSPACE, "
    "or re-create the workspace with the fixture command"
)
OWNER_HINT = "the workspace and its files must be owned by the user running the server"

# Sealed files and append-only artifacts checked by the MCP startup gate.
CORE_FILES = ("fixture.duckdb", "manifest.json", "policy.json")
OPTIONAL_FILES = ("audit.jsonl", ".run.lock", "fixture.duckdb.wal")
ARTIFACT_DIRS = ("evidence", "traces")


def make_private_dir(path: Path) -> None:
    """Create ``path`` with mode 0700 if missing. Existing directories are left as-is."""

    try:
        os.mkdir(path, PRIVATE_DIR_MODE)
    except FileExistsError:
        if not os.path.isdir(path):  # same contract as Path.mkdir(exist_ok=True)
            raise


def create_private_file(path: Path, data: bytes = b"") -> None:
    """Create a new file with mode 0600. Fails if ``path`` exists or is a symlink."""

    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW | _CLOEXEC
    descriptor = os.open(path, flags, PRIVATE_FILE_MODE)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(data)


def create_private_text(path: Path, text: str) -> None:
    create_private_file(path, text.encode("utf-8"))


def open_private_append(path: Path):
    """Append handle. Creates the file 0600 when missing; never changes an existing mode."""

    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | _NOFOLLOW | _CLOEXEC
    descriptor = os.open(path, flags, PRIVATE_FILE_MODE)
    return os.fdopen(descriptor, "a", encoding="utf-8")


def open_private_lock(path: Path):
    """Lock-file handle. Creates the file 0600 when missing; never changes an existing mode."""

    flags = os.O_RDWR | os.O_CREAT | _NOFOLLOW | _CLOEXEC
    descriptor = os.open(path, flags, PRIVATE_FILE_MODE)
    return os.fdopen(descriptor, "a+")


def replace_private_text(path: Path, text: str) -> None:
    """Atomically replace ``path`` with a fresh 0600 file (fixture-owned outputs only)."""

    temporary = path.with_name(path.name + ".tmp")
    if temporary.is_symlink() or temporary.exists():
        temporary.unlink()
    create_private_text(temporary, text)
    os.replace(temporary, path)


def entry_problem(path: Path, *, directory: bool) -> str | None:
    """Safe code if ``path`` is not an owner-private entry of the expected type."""

    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError:
        return "workspace_unreadable"
    if stat.S_ISLNK(info.st_mode):
        return "symlink_escape"
    if directory and not stat.S_ISDIR(info.st_mode):
        return "workspace_invalid"
    if not directory and not stat.S_ISREG(info.st_mode):
        return "workspace_invalid"
    if info.st_uid != os.geteuid():
        return "workspace_not_owned"
    if info.st_mode & _FORBIDDEN_BITS:
        return "workspace_insecure"
    return None


def workspace_permission_problem(
    root: Path,
    *,
    semantic_config: str | None = None,
    scan_artifacts: bool = True,
) -> str | None:
    """First safe problem code for a resolved workspace root, or None when private.

    Checks the root directory, the sealed files, the bound semantic config,
    the audit and lock files, and (when ``scan_artifacts``) the evidence and
    trace directories and every entry in them. Ancestors of ``root`` are not
    checked. Nothing is modified.
    """

    problem = entry_problem(root, directory=True)
    if problem is not None:
        return problem
    names = list(CORE_FILES) + list(OPTIONAL_FILES)
    if semantic_config is not None:
        names.append(semantic_config)
    for name in names:
        problem = entry_problem(root / name, directory=False)
        if problem is not None:
            return problem
    if not scan_artifacts:
        return None
    for name in ARTIFACT_DIRS:
        directory = root / name
        problem = entry_problem(directory, directory=True)
        if problem is not None:
            return problem
        if not directory.exists():
            continue
        try:
            children = sorted(os.scandir(directory), key=lambda entry: entry.name)
        except OSError:
            return "workspace_unreadable"
        for child in children:
            problem = entry_problem(Path(child.path), directory=False)
            if problem is not None:
                return problem
    return None


def problem_message(code: str) -> str:
    """Safe operator message for a permission problem code. No path, no content."""

    if code == "workspace_insecure":
        return "workspace files are accessible to group or other users; " + MIGRATION_HINT
    if code == "workspace_not_owned":
        return OWNER_HINT
    if code == "symlink_escape":
        return "workspace files must not be symlinks"
    if code == "workspace_unreadable":
        return "workspace permissions could not be inspected"
    if code == "workspace_missing":
        return "workspace directory does not exist"
    if code == "workspace_exists":
        return (
            "fixture refuses an existing non-empty directory or workspace and never overwrites; "
            "choose a new directory or an empty directory you own with mode 0700"
        )
    return "workspace entry has an unexpected type"


def existing_workspace_problem(path: Path, *, semantic_config: str | None = None) -> str | None:
    """Gate for the legacy ``run`` command: safe code, or None when the workspace may be used.

    Runs before any model, provider, data or workspace work. A workspace root that
    is itself reached through a symlink is resolved first (as for the MCP server);
    everything inside it is checked with ``workspace_permission_problem``, so the
    legacy CLI and the MCP server refuse the same workspaces. Nothing is created,
    changed or chmod-ed; a missing directory is reported, not created.
    """

    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return "workspace_missing"
    except OSError:
        return "workspace_unreadable"
    if not (stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode)):
        return "workspace_invalid"
    try:
        root = Path(path).resolve(strict=True)
    except OSError:
        return "workspace_missing"
    if not root.is_dir():
        return "workspace_invalid"
    return workspace_permission_problem(root, semantic_config=semantic_config)


def fixture_target_problem(path: Path) -> str | None:
    """Gate for the legacy ``fixture`` command: safe code, or None when the target is acceptable.

    Acceptable: a path that does not exist yet (the directory is then created
    0700), or an existing **empty** directory owned by the caller with no group
    or other permission bit. Everything else is refused before anything is
    written: an existing non-empty directory or workspace (no overwrite), a
    foreign-owned or loose directory, a symlink, a non-directory. The target is
    never chmod-ed or modified by a refusal.
    """

    try:
        os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError:
        return "workspace_unreadable"
    problem = entry_problem(path, directory=True)
    if problem is not None:
        return problem
    try:
        with os.scandir(path) as entries:
            if any(True for _ in entries):
                return "workspace_exists"
    except OSError:
        return "workspace_unreadable"
    return None
