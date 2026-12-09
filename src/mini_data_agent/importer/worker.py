"""Isolated import worker (MDA-01 C). Run as ``python -m mini_data_agent.importer.worker``.

One process loads exactly one staged source copy into the staging snapshot
database, or verifies the finished snapshot. The job arrives on stdin and is
built only by ``mini_data_agent.importer.build``; no model or data file chooses
any field of it.

Controls inside this process:

* external access is disabled and locked after the staging database is
  opened. The only readable path is the staged source copy (``allowed_paths``).
  There is no ATTACH of any other file, no extension install or autoload, no
  network and no COPY/EXPORT. The configuration is locked so SQL cannot undo
  it.
* source text (column names, cell values, table comments) is never placed in
  SQL text. Columns are addressed by position and named by identifiers this
  module generated. Values travel only as bound parameters or file contents.
* only base tables of a DuckDB source are read. Views, macros, sequences and
  other objects in the source file are never evaluated.
* resource limits: address space, CPU seconds and written file size.
"""

from __future__ import annotations

import csv
import json
import sys
from typing import Any

from mini_data_agent.importer.names import display_text, normalize_type, safe_identifiers

_SETTINGS = (
    ("autoinstall_known_extensions", "false"),
    ("autoload_known_extensions", "false"),
    ("threads", "2"),
)


def _emit(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, sort_keys=True))


def _fail(code: str, message: str) -> int:
    _emit({"ok": False, "code": code, "message": message})
    return 0


def _apply_rlimits(timeout_s: int, max_file_bytes: int) -> None:
    try:
        import resource
    except ImportError:  # pragma: no cover - POSIX only
        return
    address = 8 * 1024 * 1024 * 1024
    resource.setrlimit(resource.RLIMIT_AS, (address, address))
    cpu = max(10, int(timeout_s))
    resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu))
    # Writes (database, WAL, spill files) are bounded; the staging copy is
    # created by the parent and is not counted here.
    resource.setrlimit(resource.RLIMIT_FSIZE, (max_file_bytes, max_file_bytes))


def _quote(identifier: str) -> str:
    # Only generated identifiers reach here; this is a second guard.
    if not identifier.replace("_", "a").isalnum() or identifier[0].isdigit():
        raise ValueError("unsafe identifier")
    return '"' + identifier + '"'


def _sql_path(path: str) -> str:
    return path.replace("'", "''")


