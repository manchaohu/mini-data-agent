"""Native dependency and configuration preflight.

Missing DuckDB or SQLGlot fails closed. Required connection settings are
applied and read back. A write and an external file read are attempted on a
temporary database and must be rejected by DuckDB itself.
"""

from __future__ import annotations

import os
import platform
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mini_data_agent import __version__

REQUIRED_SETTINGS: dict[str, Any] = {
    "enable_external_access": False,
    "autoinstall_known_extensions": False,
    "autoload_known_extensions": False,
    "allow_community_extensions": False,
    "allow_unsigned_extensions": False,
    "lock_configuration": True,
    "threads": 1,
}

RESIDUAL_RISKS: tuple[str, ...] = (
    "P1 is a local control plane with a short-lived worker subprocess. It is not a production sandbox: no seccomp, no container, and no multi-tenant IAM.",
    "Read-only mode and enable_external_access=false are native DuckDB controls and are checked separately from the SQL allowlist. This DuckDB build still allows system-catalog reads and table functions such as range(); those are rejected by the allowlist before execution.",
    "disabled_filesystems cannot be set through duckdb.connect() on the probed DuckDB 2.0.1 build, so it is not claimed as a control.",
    "The query deadline is DuckDB max_execution_time plus a process-group kill. The kill depends on the operating system delivering the signal.",
    "P1 requires Linux process-group signals and POSIX rlimits. Preflight fails on any other platform instead of reporting those controls as present.",
    "The worker sets RLIMIT_CPU to 10 seconds and RLIMIT_AS to 8 GiB. A 1 GiB address cap makes DuckDB 2.0.1 fail allocation on a tiny query, so it is not used. memory_limit is 256MB and max_temp_directory_size is 64MB; readback parses units and allows DuckDB's MB-to-MiB rounding. These limits do not replace deployment isolation.",
    "The P1 scope exposes every column of an allowed asset. Row-level and column-level security are not claimed.",
    "A completed stub run is a mechanism demonstration, not evidence of model intelligence.",
)


class PreflightError(Exception):
    def __init__(self, code: str, safe_message: str) -> None:
        super().__init__(safe_message)
        self.code = code
        self.safe_message = safe_message


@dataclass(frozen=True)
class PreflightReport:
    package_version: str
    python_version: str
    duckdb_version: str
    sqlglot_version: str
    platform: str
    settings: dict[str, Any]
    controls: dict[str, Any]
    residual_risks: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "package_version": self.package_version,
            "python_version": self.python_version,
            "duckdb_version": self.duckdb_version,
            "sqlglot_version": self.sqlglot_version,
            "platform": self.platform,
            "settings": self.settings,
            "controls": self.controls,
            "residual_risks": list(self.residual_risks),
        }


def native_config(query_timeout_ms: int) -> dict[str, str]:
    if type(query_timeout_ms) is not int or query_timeout_ms < 1:
        raise PreflightError("invalid_timeout", "query_timeout_ms must be a positive integer")
    return {
        "enable_external_access": "false",
        "autoinstall_known_extensions": "false",
        "autoload_known_extensions": "false",
        "allow_community_extensions": "false",
        "allow_unsigned_extensions": "false",
        "lock_configuration": "true",
        "memory_limit": "256MB",
        "max_temp_directory_size": "64MB",
        "threads": "1",
        "worker_threads": "1",
        "max_execution_time": str(query_timeout_ms),
    }


def _import_duckdb() -> Any:
    try:
        import duckdb
    except Exception as exc:
        raise PreflightError("duckdb_missing", "duckdb is not importable") from exc
    if duckdb is None or not hasattr(duckdb, "connect"):
        raise PreflightError("duckdb_missing", "duckdb is not importable")
    return duckdb


def _import_sqlglot() -> Any:
    try:
        import sqlglot
    except Exception as exc:
        raise PreflightError("sqlglot_missing", "sqlglot is not importable") from exc
    if sqlglot is None or not hasattr(sqlglot, "parse_one"):
        raise PreflightError("sqlglot_missing", "sqlglot is not importable")
    return sqlglot


