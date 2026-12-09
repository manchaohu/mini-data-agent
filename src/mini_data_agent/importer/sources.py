"""Controlled local source copy (MDA-01 C).

The operator names a local file. This module opens it without following a
symlink, copies at most ``max_bytes`` into a private staging file while
hashing the bytes it copied, and checks the file kind. The original file is
only read. DuckDB later reads the staged copy, not the original, so the
recorded hash is the hash of exactly the bytes that were imported.
"""

from __future__ import annotations

import codecs
import hashlib
import os
import stat
from dataclasses import dataclass
from pathlib import Path

from mini_data_agent.importer.config import ImportRefused, check_source_path

_CHUNK = 1024 * 1024
_SNIFF = 64 * 1024
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_CLOEXEC = getattr(os, "O_CLOEXEC", 0)


@dataclass(frozen=True)
class SourceCopy:
    staged: Path
    sha256: str
    size: int
    display_name: str


def _display(path: Path) -> str:
    name = path.name[:64]
    return "".join(ch if ch.isprintable() and ord(ch) < 127 else "?" for ch in name) or "source"


def reject_symlink_components(path: Path) -> None:
    """Refuse a symlink at any component of the path as written by the operator.

    The path is not resolved. An operator whose directory contains a symlink
    passes the real path instead.
    """

    current = Path(path.anchor) if path.anchor else Path.cwd()
    parts = path.parts[1:] if path.anchor else path.parts
    for part in parts:
        current = current / part
        try:
            info = os.lstat(current)
        except FileNotFoundError as exc:
            raise ImportRefused("source_missing", "source file does not exist") from exc
        except OSError as exc:
            raise ImportRefused("source_unreadable", "source file cannot be inspected") from exc
        if stat.S_ISLNK(info.st_mode):
            raise ImportRefused("source_symlink", "source path contains a symlink; pass the resolved real path")


def _sniff(fmt: str, head: bytes, tail: bytes, size: int) -> None:
    if fmt == "parquet":
        if size < 12 or head[:4] != b"PAR1" or tail[-4:] != b"PAR1":
            raise ImportRefused("source_format_mismatch", "file is not a Parquet file")
    elif fmt == "duckdb":
        if size < 4096 or head[8:12] != b"DUCK":
            raise ImportRefused("source_format_mismatch", "file is not a DuckDB database file")
    else:
        if b"\x00" in head:
            raise ImportRefused("source_format_mismatch", "csv source contains NUL bytes")
        decoder = codecs.getincrementaldecoder("utf-8")(errors="strict")
        try:
            decoder.decode(head, final=size <= len(head))
        except UnicodeDecodeError as exc:
            raise ImportRefused("source_format_mismatch", "csv source is not valid UTF-8") from exc


def copy_source(
    path_text: str,
    destination: Path,
    *,
    fmt: str,
    max_bytes: int,
    forbidden_roots: tuple[Path, ...] = (),
) -> SourceCopy:
    check_source_path(path_text)
    path = Path(os.path.abspath(path_text))
    reject_symlink_components(path)
    resolved = path.resolve(strict=True)
    for root in forbidden_roots:
        try:
            resolved.relative_to(root)
        except ValueError:
            continue
        raise ImportRefused("source_overlaps_workspace", "source file lies inside the import workspace")
    if fmt == "duckdb":
        wal = Path(str(path) + ".wal")
        if os.path.lexists(wal):
            raise ImportRefused("source_wal_present", "DuckDB file has a write-ahead log; run CHECKPOINT and close it first")
    try:
        descriptor = os.open(path, os.O_RDONLY | _NOFOLLOW | _NONBLOCK | _CLOEXEC)
    except OSError as exc:
        raise ImportRefused("source_unreadable", "source file cannot be opened") from exc
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise ImportRefused("source_not_regular", "source must be a regular file")
        if info.st_size > max_bytes:
            raise ImportRefused("source_too_large", "source file is larger than max_file_bytes")
        digest = hashlib.sha256()
        total = 0
        head = b""
        tail = b""
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW | _CLOEXEC
        out = os.open(destination, flags, 0o600)
        try:
            with os.fdopen(out, "wb") as sink, os.fdopen(descriptor, "rb", closefd=False) as source:
                while True:
                    chunk = source.read(_CHUNK)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        raise ImportRefused("source_too_large", "source file is larger than max_file_bytes")
                    if len(head) < _SNIFF:
                        head += chunk[: _SNIFF - len(head)]
                    tail = (tail + chunk)[-16:]
                    digest.update(chunk)
                    sink.write(chunk)
        except OSError as exc:
            raise ImportRefused("source_unreadable", "source file could not be read") from exc
        after = os.fstat(descriptor)
        if after.st_size != total or after.st_mtime_ns != info.st_mtime_ns:
            raise ImportRefused("source_changed", "source file changed while it was copied")
    finally:
        os.close(descriptor)
    _sniff(fmt, head, tail, total)
    return SourceCopy(staged=destination, sha256=digest.hexdigest(), size=total, display_name=_display(path))