class Refused(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _open(db_path: str, source_path: str | None, read_only: bool = False, extra_paths: tuple[str, ...] = ()):
    import duckdb

    connection = duckdb.connect(db_path, read_only=read_only)
    for name, value in _SETTINGS:
        connection.execute(f"SET {name}={value}")
    connection.execute("SET memory_limit='1GB'")
    if source_path is not None:
        allowed = ", ".join(f"'{_sql_path(item)}'" for item in (source_path,) + extra_paths)
        connection.execute(f"SET allowed_paths=[{allowed}]")
    connection.execute("SET enable_external_access=false")
    connection.execute("SET lock_configuration=true")
    return connection


_CSV_FIELD_LIMIT = 1_048_576


def scan_csv(path: str, delimiter: str, max_rows: int, max_columns: int, excluded: int) -> tuple[list[str], int]:
    """MDA-01-R M2: the first logical record is the header; every record has the header's width.

    Streams the staged copy once with the standard ``csv`` reader (logical records, so quoted
    delimiters and newlines are fine, CRLF is fine, physical lines are never counted). Memory is
    bounded to one record. Returns ``(header, data_record_count)`` or refuses with a stable
    ``source_parse_error``. DuckDB's own reading is then cross-checked against this result, so
    a sniffer that skips lines or rewrites the header cannot turn a malformed file into a
    smaller, successful import.
    """

    csv.field_size_limit(_CSV_FIELD_LIMIT)
    header: list[str] | None = None
    count = 0
    blank_run = 0
    try:
        with open(path, "r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.reader(handle, delimiter=delimiter, quotechar='"', doublequote=True, strict=True)
            for record in reader:
                if any("\x00" in cell for cell in record):
                    raise Refused("source_parse_error", "csv contains a NUL character")
                if not record:  # a blank line: tolerated only at the end of the file
                    blank_run += 1
                    continue
                if blank_run:
                    raise Refused("source_parse_error", "csv has a blank line before a record")
                if header is None:
                    header = record
                    if len(header) > max_columns + excluded:
                        raise Refused("too_many_columns", "source has more columns than max_columns")
                    continue
                if len(record) != len(header):
                    raise Refused("source_parse_error", "a csv record has a different number of fields than the header")
                count += 1
                if count > max_rows:
                    raise Refused("too_many_rows", "source has more rows than max_rows")
    except (csv.Error, UnicodeError) as exc:
        raise Refused("source_parse_error", "csv is not valid UTF-8 with well-formed quoting and records") from exc
    if header is None:
        raise Refused("source_parse_error", "csv has no header record")
    return header, count


def _check_csv_read(expected: list[str], names: list[str]) -> None:
    """DuckDB must have read exactly the header the scan saw (it only renames empty or repeated names)."""

    if len(names) != len(expected):
        raise Refused("source_parse_error", "csv columns read by the loader differ from the header record")
    trimmed = [cell.strip() for cell in expected]  # DuckDB trims surrounding blanks of header names
    for index, cell in enumerate(trimmed):
        if cell and trimmed.count(cell) == 1 and names[index] != cell:
            raise Refused("source_parse_error", "csv header read by the loader differs from the header record")


def _csv_function(job: dict[str, Any], with_types: bool) -> tuple[str, list[Any]]:
    # skip=0 and header=true pin the first record as the header; the sniffer may not skip lines.
    options = (
        "header=true, skip=0, delim=?, quote='\"', escape='\"', auto_detect=true, sample_size=-1, "
        "ignore_errors=false, strict_mode=true, max_line_size=1048576"
    )
    parameters: list[Any] = [job["source"], job.get("delimiter", ",")]
    overrides = job.get("types") or {}
    if with_types and overrides:
        options += ", types=?"
        parameters.append(dict(overrides))
    return f"read_csv(?, {options})", parameters


def _relation(job: dict[str, Any], with_types: bool) -> tuple[str, list[Any]]:
    if job["format"] == "csv":
        return _csv_function(job, with_types)
    return "read_parquet(?, hive_partitioning=false, union_by_name=false)", [job["source"]]


def _check_types(columns: list[tuple[str, str]], keep: list[int], overrides: dict[str, str]) -> list[str]:
    types: list[str] = []
    for index in keep:
        name, raw_type = columns[index]
        normalized = normalize_type(overrides.get(name) or raw_type)
        if normalized is None:
            raise Refused("unsupported_column_type", "a column has a type that cannot be imported; cast it in the source or set column_types")
        types.append(normalized)
    return types


def _plan(raw: list[tuple[str, str]], job: dict[str, Any]) -> tuple[list[int], list[str], list[str]]:
    names = [name for name, _type in raw]
    if len(names) > int(job["max_columns"]) + len(job.get("exclude") or []):
        raise Refused("too_many_columns", "source has more columns than max_columns")
    exclude = list(job.get("exclude") or [])
    unknown = [name for name in exclude if name not in names]
    if unknown:
        raise Refused("exclude_column_unknown", "exclude_columns names a column that the source does not have")
    overrides = job.get("types") or {}
    if any(name not in names for name in overrides):
        raise Refused("column_type_unknown", "column_types names a column that the source does not have")
    keep = [index for index, name in enumerate(names) if name not in set(exclude)]
    if not keep:
        raise Refused("no_columns", "every source column was excluded")
    if len(keep) > int(job["max_columns"]):
        raise Refused("too_many_columns", "source has more columns than max_columns")
    return keep, [names[index] for index in keep], safe_identifiers([names[index] for index in keep])


def load(job: dict[str, Any]) -> dict[str, Any]:
    import duckdb

    fmt = job["format"]
    asset = job["asset"]
    max_rows = int(job["max_rows"])
    # DuckDB probes <source>.wal while attaching. The staged copy has none; the
    # path is allowed only so that probe is not a permission error.
    extra = (job["source"] + ".wal",) if fmt == "duckdb" else ()
    connection = _open(job["db"], job["source"], extra_paths=extra)
    try:
        if fmt == "duckdb":
            connection.execute(f"ATTACH '{_sql_path(job['source'])}' AS src (READ_ONLY)")
            table = job["table"]
            found = connection.execute(
                "SELECT count(*) FROM duckdb_tables() WHERE database_name='src' AND schema_name='main' AND table_name=?",
                [table],
            ).fetchone()[0]
            if not found:
                raise Refused("source_table_missing", "the named base table is not in the DuckDB source")
            raw = connection.execute(
                "SELECT column_name, data_type FROM duckdb_columns() "
                "WHERE database_name='src' AND schema_name='main' AND table_name=? ORDER BY column_index",
                [table],
            ).fetchall()
            relation, parameters = f"src.main.{_quote(table)}", []
        else:
            csv_header: list[str] | None = None
            csv_records = 0
            if fmt == "csv":
                csv_header, csv_records = scan_csv(
                    job["source"],
                    job.get("delimiter", ","),
                    max_rows,
                    int(job["max_columns"]),
                    len(job.get("exclude") or []),
                )
            relation, parameters = _relation(job, with_types=False)
            described = connection.execute(f"DESCRIBE SELECT * FROM {relation}", parameters).fetchall()
            raw = [(row[0], row[1]) for row in described]
            if csv_header is not None:
                _check_csv_read(csv_header, [name for name, _type in raw])
            if job.get("types"):
                relation, parameters = _relation(job, with_types=True)
                described = connection.execute(f"DESCRIBE SELECT * FROM {relation}", parameters).fetchall()
                raw = [(row[0], row[1]) for row in described]
        keep, kept_names, identifiers = _plan(raw, job)
        types = _check_types(raw, keep, dict(job.get("types") or {}))
        definition = ", ".join(f"{_quote(identifier)} {type_name}" for identifier, type_name in zip(identifiers, types))
        connection.execute(f"CREATE TABLE {_quote(asset)}({definition})")
        projection = ", ".join(f"#{index + 1}" for index in keep)
        connection.execute(
            f"INSERT INTO {_quote(asset)} SELECT {projection} FROM {relation} LIMIT {max_rows + 1}",
            parameters,
        )
        count = int(connection.execute(f"SELECT count(*) FROM {_quote(asset)}").fetchone()[0])
        if count > max_rows:
            raise Refused("too_many_rows", "source has more rows than max_rows")
        if fmt == "csv" and count != csv_records:
            raise Refused("source_parse_error", "the number of rows loaded differs from the number of csv records")
        stored = connection.execute(
            "SELECT column_name, data_type FROM duckdb_columns() "
            "WHERE database_name=current_database() AND schema_name='main' AND table_name=? ORDER BY column_index",
            [asset],
        ).fetchall()
        connection.execute("CHECKPOINT")
        columns = [
            {
                "name": stored_name,
                "type": stored_type,
                "source_name": display_text(original),
                "renamed": original != stored_name,
            }
            for (stored_name, stored_type), original in zip(stored, kept_names)
        ]
        return {"ok": True, "row_count": count, "columns": columns, "excluded": len(raw) - len(keep)}
    except duckdb.Error:
        # Provider text can echo file content; it is dropped here by design.
        return {"ok": False, "code": "source_parse_error", "message": "the source could not be read as the declared format"}
    finally:
        connection.close()


def verify(job: dict[str, Any]) -> dict[str, Any]:
    import duckdb

    connection = _open(job["db"], None, read_only=True)
    try:
        catalog = connection.execute("SELECT current_database()").fetchone()[0]
        tables = [
            row[0]
            for row in connection.execute(
                "SELECT table_name FROM duckdb_tables() WHERE database_name=current_database() ORDER BY table_name"
            ).fetchall()
        ]
        extras = {
            "views": connection.execute(
                "SELECT count(*) FROM duckdb_views() WHERE database_name=current_database() AND NOT internal"
            ).fetchone()[0],
            "sequences": connection.execute(
                "SELECT count(*) FROM duckdb_sequences() WHERE database_name=current_database()"
            ).fetchone()[0],
            "schemas": sorted(
                row[0]
                for row in connection.execute(
                    "SELECT schema_name FROM duckdb_schemas() WHERE database_name=current_database() AND NOT internal"
                ).fetchall()
            ),
        }
        counts = {name: int(connection.execute(f"SELECT count(*) FROM {_quote(name)}").fetchone()[0]) for name in tables}
        return {"ok": True, "catalog": catalog, "tables": tables, "counts": counts, "extras": extras}
    except duckdb.Error:
        return {"ok": False, "code": "snapshot_unreadable", "message": "the staged snapshot could not be verified"}
    finally:
        connection.close()


def main() -> int:
    try:
        job = json.loads(sys.stdin.read(1_000_000))
        operation = job["op"]
        _apply_rlimits(int(job["timeout_s"]), int(job["max_file_bytes"]))
        if operation == "load":
            payload = load(job)
        elif operation == "verify":
            payload = verify(job)
        else:
            return _fail("worker_job_invalid", "unknown worker operation")
    except Refused as exc:
        return _fail(exc.code, exc.message)
    except (KeyError, ValueError, TypeError, json.JSONDecodeError):
        return _fail("worker_job_invalid", "worker job is malformed")
    _emit(payload)
    return 0


if __name__ == "__main__":
    sys.exit(main())
