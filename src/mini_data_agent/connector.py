"""Read-only DuckDB worker client.

The parent process enforces a deadline around the worker and kills the
process group when that deadline is missed. Native max_execution_time is set
inside the worker as well. Partial stdout from a killed worker is discarded.
"""

from __future__ import annotations

import json
import os
import re
import selectors
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mini_data_agent.contracts import CanonicalError, parse_json_strict

HARD_STDOUT_LIMIT = 2_000_000
# Fixed allowance for the worker JSON wrapper (status, settings, rlimits).
# It is not part of the tool-data byte budget.
TRANSPORT_ENVELOPE_BYTES = 16_384


class ConnectorError(Exception):
    def __init__(self, code: str, exception_type: str = "ConnectorError") -> None:
        super().__init__(code)
        self.code = code
        self.safe_message = code
        self.exception_type = exception_type


class QueryTimeout(ConnectorError):
    def __init__(self, pid: int | None) -> None:
        super().__init__("query_timeout", "QueryTimeout")
        self.pid = pid


class MalformedResult(ConnectorError):
    def __init__(self) -> None:
        super().__init__("malformed_result", "MalformedResult")


@dataclass(frozen=True)
class QueryData:
    columns: list[str]
    rows: list[list[Any]]
    truncated: bool
    returned_rows: int
    controls: dict[str, Any]


# Provider credentials belong to the parent model adapter. The query worker
# has no use for them, and a leaked child environment would put them next to
# untrusted query text. Matching is by variable name only.
_PROVIDER_ENV = re.compile(
    r"(API_KEY|API_TOKEN|APISECRET|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTHORIZATION)",
    re.IGNORECASE,
)


def worker_environment() -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if not _PROVIDER_ENV.search(key)
    }
    package_parent = str(Path(__file__).resolve().parents[1])
    previous = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = package_parent if not previous else package_parent + os.pathsep + previous
    return env


def _kill_group(process: subprocess.Popen[bytes]) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        return
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


def stdout_limit(max_output_bytes: int) -> int:
    if type(max_output_bytes) is not int or max_output_bytes < 1:
        return TRANSPORT_ENVELOPE_BYTES
    return min(HARD_STDOUT_LIMIT, max_output_bytes + TRANSPORT_ENVELOPE_BYTES)


def _read_bounded(process: subprocess.Popen[bytes], limit: int, timeout_s: float) -> bytes:
    assert process.stdout is not None
    selector = selectors.DefaultSelector()
    selector.register(process.stdout, selectors.EVENT_READ, "stdout")
    if process.stderr is not None:
        selector.register(process.stderr, selectors.EVENT_READ, "stderr")
    started = time.monotonic()
    chunks: list[bytes] = []
    total = 0
    stdout_eof = False
    try:
        while not stdout_eof:
            remaining = timeout_s - (time.monotonic() - started)
            if remaining <= 0:
                _kill_group(process)
                raise QueryTimeout(pid=process.pid)
            events = selector.select(timeout=remaining)
            if not events:
                _kill_group(process)
                raise QueryTimeout(pid=process.pid)
            for key, _mask in events:
                chunk = os.read(key.fd, 65536)
                if key.data == "stderr":
                    continue
                if not chunk:
                    stdout_eof = True
                    continue
                total += len(chunk)
                if total > limit:
                    _kill_group(process)
                    raise MalformedResult()
                chunks.append(chunk)
    finally:
        selector.close()
    return b"".join(chunks)


def interpret_worker_stdout(raw: bytes) -> QueryData:
    if len(raw) > HARD_STDOUT_LIMIT:
        raise MalformedResult()
    try:
        payload = parse_json_strict(raw.decode("utf-8"))
    except (CanonicalError, UnicodeError) as exc:
        raise MalformedResult() from exc
    if not isinstance(payload, dict) or payload.get("ok") is not True:
        code = payload.get("error_code") if isinstance(payload, dict) else None
        exception_type = payload.get("exception_type") if isinstance(payload, dict) else "Worker"
        if code == "query_timeout":
            raise QueryTimeout(pid=None)
        if code == "malformed_result":
            raise MalformedResult()
        if code in {"output_limit", "snapshot_changed"}:
            raise ConnectorError(code, exception_type if isinstance(exception_type, str) else code)
        raise ConnectorError(
            "connector_exception",
            exception_type if isinstance(exception_type, str) else "Worker",
        )
    columns = payload.get("columns")
    rows = payload.get("rows")
    truncated = payload.get("truncated")
    returned = payload.get("returned_rows")
    controls = payload.get("controls")
    if (
        not isinstance(columns, list)
        or not all(isinstance(column, str) for column in columns)
        or not isinstance(rows, list)
        or not isinstance(truncated, bool)
        or type(returned) is not int
        or returned != len(rows)
        or not isinstance(controls, dict)
    ):
        raise MalformedResult()
    normalized_rows: list[list[Any]] = []
    for row in rows:
        if not isinstance(row, list) or len(row) != len(columns):
            raise MalformedResult()
        normalized_rows.append(row)
    if "total_rows" in payload or "cardinality" in payload:
        raise MalformedResult()
    return QueryData(columns, normalized_rows, truncated, returned, controls)


class SubprocessConnector:
    def __init__(self, parent_grace_s: float = 1.5, parent_timeout_s: float | None = None) -> None:
        self.parent_grace_s = parent_grace_s
        self.parent_timeout_s = parent_timeout_s

    def execute(self, job: dict[str, Any]) -> QueryData:
        timeout_ms = job.get("query_timeout_ms")
        if type(timeout_ms) is not int or timeout_ms < 1:
            raise ConnectorError("connector_exception", "InvalidJob")
        parent_timeout = self.parent_timeout_s
        if parent_timeout is None:
            parent_timeout = (timeout_ms / 1000) + self.parent_grace_s
        process = subprocess.Popen(
            [sys.executable, "-m", "mini_data_agent.worker"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=worker_environment(),
            start_new_session=True,
            # P5-S: umask applies in the child only (set between fork and exec),
            # so any file DuckDB itself creates in the worker is owner-private.
            # The parent process umask is not touched.
            umask=0o077,
        )
        payload = json.dumps(job).encode("utf-8")
        assert process.stdin is not None
        try:
            process.stdin.write(payload)
            process.stdin.close()
            stdout = _read_bounded(
                process,
                stdout_limit(int(job.get("max_output_bytes") or 1)),
                parent_timeout,
            )
        except (QueryTimeout, MalformedResult):
            raise
        except Exception as exc:
            _kill_group(process)
            raise ConnectorError("connector_exception", type(exc).__name__) from exc
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            _kill_group(process)
            raise QueryTimeout(pid=process.pid)
        if process.returncode not in (0, None):
            raise ConnectorError("connector_exception", "WorkerExit")
        try:
            return interpret_worker_stdout(stdout)
        except QueryTimeout as exc:
            raise QueryTimeout(pid=process.pid) from exc
