"""Owner-private store for rule sets, drafts, approvals and run reports (MDA-02 A).

Everything lives under ``<workspace>/pro`` (directory 0700, files 0600, created with
explicit modes, never through a symlink). Documents are strict JSON with a
``content_hash`` over their canonical body, so a file edited after it was written is
detected on load. Reports are write-once. The store holds results and operator
documents; it holds no credential and no raw data beyond the bounded samples a report
already contains.
"""

from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path
from typing import Any

from mini_data_agent.app import AppError
from mini_data_agent.contracts import CanonicalError, canonical_hash, parse_json_strict
from mini_data_agent.secure_fs import create_private_text, make_private_dir, replace_private_text

STORE_DIR = "pro"
KINDS = ("rules", "reports", "drafts", "approvals", "analyses")
MAX_DOCUMENT_BYTES = 512 * 1024
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")
HASH_KEY = "content_hash"


def body_hash(document: dict[str, Any]) -> str:
    return canonical_hash({key: value for key, value in document.items() if key != HASH_KEY})


def sealed(document: dict[str, Any]) -> dict[str, Any]:
    document = {key: value for key, value in document.items() if key != HASH_KEY}
    document[HASH_KEY] = canonical_hash(document)
    return document


def check_name(name: str) -> str:
    if not isinstance(name, str) or not _NAME.fullmatch(name) or name.endswith(".tmp"):
        raise AppError("store_name_invalid", "name must match [A-Za-z0-9][A-Za-z0-9_.-]{0,79}")
    return name


class ProStore:
    def __init__(self, workspace: Path) -> None:
        self.root = Path(workspace).resolve(strict=True)
        self.base = self.root / STORE_DIR

    def _directory(self, kind: str, *, create: bool) -> Path:
        if kind not in KINDS:
            raise AppError("store_kind_invalid", "unknown store kind")
        if create:
            self._private_dir(self.base)
            self._private_dir(self.base / kind)
        return self.base / kind

    @staticmethod
    def _private_dir(path: Path) -> None:
        if os.path.lexists(path):
            info = os.lstat(path)
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                raise AppError("store_unsafe", "store path is not a plain directory")
            if info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise AppError("store_unsafe", "store directory is not owner-private")
            return
        make_private_dir(path)

    def path(self, kind: str, name: str) -> Path:
        return self._directory(kind, create=False) / (check_name(name) + ".json")

    def exists(self, kind: str, name: str) -> bool:
        return os.path.lexists(self.path(kind, name))

    def names(self, kind: str) -> list[str]:
        directory = self._directory(kind, create=False)
        if not directory.is_dir():
            return []
        return sorted(p.name[: -len(".json")] for p in directory.iterdir() if p.name.endswith(".json") and not p.is_symlink())

    def write(self, kind: str, name: str, document: dict[str, Any], *, replace: bool = False) -> dict[str, Any]:
        """Seal and store ``document``. Refuses to overwrite unless ``replace``."""

        directory = self._directory(kind, create=True)
        target = directory / (check_name(name) + ".json")
        stored = sealed(document)
        text = json.dumps(stored, sort_keys=True, indent=2, ensure_ascii=True) + "\n"
        if len(text.encode("utf-8")) > MAX_DOCUMENT_BYTES:
            raise AppError("store_too_large", "document exceeds the store size limit")
        exists = os.path.lexists(target)
        if exists and not replace:
            raise AppError("store_exists", f"{kind} entry already exists")
        if exists and target.is_symlink():
            raise AppError("store_unsafe", "store entry is a symlink")
        try:
            if exists:
                replace_private_text(target, text)
            else:
                create_private_text(target, text)
        except OSError as exc:
            raise AppError("store_write_failed", "the document could not be written") from exc
        return stored

    def read(self, kind: str, name: str) -> dict[str, Any]:
        target = self.path(kind, name)
        try:
            info = os.lstat(target)
        except OSError as exc:
            raise AppError("store_missing", f"{kind} entry does not exist") from exc
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_DOCUMENT_BYTES:
            raise AppError("store_unsafe", "store entry is not a regular file of acceptable size")
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise AppError("store_unsafe", "store entry is not owner-private")
        try:
            document = parse_json_strict(target.read_text(encoding="utf-8"), reject_duplicate_keys=True)
        except (OSError, UnicodeError, CanonicalError) as exc:
            raise AppError("store_invalid", "stored document is not strict JSON") from exc
        if not isinstance(document, dict) or document.get(HASH_KEY) != body_hash(document):
            raise AppError("store_tampered", "stored document does not match its content hash")
        return document