_CAPACITY_UNITS = {
    "b": 1,
    "byte": 1,
    "bytes": 1,
    "kb": 1000,
    "mb": 1000**2,
    "gb": 1000**3,
    "tb": 1000**4,
    "kib": 1024,
    "mib": 1024**2,
    "gib": 1024**3,
    "tib": 1024**4,
}
_CAPACITY_TEXT = re.compile(r"([0-9]*\.?[0-9]+)([a-z]+)")
MEMORY_LIMIT = "256MB"
TEMP_DIRECTORY_LIMIT = "64MB"


def parse_capacity(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        raise PreflightError("setting_not_enforced", "capacity value is invalid")
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip().lower().replace(" ", "")
    if text.isdigit():
        return int(text)
    match = _CAPACITY_TEXT.fullmatch(text)
    if match is None or match.group(2) not in _CAPACITY_UNITS:
        raise PreflightError("setting_not_enforced", "capacity value is invalid")
    return int(float(match.group(1)) * _CAPACITY_UNITS[match.group(2)])


def capacity_within_configured(actual: Any, configured: str) -> bool:
    """True when readback is within DuckDB's MB-to-MiB display rounding."""

    try:
        observed = parse_capacity(actual)
        expected = parse_capacity(configured)
    except PreflightError:
        return False
    if expected < 1 or observed < 1:
        return False
    lower = int(expected * 0.90)
    upper = int(expected * 1.02)
    return lower <= observed <= upper


def _same_setting(actual: Any, expected: Any) -> bool:
    if isinstance(expected, bool):
        if isinstance(actual, bool):
            return actual is expected
        return str(actual).strip().lower() == str(expected).lower()
    return actual == expected or str(actual) == str(expected)


def _read_setting(connection: Any, name: str) -> Any:
    if not name.replace("_", "").isalnum():
        raise PreflightError("setting_unavailable", "required setting name is invalid")
    try:
        return connection.execute(f"SELECT current_setting('{name}')").fetchone()[0]
    except Exception as exc:
        raise PreflightError(
            "setting_unavailable",
            f"required setting {name} cannot be read",
        ) from exc


def assert_native_settings(connection: Any, *, query_timeout_ms: int) -> dict[str, Any]:
    observed: dict[str, Any] = {}
    for name, expected in REQUIRED_SETTINGS.items():
        actual = _read_setting(connection, name)
        if not _same_setting(actual, expected):
            raise PreflightError(
                "setting_not_enforced",
                f"required setting {name} is not enforced",
            )
        observed[name] = actual
    timeout_value = _read_setting(connection, "max_execution_time")
    if int(timeout_value) != query_timeout_ms:
        raise PreflightError(
            "setting_not_enforced",
            "max_execution_time is not enforced",
        )
    observed["max_execution_time"] = int(timeout_value)
    memory_value = _read_setting(connection, "memory_limit")
    if not capacity_within_configured(memory_value, MEMORY_LIMIT):
        raise PreflightError("setting_not_enforced", "memory_limit is not enforced")
    observed["memory_limit"] = str(memory_value)
    temp_value = _read_setting(connection, "max_temp_directory_size")
    if not capacity_within_configured(temp_value, TEMP_DIRECTORY_LIMIT):
        raise PreflightError("setting_not_enforced", "max_temp_directory_size is not enforced")
    observed["max_temp_directory_size"] = str(temp_value)
    worker_threads = _read_setting(connection, "worker_threads")
    if not _same_setting(worker_threads, 1):
        raise PreflightError("setting_not_enforced", "worker_threads is not enforced")
    observed["worker_threads"] = worker_threads
    return observed


def require_linux_worker_controls(system: str | None = None) -> None:
    """P1 process limits are Linux-only. Other platforms fail closed."""

    import signal

    host = platform.system() if system is None else system
    if host != "Linux" or not hasattr(os, "killpg") or not hasattr(signal, "SIGKILL"):
        raise PreflightError(
            "platform_unsupported",
            "P1 requires Linux process-group signals and POSIX rlimits",
        )
    try:
        import fcntl
        import resource
    except Exception as exc:
        raise PreflightError(
            "platform_unsupported",
            "P1 requires Linux process-group signals and POSIX rlimits",
        ) from exc
    if not hasattr(resource, "RLIMIT_AS") or not hasattr(resource, "RLIMIT_CPU"):
        raise PreflightError(
            "platform_unsupported",
            "P1 requires Linux process-group signals and POSIX rlimits",
        )
    if not hasattr(fcntl, "flock"):
        raise PreflightError(
            "platform_unsupported",
            "P1 requires Linux process-group signals and POSIX rlimits",
        )


def _resource_controls() -> dict[str, Any]:
    controls: dict[str, Any] = {
        "read_only_connection": True,
        "external_access_disabled": True,
        "extension_autoinstall_disabled": True,
        "extension_autoload_disabled": True,
        "configuration_locked": True,
        "subprocess_deadline": True,
        "rlimit_cpu": False,
        "rlimit_as": False,
    }
    try:
        import resource
    except Exception:
        controls["resource_module"] = False
        return controls
    controls["resource_module"] = True
    controls["rlimit_cpu"] = hasattr(resource, "RLIMIT_CPU")
    controls["rlimit_as"] = hasattr(resource, "RLIMIT_AS")
    return controls


def run_preflight(query_timeout_ms: int = 2000) -> PreflightReport:
    require_linux_worker_controls()
    duckdb = _import_duckdb()
    sqlglot = _import_sqlglot()
    try:
        parsed = sqlglot.parse_one("SELECT 1", read="duckdb")
    except Exception as exc:
        raise PreflightError("sqlglot_unusable", "sqlglot cannot parse DuckDB SQL") from exc
    if parsed is None:
        raise PreflightError("sqlglot_unusable", "sqlglot cannot parse DuckDB SQL")

    version = getattr(duckdb, "__version__", None)
    sqlglot_version = getattr(sqlglot, "__version__", None)
    if not isinstance(version, str) or not version:
        raise PreflightError("duckdb_missing", "duckdb version is unavailable")
    if not isinstance(sqlglot_version, str) or not sqlglot_version:
        raise PreflightError("sqlglot_missing", "sqlglot version is unavailable")

    with tempfile.TemporaryDirectory(prefix="mda-preflight-") as directory:
        database = Path(directory) / "preflight.duckdb"
        writer = duckdb.connect(str(database))
        try:
            writer.execute("CREATE TABLE probe(id INTEGER)")
            writer.execute("INSERT INTO probe VALUES (1)")
        finally:
            writer.close()
        connection = duckdb.connect(
            str(database),
            read_only=True,
            config=native_config(query_timeout_ms),
        )
        try:
            observed = assert_native_settings(
                connection, query_timeout_ms=query_timeout_ms
            )
            try:
                connection.execute("INSERT INTO probe VALUES (2)")
            except Exception:
                write_blocked = True
            else:
                write_blocked = False
            if not write_blocked:
                raise PreflightError(
                    "read_only_not_enforced",
                    "read-only connection accepted a write",
                )
            external = Path(directory) / "external.csv"
            external.write_text("a\n1\n", encoding="utf-8")
            try:
                connection.execute(f"SELECT * FROM read_csv('{external.as_posix()}')")
            except Exception:
                external_blocked = True
            else:
                external_blocked = False
            if not external_blocked:
                raise PreflightError(
                    "external_access_not_enforced",
                    "external file read was accepted",
                )
        finally:
            connection.close()

    controls = _resource_controls()
    controls["write_blocked"] = True
    controls["external_read_blocked"] = True
    controls["platform_linux"] = True
    controls["memory_limit_bytes"] = parse_capacity(observed["memory_limit"])
    controls["temp_directory_limit_bytes"] = parse_capacity(observed["max_temp_directory_size"])
    return PreflightReport(
        package_version=__version__,
        python_version=platform.python_version(),
        duckdb_version=version,
        sqlglot_version=sqlglot_version,
        platform=f"{platform.system().lower()}-{os.uname().machine}",
        settings=observed,
        controls=controls,
        residual_risks=RESIDUAL_RISKS,
    )
