"""Subprocess query worker.

The worker opens the operator database read-only, applies the native config
itself, and never accepts a setting that turns those controls off. Query text
that reaches this process is already allowlisted by the gateway. The native
controls are still enforced so a gateway defect does not become a write or a
file read.
"""

from __future__ import annotations

import json
import os
import sys
import time
from typing import Any

from mini_data_agent.contracts import CanonicalError, canonical_dumps, normalize, sha256_file
from mini_data_agent.evidence import OutputLimitError, fit_payload
from mini_data_agent.preflight import assert_native_settings, native_config


def _emit(payload: dict[str, Any]) -> None:
    sys.stdout.write(canonical_dumps(payload))


def _fail(code: str, exception_type: str) -> int:
    _emit(
        {
            "ok": False,
            "error_code": code,
            "safe_message": code,
            "exception_type": exception_type,
        }
    )
    return 0


def _apply_rlimits() -> dict[str, bool]:
    applied = {"rlimit_cpu": False, "rlimit_as": False}
    try:
        import resource
    except Exception:
        return applied
    if hasattr(resource, "RLIMIT_CPU"):
        resource.setrlimit(resource.RLIMIT_CPU, (10, 10))
        applied["rlimit_cpu"] = True
    if hasattr(resource, "RLIMIT_AS"):
        # DuckDB reserves a large virtual address space. 8 GiB bounds the
        # worker without tripping its allocator on a tiny query. The query
        # memory cap remains DuckDB memory_limit.
        address_cap = 8 * 1024 * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (address_cap, address_cap))
        applied["rlimit_as"] = True
        applied["rlimit_as_bytes"] = address_cap
    return applied


# MDA-02 D: fixed, parameterless statement prefixes for the SQL Advisor plan tool.
# The prefix is chosen from this table by the worker; query text never selects
# or extends it, and the text after it was already serialized by the SQL gate.
_SQL_MODE_PREFIX = {
    None: "",
    "describe": "DESCRIBE ",
    "explain": "EXPLAIN ",
    "analyze": "EXPLAIN ANALYZE ",
}


def _positive(value: Any) -> int | None:
    if type(value) is not int or value < 1:
        return None
    return value


def _snapshot_error() -> dict[str, Any]:
    return {
        "ok": False,
        "error_code": "snapshot_changed",
        "safe_message": "snapshot_changed",
        "exception_type": "SnapshotChanged",
    }


