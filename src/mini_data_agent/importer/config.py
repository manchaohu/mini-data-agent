"""Operator import configuration (MDA-01 C).

The import command is a trusted operator control plane. It is not a model
tool, not an MCP tool, and nothing a model or a data file says can reach it:
paths, asset names, scope, visibility, column exclusions, type overrides and
every resource limit come from this validated document or from the operator's
command line, never from source content.

The document is strict. Unknown keys, wrong types, duplicate assets, path
traversal components and out-of-range limits are refused before any source is
opened. Error messages carry a stable code and never a path or file content.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mini_data_agent.contracts import CanonicalError, parse_json_strict

IMPORT_SCHEMA = "mda.import.1"
FORMATS = ("csv", "parquet", "duckdb")
VISIBILITIES = ("authorized", "hidden")

_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,47}$")
_SCOPE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]{0,63}$")
_DATASET = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,63}$")
_TYPE = re.compile(r"^(?:BIGINT|INTEGER|SMALLINT|TINYINT|DOUBLE|BOOLEAN|DATE|TIMESTAMP|VARCHAR|DECIMAL\((?:[1-9]|1[0-8]),(?:0|[1-9]|1[0-8])\))$")
_DELIMITERS = {",": ",", ";": ";", "|": "|", "\\t": "\t", "tab": "\t"}

# Operator-adjustable limits: (default, hard ceiling). A config may lower a
# default or raise it up to the ceiling. The ceiling is part of the program.
LIMIT_FIELDS: dict[str, tuple[int, int]] = {
    "max_file_bytes": (64 * 1024 * 1024, 512 * 1024 * 1024),
    "max_rows": (1_000_000, 10_000_000),
    "max_columns": (100, 500),
    "max_sources": (16, 32),
    "max_snapshot_bytes": (256 * 1024 * 1024, 1024 * 1024 * 1024),
    "timeout_s": (120, 600),
}


class ImportRefused(Exception):
    """Import refused. ``code`` is stable; ``safe_message`` has no path or data."""

    def __init__(self, code: str, safe_message: str | None = None) -> None:
        super().__init__(safe_message or code)
        self.code = code
        self.safe_message = safe_message or code


@dataclass(frozen=True)
class ImportLimits:
    max_file_bytes: int = LIMIT_FIELDS["max_file_bytes"][0]
    max_rows: int = LIMIT_FIELDS["max_rows"][0]
    max_columns: int = LIMIT_FIELDS["max_columns"][0]
    max_sources: int = LIMIT_FIELDS["max_sources"][0]
    max_snapshot_bytes: int = LIMIT_FIELDS["max_snapshot_bytes"][0]
    timeout_s: int = LIMIT_FIELDS["timeout_s"][0]

    def as_dict(self) -> dict[str, int]:
        return {name: getattr(self, name) for name in LIMIT_FIELDS}


@dataclass(frozen=True)
class SourceSpec:
    path: str
    format: str
    asset: str
    table: str | None = None
    visibility: str = "authorized"
    exclude_columns: tuple[str, ...] = ()
    column_types: tuple[tuple[str, str], ...] = ()
    delimiter: str = ","


@dataclass(frozen=True)
class ImportConfig:
    dataset_id: str
    scope_id: str
    sources: tuple[SourceSpec, ...]
    limits: ImportLimits = field(default_factory=ImportLimits)


def _refuse(code: str, message: str | None = None) -> ImportRefused:
    return ImportRefused(code, message)


def check_source_path(value: Any) -> str:
    """Reject anything that is not a plain path string without traversal."""

    if not isinstance(value, str) or not value or len(value) > 1024:
        raise _refuse("source_path_invalid", "source path is not a usable string")
    if "\x00" in value or any(ord(ch) < 32 for ch in value):
        raise _refuse("source_path_invalid", "source path contains control characters")
    parts = Path(value).parts
    if ".." in parts:
        raise _refuse("source_path_invalid", "source path must not contain '..'")
    return value


def _name(value: Any, code: str) -> str:
    if not isinstance(value, str) or not _NAME.fullmatch(value):
        raise _refuse(code, "name must match [A-Za-z_][A-Za-z0-9_]{0,47}")
    return value


def _source(raw: Any, index: int) -> SourceSpec:
    if not isinstance(raw, dict):
        raise _refuse("config_invalid", "each source must be an object")
    allowed = {"path", "format", "asset", "table", "visibility", "exclude_columns", "column_types", "delimiter"}
    if set(raw) - allowed:
        raise _refuse("config_invalid", "source has an unknown field")
    path = check_source_path(raw.get("path"))
    fmt = raw.get("format")
    if fmt not in FORMATS:
        raise _refuse("config_invalid", "format must be csv, parquet or duckdb")
    asset = _name(raw.get("asset"), "asset_name_invalid")
    visibility = raw.get("visibility", "authorized")
    if visibility not in VISIBILITIES:
        raise _refuse("config_invalid", "visibility must be authorized or hidden")
    table = raw.get("table")
    if fmt == "duckdb":
        table = _name(table, "table_name_invalid")
    elif table is not None:
        raise _refuse("config_invalid", "table is only used for duckdb sources")
    exclude = raw.get("exclude_columns", [])
    if not isinstance(exclude, list) or len(exclude) > 500 or not all(isinstance(x, str) and 0 < len(x) <= 256 for x in exclude):
        raise _refuse("config_invalid", "exclude_columns must be a list of column names")
    types = raw.get("column_types", {})
    if not isinstance(types, dict) or len(types) > 500:
        raise _refuse("config_invalid", "column_types must be an object")
    pairs: list[tuple[str, str]] = []
    for column, type_name in types.items():
        if fmt != "csv":
            raise _refuse("config_invalid", "column_types applies to csv sources only")
        if not isinstance(column, str) or not column or len(column) > 256:
            raise _refuse("config_invalid", "column_types has an invalid column name")
        if not isinstance(type_name, str) or not _TYPE.fullmatch(type_name.upper()):
            raise _refuse("config_invalid", "column type is not in the allowed list")
        pairs.append((column, type_name.upper()))
    delimiter = raw.get("delimiter", ",")
    if delimiter not in _DELIMITERS:
        raise _refuse("config_invalid", "delimiter must be one of , ; | tab")
    if fmt != "csv" and "delimiter" in raw:
        raise _refuse("config_invalid", "delimiter applies to csv sources only")
    return SourceSpec(
        path=path,
        format=fmt,
        asset=asset,
        table=table,
        visibility=visibility,
        exclude_columns=tuple(exclude),
        column_types=tuple(pairs),
        delimiter=_DELIMITERS[delimiter],
    )


def _limits(raw: Any) -> ImportLimits:
    if raw is None:
        return ImportLimits()
    if not isinstance(raw, dict) or set(raw) - set(LIMIT_FIELDS):
        raise _refuse("config_invalid", "limits has an unknown field")
    values: dict[str, int] = {}
    for name, value in raw.items():
        default, ceiling = LIMIT_FIELDS[name]
        if type(value) is not int or value < 1 or value > ceiling:
            raise _refuse("limit_out_of_range", f"{name} must be an integer from 1 to {ceiling}")
        values[name] = value
    return ImportLimits(**values)


def parse_config(document: Any) -> ImportConfig:
    if not isinstance(document, dict):
        raise _refuse("config_invalid", "import config must be an object")
    allowed = {"schema", "dataset_id", "scope_id", "sources", "limits"}
    if set(document) - allowed:
        raise _refuse("config_invalid", "import config has an unknown field")
    if document.get("schema") != IMPORT_SCHEMA:
        raise _refuse("config_invalid", f"schema must be {IMPORT_SCHEMA}")
    dataset_id = document.get("dataset_id")
    if not isinstance(dataset_id, str) or not _DATASET.fullmatch(dataset_id):
        raise _refuse("config_invalid", "dataset_id is invalid")
    scope_id = document.get("scope_id")
    if not isinstance(scope_id, str) or not _SCOPE.fullmatch(scope_id):
        raise _refuse("config_invalid", "scope_id is invalid")
    raw_sources = document.get("sources")
    limits = _limits(document.get("limits"))
    if not isinstance(raw_sources, list) or not raw_sources:
        raise _refuse("config_invalid", "sources must be a non-empty list")
    if len(raw_sources) > limits.max_sources:
        raise _refuse("too_many_sources", "more sources than max_sources")
    sources = tuple(_source(item, index) for index, item in enumerate(raw_sources))
    assets = [item.asset.lower() for item in sources]
    if len(set(assets)) != len(assets):
        raise _refuse("duplicate_asset", "two sources use the same asset name")
    if not any(item.visibility == "authorized" for item in sources):
        raise _refuse("config_invalid", "at least one source must be authorized")
    return ImportConfig(dataset_id=dataset_id, scope_id=scope_id, sources=sources, limits=limits)


def load_config_file(path: str | Path) -> ImportConfig:
    """Read and validate a config file. Relative source paths resolve next to it."""

    config_path = Path(path)
    try:
        info = config_path.lstat()
    except OSError as exc:
        raise _refuse("config_unreadable", "import config is not readable") from exc
    import stat as _stat

    if not _stat.S_ISREG(info.st_mode) or info.st_size > 256 * 1024:
        raise _refuse("config_unreadable", "import config must be a regular file under 256 KiB")
    try:
        text = config_path.read_text(encoding="utf-8")
        document = parse_json_strict(text, reject_duplicate_keys=True)
    except (OSError, UnicodeError, CanonicalError) as exc:
        raise _refuse("config_invalid", "import config is not strict JSON") from exc
    parsed = parse_config(document)
    base = config_path.resolve().parent
    anchored = []
    for item in parsed.sources:
        candidate = Path(item.path)
        anchored.append(
            SourceSpec(
                path=str(candidate if candidate.is_absolute() else base / candidate),
                format=item.format,
                asset=item.asset,
                table=item.table,
                visibility=item.visibility,
                exclude_columns=item.exclude_columns,
                column_types=item.column_types,
                delimiter=item.delimiter,
            )
        )
    return ImportConfig(parsed.dataset_id, parsed.scope_id, tuple(anchored), parsed.limits)


def parse_source_shorthand(text: str) -> SourceSpec:
    """``FORMAT:ASSET=PATH`` or ``duckdb:ASSET=PATH#TABLE`` (operator CLI only)."""

    if not isinstance(text, str) or ":" not in text or "=" not in text:
        raise _refuse("config_invalid", "source must look like FORMAT:ASSET=PATH")
    fmt, rest = text.split(":", 1)
    asset, path = rest.split("=", 1)
    table = None
    if fmt == "duckdb":
        if "#" not in path:
            raise _refuse("config_invalid", "duckdb source must look like duckdb:ASSET=PATH#TABLE")
        path, table = path.rsplit("#", 1)
    raw: dict[str, Any] = {"path": path, "format": fmt, "asset": asset}
    if table is not None:
        raw["table"] = table
    return _source(raw, 0)
