import os
import subprocess
import sys
from pathlib import Path

import duckdb
import sqlglot

from mini_data_agent.contracts import Budget, CanonicalError, canonical_hash, normalize
from mini_data_agent.preflight import (
    PreflightError,
    assert_native_settings,
    capacity_within_configured,
    require_linux_worker_controls,
    run_preflight,
)

ROOT = Path(__file__).resolve().parents[1]


def test_preflight_records_native_versions():
    report = run_preflight()
    assert report.duckdb_version == duckdb.__version__
    assert report.sqlglot_version == sqlglot.__version__
    assert report.settings["enable_external_access"] is False
    assert report.settings["lock_configuration"] is True
    assert report.settings["threads"] == 1
    assert report.controls["write_blocked"] is True
    assert report.controls["external_read_blocked"] is True
    assert report.controls["rlimit_cpu"] is True
    assert report.controls["rlimit_as"] is True
    assert report.residual_risks


def test_missing_duckdb_fails_closed():
    _assert_missing_module("duckdb", "duckdb")


def test_missing_sqlglot_fails_closed():
    _assert_missing_module("sqlglot", "sqlglot")


def test_capacity_readback_rejects_a_looser_limit_and_a_missing_setting():
    assert capacity_within_configured("244.1 MiB", "256MB")
    assert capacity_within_configured("61.0 MiB", "64MB")
    assert not capacity_within_configured("999 MB", "256MB")
    assert not capacity_within_configured("1.2 GiB", "256MB")
    try:
        require_linux_worker_controls("Windows")
    except PreflightError as exc:
        assert exc.code == "platform_unsupported"
    else:
        raise AssertionError("non-Linux platform was accepted")

    class Stub:
        def __init__(self, values):
            self.values = values

        def execute(self, sql):
            name = sql.split("'")[1]
            if name not in self.values:
                raise RuntimeError(f"missing {name}")

            class Result:
                def fetchone(_self):
                    return (self.values[name],)

            return Result()

    good = {
        "enable_external_access": False,
        "autoinstall_known_extensions": False,
        "autoload_known_extensions": False,
        "allow_community_extensions": False,
        "allow_unsigned_extensions": False,
        "lock_configuration": True,
        "threads": 1,
        "max_execution_time": 2000,
        "memory_limit": "244.1 MiB",
        "max_temp_directory_size": "61.0 MiB",
        "worker_threads": 1,
    }
    loose = dict(good)
    loose["memory_limit"] = "999 MB"
    try:
        assert_native_settings(Stub(loose), query_timeout_ms=2000)
    except PreflightError as exc:
        assert exc.code == "setting_not_enforced"
    else:
        raise AssertionError("999 MB memory_limit was accepted")
    missing = dict(good)
    del missing["max_temp_directory_size"]
    try:
        assert_native_settings(Stub(missing), query_timeout_ms=2000)
    except PreflightError as exc:
        assert exc.code == "setting_unavailable"
    else:
        raise AssertionError("missing temp limit was accepted")
    busy_threads = dict(good)
    busy_threads["worker_threads"] = 4
    try:
        assert_native_settings(Stub(busy_threads), query_timeout_ms=2000)
    except PreflightError as exc:
        assert exc.code == "setting_not_enforced"
    else:
        raise AssertionError("worker_threads 4 was accepted")


def test_budget_rejects_booleans_and_unknown_fields():
    try:
        Budget.from_dict(
            {
                "max_calls": True,
                "max_rows": 1,
                "max_output_bytes": 1,
                "query_timeout_ms": 1,
                "max_steps": 1,
            }
        )
    except Exception as exc:
        assert exc.code == "malformed_arguments"
    else:
        raise AssertionError("boolean budget was accepted")
    try:
        Budget.from_dict(
            {
                "max_calls": 1,
                "max_rows": 1,
                "max_output_bytes": 1,
                "query_timeout_ms": 1,
                "max_steps": 1,
                "extra": 1,
            }
        )
    except Exception as exc:
        assert exc.code == "unknown_field"
    else:
        raise AssertionError("unknown budget field was accepted")


def test_canonical_json_orders_keys_and_rejects_nan():
    assert canonical_hash({"b": 1, "a": 2}) == canonical_hash({"a": 2, "b": 1})
    from decimal import Decimal
    from datetime import date

    assert normalize(Decimal("10.50")) == "10.50"
    assert normalize(date(2026, 11, 29)) == "2026-11-29"
    try:
        normalize(float("nan"))
    except CanonicalError:
        pass
    else:
        raise AssertionError("NaN was accepted")


def _assert_missing_module(module_name: str, needle: str) -> None:
    code = f"""
import sys
sys.modules[{module_name!r}] = None
from mini_data_agent.preflight import run_preflight
try:
    run_preflight()
except Exception as exc:
    print(exc.__class__.__name__)
    print(str(exc).lower())
    sys.exit(0)
sys.exit(1)
"""
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT / "src")
    completed = subprocess.run(
        [sys.executable, "-c", code],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert "PreflightError" in completed.stdout
    assert needle in completed.stdout
    assert completed.returncode != 0 or "skip" not in completed.stdout.lower()