def execute_job(job: dict[str, Any]) -> dict[str, Any]:
    fault = job.get("operator_fault")
    if fault == "malformed_stdout":
        return {"__malformed__": True}
    if fault == "connector":
        return {
            "ok": False,
            "error_code": "connector_exception",
            "safe_message": "connector_exception",
            "exception_type": "OperatorFault",
        }
    if fault not in (None, "mutate_snapshot"):
        return {
            "ok": False,
            "error_code": "connector_exception",
            "safe_message": "connector_exception",
            "exception_type": "OperatorFault",
        }
    database_path = job.get("database_path")
    sql = job.get("sql")
    sql_mode = job.get("sql_mode")
    if sql_mode not in _SQL_MODE_PREFIX:
        return {
            "ok": False,
            "error_code": "connector_exception",
            "safe_message": "connector_exception",
            "exception_type": "InvalidJob",
        }
    max_rows = _positive(job.get("max_rows"))
    max_output_bytes = _positive(job.get("max_output_bytes"))
    query_timeout_ms = _positive(job.get("query_timeout_ms"))
    if (
        not isinstance(database_path, str)
        or not isinstance(sql, str)
        or max_rows is None
        or max_output_bytes is None
        or query_timeout_ms is None
    ):
        return {
            "ok": False,
            "error_code": "connector_exception",
            "safe_message": "connector_exception",
            "exception_type": "InvalidJob",
        }
    path = os.path.realpath(database_path)
    if os.path.islink(database_path) or not os.path.isfile(path):
        return {
            "ok": False,
            "error_code": "connector_exception",
            "safe_message": "connector_exception",
            "exception_type": "DatabasePath",
        }
    expected_snapshot = job.get("snapshot_sha256")
    if not isinstance(expected_snapshot, str) or sha256_file(path) != expected_snapshot:
        return _snapshot_error()
    limits = _apply_rlimits()
    import duckdb

    connection = duckdb.connect(path, read_only=True, config=native_config(query_timeout_ms))
    try:
        observed = assert_native_settings(connection, query_timeout_ms=query_timeout_ms)
        started = time.perf_counter()
        cursor = connection.execute(_SQL_MODE_PREFIX[sql_mode] + sql)
        description = cursor.description or []
        columns = [str(item[0]) for item in description]
        fetched = cursor.fetchmany(max_rows + 1)
        row_truncated = len(fetched) > max_rows
        limited = fetched[:max_rows]
        normalized_rows: list[list[Any]] = []
        for row in limited:
            normalized_rows.append([normalize(value) for value in row])
        elapsed_ms = round((time.perf_counter() - started) * 1000, 3)
        connection.close()
        connection = None
        if fault == "mutate_snapshot":
            _flip_last_byte(path)
        if sha256_file(path) != expected_snapshot:
            return _snapshot_error()
        fitted = fit_payload(
            {
                "columns": columns,
                "rows": normalized_rows,
                "returned_rows": len(normalized_rows),
                "truncated": row_truncated,
            },
            max_output_bytes,
            shrink_keys=("rows",),
        )
        return {
            "ok": True,
            "columns": fitted["columns"],
            "rows": fitted["rows"],
            "truncated": bool(fitted["truncated"]),
            "returned_rows": fitted["returned_rows"],
            "controls": {
                "read_only": True,
                "settings": {key: _json_setting(value) for key, value in observed.items()},
                "rlimits": limits,
                "duckdb_version": duckdb.__version__,
                "elapsed_ms": elapsed_ms,
                "sql_mode": sql_mode,
            },
        }
    except OutputLimitError:
        return {
            "ok": False,
            "error_code": "output_limit",
            "safe_message": "output_limit",
            "exception_type": "OutputLimitError",
        }
    except CanonicalError:
        raise
    except Exception as exc:
        name = type(exc).__name__
        if name == "InterruptException" or "maximum execution time" in str(exc).lower():
            return {
                "ok": False,
                "error_code": "query_timeout",
                "safe_message": "query_timeout",
                "exception_type": name,
            }
        return {
            "ok": False,
            "error_code": "connector_exception",
            "safe_message": "connector_exception",
            "exception_type": name,
        }
    finally:
        if connection is not None:
            connection.close()


def _flip_last_byte(path: str) -> None:
    data = bytearray(open(path, "rb").read())
    if not data:
        return
    data[-1] ^= 0xFF
    with open(path, "wb") as handle:
        handle.write(data)


def _json_setting(value: Any) -> Any:
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def main() -> int:
    try:
        raw = sys.stdin.buffer.read()
        job = json.loads(raw.decode("utf-8"))
        if not isinstance(job, dict):
            return _fail("connector_exception", "InvalidJob")
        if job.get("operator_fault") == "malformed_stdout":
            sys.stdout.write("NOT JSON")
            return 0
        if job.get("operator_fault") == "oversized_stdout":
            sys.stdout.write("x" * 200_000)
            return 0
        result = execute_job(job)
        if result.get("__malformed__"):
            sys.stdout.write("NOT JSON")
            return 0
        _emit(result)
        return 0
    except CanonicalError:
        return _fail("malformed_result", "CanonicalError")
    except Exception as exc:
        sys.stderr.write(type(exc).__name__ + "\n")
        return _fail("connector_exception", type(exc).__name__)


if __name__ == "__main__":
    sys.exit(main())
