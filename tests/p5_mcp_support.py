"""P5 MCP test support: synthetic fixtures, independent oracle, SDK client, evidence log.

The fixture builder and oracle use only DuckDB and the JSON spec in
tests/fixtures/p5_mcp/. The oracle never calls the adapter, the gateway, or
the metric compiler. The client is the official MCP Python SDK.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import sysconfig
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_DIR = ROOT / "tests" / "fixtures" / "p5_mcp"
SPEC_PATH = FIXTURE_DIR / "fixture_spec.json"
EXPECTED_PATH = FIXTURE_DIR / "oracle_expected.json"
SPEC = json.loads(SPEC_PATH.read_text(encoding="utf-8"))
EXPECTED = json.loads(EXPECTED_PATH.read_text(encoding="utf-8"))
SEMANTIC_FILE = SPEC["semantic_config_file"]
HIDDEN_MARKER = "P5_HIDDEN_DECOY_MARKER_4c1f"
SYNTHETIC_SECRET_ENV = "MDA_P5_SYNTHETIC_API_KEY"
SYNTHETIC_SECRET = "p5-synthetic-credential-9b7e21"
TOOL_NAMES = (
    "data_agent_list_assets",
    "data_agent_describe_asset",
    "data_agent_profile_asset",
    "data_agent_inspect_relationship",
    "data_agent_get_semantics",
    "data_agent_compute_metric",
)
SEALED_FILES = ("fixture.duckdb", "manifest.json", "policy.json")


def sha256_path(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def spec_digest() -> str:
    return sha256_path(SPEC_PATH)


# ---------------------------------------------------------------- fixtures


def build_workspace(root: Path, variant: str) -> Path:
    """Write one sealed synthetic workspace. Test-side operator action."""

    import duckdb

    data = SPEC["workspaces"][variant]
    workspace = root / f"ws_{variant}"
    workspace.mkdir(parents=True, exist_ok=False)
    database = workspace / "fixture.duckdb"
    connection = duckdb.connect(str(database))
    try:
        for asset in SPEC["allowed_assets"]:
            _create(connection, asset["name"], asset["physical_columns"], data[asset["name"]])
        decoy = SPEC["hidden_decoy"]
        _create(connection, decoy["name"], decoy["physical_columns"], decoy["rows"])
        catalog = connection.execute("SELECT current_database()").fetchone()[0]
        connection.execute("CHECKPOINT")
    finally:
        connection.close()
    digest = sha256_path(database)
    manifest = {
        "schema_version": "0.1",
        "fixture_version": SPEC["spec_id"] + ":" + variant,
        "policy_version": "p1.0.0",
        "database_file": "fixture.duckdb",
        "catalog_name": catalog,
        "snapshot_sha256": digest,
        "snapshot_id": f"snap-{digest}",
        "scope_id": SPEC["scope_id"],
        "dataset": "p5_mcp_" + variant,
        "unauthorized_assets": [SPEC["hidden_decoy"]["name"]],
    }
    policy = {
        "schema_version": "0.1",
        "policy_version": "p1.0.0",
        "catalog_name": catalog,
        "default_schema": "main",
        "scopes": [
            {
                "scope_id": SPEC["scope_id"],
                "assets": [
                    {
                        "asset_id": f"main.{asset['name']}",
                        "catalog": catalog,
                        "schema": "main",
                        "name": asset["name"],
                        "columns": [
                            {"name": name, "type": type_name}
                            for name, type_name in asset["physical_columns"]
                            if name in asset["authorized_columns"]
                        ],
                    }
                    for asset in SPEC["allowed_assets"]
                ],
            }
        ],
    }
    _write_json(workspace / "manifest.json", manifest)
    _write_json(workspace / "policy.json", policy)
    if data["semantic_config"]:
        (workspace / SEMANTIC_FILE).write_text(json.dumps(semantic_document(), sort_keys=True) + "\n", encoding="utf-8")
    operator_secure(workspace)
    return workspace


def operator_secure(workspace: Path) -> None:
    """P5-S: the documented operator step, ``chmod 700 WS && chmod -R go-rwx WS``.

    This test-side builder writes files itself, so under the default umask 022
    they start group/other readable and the server would (correctly) refuse
    them. Bytes are unchanged; only mode bits are cleared.
    """

    for path in [workspace, *workspace.rglob("*")]:
        if path.is_symlink():
            continue
        os.chmod(path, path.stat().st_mode & 0o700)


def _create(connection: Any, name: str, columns: list[list[str]], rows: list[list[Any]]) -> None:
    connection.execute(f"CREATE TABLE {name}(" + ", ".join(f"{c} {t}" for c, t in columns) + ")")
    if rows:
        marks = ", ".join("?" for _ in columns)
        connection.executemany(f"INSERT INTO {name} VALUES ({marks})", [tuple(row) for row in rows])


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.write_text(json.dumps(payload, sort_keys=True, indent=2) + "\n", encoding="utf-8")


def semantic_document() -> dict[str, Any]:
    body = {
        "schema_version": "p3.semantic.1",
        "semantic_id": "p5_logistics",
        "version": "1",
        "scope_id": SPEC["scope_id"],
        "provenance": {"authority": "operator"},
        "entities": [
            {
                "entity_id": "shipment",
                "label": "Shipment",
                "asset_id": "main.shipments",
                "grain": "one shipment",
                "key_columns": ["shipment_id"],
                "status": "confirmed",
                "evidence_refs": [],
            },
            {
                "entity_id": "adjustment",
                "label": "Shipment adjustment",
                "asset_id": "main.shipment_adjustments",
                "grain": "one adjustment",
                "key_columns": ["adjustment_id"],
                "status": "confirmed",
                "evidence_refs": [],
            },
        ],
        "relationships": [
            {
                "relationship_id": "shipment_adjustment_rel",
                "left_entity": "shipment",
                "right_entity": "adjustment",
                "left_key": "shipment_id",
                "right_key": "shipment_id",
                "cardinality": "one_to_many",
                "null_policy": "reject",
                "orphan_policy": "reject",
                "status": "confirmed",
                "evidence_refs": [],
            }
        ],
        "measures": [
            {
                "measure_id": "delivered_freight_m",
                "entity_id": "shipment",
                "column": "freight_minor",
                "unit": "eur_minor",
                "aggregation": "sum",
                "null_policy": "reject",
                "filters": [{"column": "state", "op": "eq", "value": "delivered"}],
                "status": "confirmed",
            },
            {
                "measure_id": "settled_adjustment_m",
                "entity_id": "adjustment",
                "column": "adjustment_minor",
                "unit": "eur_minor",
                "aggregation": "sum",
                "null_policy": "reject",
                "filters": [{"column": "kind", "op": "eq", "value": "settled"}],
                "status": "confirmed",
            },
        ],
        "metrics": [
            {
                "metric_id": "delivered_freight",
                "version": "1",
                "label": "Delivered freight",
                "definition": "Sum of freight in minor units for delivered shipments.",
                "base_entity": "shipment",
                "measure_refs": ["delivered_freight_m"],
                "operation": "sum",
                "time_scope": "snapshot",
                "status": "confirmed",
                "provenance": {"authority": "operator"},
            },
            {
                "metric_id": "net_delivered_freight",
                "version": "1",
                "label": "Net delivered freight",
                "definition": "Delivered freight minus settled adjustments on delivered shipments.",
                "base_entity": "shipment",
                "measure_refs": ["delivered_freight_m", "settled_adjustment_m"],
                "operation": "difference",
                "relationship_ref": "shipment_adjustment_rel",
                "time_scope": "snapshot",
                "status": "confirmed",
                "provenance": {"authority": "operator"},
            },
        ],
    }
    # Same sealing rule as the confirmed-config format: sha256 of canonical body.
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    sealed = dict(body)
    sealed["canonical_hash"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return sealed


def sealed_digests(workspace: Path) -> dict[str, str | None]:
    names = list(SEALED_FILES) + [SEMANTIC_FILE]
    return {name: (sha256_path(workspace / name) if (workspace / name).exists() else None) for name in names}


# ------------------------------------------------------------------ oracle


class Oracle:
    """Independent read-only SQL over the fixture file."""

    def __init__(self, workspace: Path) -> None:
        self.database = workspace / "fixture.duckdb"

    def _one(self, sql: str) -> tuple[Any, ...]:
        import duckdb

        connection = duckdb.connect(str(self.database), read_only=True)
        try:
            return connection.execute(sql).fetchone()
        finally:
            connection.close()

    def assets(self) -> list[str]:
        return sorted(f"main.{asset['name']}" for asset in SPEC["allowed_assets"])

    def profile(self, table: str, columns: list[str]) -> dict[str, Any]:
        parts = ["COUNT(*)"]
        for column in columns:
            parts += [f"COUNT({column})", f"COUNT(DISTINCT {column})", f"MIN({column})", f"MAX({column})"]
        row = self._one(f"SELECT {', '.join(parts)} FROM {table}")
        out: dict[str, Any] = {"aggregate_row_count": row[0], "columns": {}}
        for index, column in enumerate(columns):
            base = 1 + index * 4
            out["columns"][column] = {
                "non_null": row[base],
                "distinct_count": row[base + 1],
                "min": row[base + 2],
                "max": row[base + 3],
            }
        return out

    def relationship(self) -> dict[str, Any]:
        s, a = "shipments", "shipment_adjustments"
        row = self._one(
            f"""
            SELECT
              (SELECT COUNT(*) FROM {s}),
              (SELECT COUNT(*) FROM {s} WHERE shipment_id IS NULL),
              (SELECT COUNT(DISTINCT shipment_id) FROM {s}),
              (SELECT COUNT(shipment_id) - COUNT(DISTINCT shipment_id) FROM {s}),
              (SELECT COUNT(*) FROM {a}),
              (SELECT COUNT(*) FROM {a} WHERE shipment_id IS NULL),
              (SELECT COUNT(DISTINCT shipment_id) FROM {a}),
              (SELECT COUNT(shipment_id) - COUNT(DISTINCT shipment_id) FROM {a}),
              (SELECT COUNT(DISTINCT shipment_id) FROM {a} WHERE shipment_id NOT IN (SELECT shipment_id FROM {s} WHERE shipment_id IS NOT NULL)),
              (SELECT COUNT(DISTINCT shipment_id) FROM {s} WHERE shipment_id NOT IN (SELECT shipment_id FROM {a} WHERE shipment_id IS NOT NULL)),
              (SELECT COUNT(DISTINCT shipment_id) FROM {s} WHERE shipment_id IN (SELECT shipment_id FROM {a})),
              (SELECT COUNT(*) - COUNT(DISTINCT shipment_id) FROM {a} WHERE shipment_id IN (SELECT shipment_id FROM {s})),
              (SELECT COUNT(*) - COUNT(DISTINCT shipment_id) FROM {s} WHERE shipment_id IN (SELECT shipment_id FROM {a}))
            """
        )
        keys = [
            "left_rows", "left_nulls", "left_distinct", "left_duplicate_extra",
            "right_rows", "right_nulls", "right_distinct", "right_duplicate_extra",
            "unmatched_right_keys", "unmatched_left_keys", "matched_keys",
            "matched_right_duplicate_extra", "matched_left_duplicate_extra",
        ]
        return dict(zip(keys, row))

    def delivered_freight(self) -> int:
        return int(self._one("SELECT COALESCE(SUM(freight_minor), 0) FROM shipments WHERE state = 'delivered'")[0])

    def settled_on_delivered(self) -> int:
        return int(
            self._one(
                "SELECT COALESCE(SUM(a.adjustment_minor), 0) FROM shipment_adjustments a "
                "WHERE a.kind = 'settled' AND a.shipment_id IN "
                "(SELECT shipment_id FROM shipments WHERE state = 'delivered')"
            )[0]
        )

    def net_delivered_freight(self) -> int:
        return self.delivered_freight() - self.settled_on_delivered()

    def orphan_settled_adjustments(self) -> int:
        return int(
            self._one(
                "SELECT COUNT(*) FROM shipment_adjustments WHERE kind = 'settled' "
                "AND shipment_id NOT IN (SELECT shipment_id FROM shipments WHERE shipment_id IS NOT NULL)"
            )[0]
        )


def as_int(value: Any) -> Any:
    """The worker may return integers as canonical text."""

    if isinstance(value, str) and value.lstrip("-").isdigit():
        return int(value)
    return value


# ------------------------------------------------------------------ client


def server_command(*, console_script: bool = False) -> tuple[str, list[str]]:
    if console_script:
        script = Path(sysconfig.get_path("scripts")) / "mini-data-agent-mcp"
        if script.exists():
            return str(script), []
    return sys.executable, ["-m", "mini_data_agent.mcp_adapter"]


def server_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {"PATH": os.environ.get("PATH", ""), "HOME": os.environ.get("HOME", "/tmp"), "LANG": "C.UTF-8"}
    env[SYNTHETIC_SECRET_ENV] = SYNTHETIC_SECRET
    env.update(extra or {})
    return env


@asynccontextmanager
async def mcp_client(
    workspace: Path,
    *flags: str,
    mode: str = "auto",
    errlog_path: Path | None = None,
    console_script: bool = False,
    env: dict[str, str] | None = None,
) -> AsyncIterator[Any]:
    from mcp import Client, StdioServerParameters
    from mcp.client.stdio import stdio_client

    command, prefix = server_command(console_script=console_script)
    params = StdioServerParameters(
        command=command,
        args=[*prefix, "--workspace", str(workspace), *flags],
        env=server_env(env),
        cwd=str(workspace.parent),
    )
    log_path = errlog_path or (workspace.parent / f"stderr-{time.time_ns()}.log")
    with open(log_path, "a", encoding="utf-8") as errlog:
        async with Client(stdio_client(params, errlog=errlog), mode=mode, read_timeout_seconds=120) as client:
            yield client


def structured(result: Any) -> dict[str, Any]:
    payload = result.structured_content
    assert isinstance(payload, dict), "tool result has no structuredContent"
    text = json.loads(result.content[0].text)
    assert text == payload, "text content and structuredContent differ"
    return payload


def run_async(coro_fn: Any, *args: Any) -> Any:
    import anyio

    return anyio.run(coro_fn, *args)


# -------------------------------------------------------------- raw stdio


def raw_session(workspace: Path, messages: list[dict[str, Any]], *flags: str, timeout: float = 60.0) -> tuple[list[str], str, int]:
    """Drive the server with raw newline-delimited JSON-RPC. Returns stdout lines, stderr, exit code."""

    command, prefix = server_command()
    process = subprocess.Popen(
        [command, *prefix, "--workspace", str(workspace), *flags],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=server_env(),
        cwd=str(workspace.parent),
    )
    assert process.stdin is not None and process.stdout is not None
    lines: list[str] = []
    # MDA-01-R m4: every wait is bounded by one overall deadline; a silent server fails, never hangs.
    deadline = time.monotonic() + timeout
    pending = b""
    descriptor = process.stdout.fileno()

    def next_line() -> str:
        nonlocal pending
        import select

        while b"\n" not in pending:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AssertionError("raw_session: no response before the deadline")
            ready, _w, _x = select.select([descriptor], [], [], min(remaining, 0.5))
            if ready:
                chunk = os.read(descriptor, 65536)
                if not chunk:
                    line, pending = pending, b""
                    return line.decode("utf-8")
                pending += chunk
        line, pending = pending.split(b"\n", 1)
        return line.decode("utf-8") + "\n"

    try:
        for message in messages:
            process.stdin.write((json.dumps(message) + "\n").encode("utf-8"))
            process.stdin.flush()
            if "id" in message:
                lines.append(next_line())
        process.stdin.close()
        while True:  # drain to EOF, bounded by the same deadline
            item = next_line()
            if not item:
                break
            if item.strip():
                lines.append(item if item.endswith("\n") else item + "\n")
        process.wait(timeout=max(1.0, deadline - time.monotonic()))
    finally:
        err_bytes = b""
        if process.poll() is None:
            process.kill()
            process.wait()
        try:
            err_bytes = process.stderr.read() if process.stderr else b""
        except OSError:
            pass
        stop_process(process)
    stderr = err_bytes.decode("utf-8")
    return lines, stderr, process.returncode


def read_json_lines_until(process: Any, wanted_id: int, timeout_s: float) -> tuple[list[dict[str, Any]], bool]:
    """Read newline-delimited JSON from ``process.stdout`` until a message with ``id == wanted_id``.

    MDA-01-R m4: the deadline is real. The read uses ``select`` on the pipe, so a server that goes
    silent cannot block the test: after ``timeout_s`` the function returns ``(lines, False)`` and the
    caller fails and cleans the process up. Returns ``(messages, found)``; stops at EOF as well.
    """

    import select

    descriptor = process.stdout.fileno()
    buffer = b""
    messages: list[dict[str, Any]] = []
    deadline = time.monotonic() + timeout_s
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return messages, False
        ready, _w, _x = select.select([descriptor], [], [], min(remaining, 0.5))
        if not ready:
            continue
        chunk = os.read(descriptor, 65536)
        if not chunk:
            return messages, any(item.get("id") == wanted_id for item in messages)
        buffer += chunk
        while b"\n" in buffer:
            line, buffer = buffer.split(b"\n", 1)
            if line.strip():
                messages.append(json.loads(line.decode("utf-8")))
        if any(item.get("id") == wanted_id for item in messages):
            return messages, True


def stop_process(process: Any) -> None:
    """Close stdin, then terminate and finally kill; always reaps. Safe to call twice."""

    try:
        if process.stdin and not process.stdin.closed:
            process.stdin.close()
    except OSError:
        pass
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except Exception:  # noqa: BLE001 - escalate
            process.kill()
            process.wait()
    for stream in (process.stdout, process.stderr):
        try:
            if stream:
                stream.close()
        except OSError:
            pass


# ------------------------------------------------------------ run evidence


def code_sha() -> str:
    if os.environ.get("P5_CODE_SHA"):
        return os.environ["P5_CODE_SHA"]
    try:
        out = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True, check=False)
        return out.stdout.strip() or "unknown"
    except OSError:
        return "unknown"


def versions() -> dict[str, str]:
    from importlib import metadata

    found = {"python": platform.python_version()}
    for name in ("mcp", "mcp-types", "duckdb", "sqlglot", "mini-data-agent", "anyio", "pydantic"):
        try:
            found[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            found[name] = "absent"
    return found


def artifact_dir() -> Path | None:
    value = os.environ.get("P5_ARTIFACT_DIR")
    if not value:
        return None
    path = Path(value)
    path.mkdir(parents=True, exist_ok=True)
    return path


def record_case(case_id: str, verdict: str, **fields: Any) -> None:
    """Persist structured per-case evidence (no raw secrets, no paths)."""

    target = artifact_dir()
    if target is None:
        return
    payload = {
        "case_id": case_id,
        "verdict": verdict,
        "fixture_spec_sha256": spec_digest(),
        "code_sha": code_sha(),
        "versions": versions(),
        "recorded_at_ns": time.time_ns(),
    }
    payload.update(fields)
    text = json.dumps(payload, sort_keys=True, indent=2, default=str)
    for forbidden in (SYNTHETIC_SECRET, HIDDEN_MARKER):
        assert forbidden not in text, "evidence log would contain a forbidden marker"
    (target / f"{case_id}.json").write_text(text + "\n", encoding="utf-8")


def call_summary(envelope: dict[str, Any]) -> dict[str, Any]:
    return {
        "tool": envelope.get("tool"),
        "status": envelope.get("status"),
        "task_id": envelope.get("task_id"),
        "evidence_ids": envelope.get("evidence_ids"),
        "call_ids": [item.get("call_id") for item in envelope.get("call_outcomes") or []],
        "trace_ref": envelope.get("trace_ref"),
        "startup_config_digest": (envelope.get("server") or {}).get("startup_config_digest"),
        "certified": envelope.get("certified"),
    }


def copy_workspace(source: Path, target: Path) -> Path:
    shutil.copytree(source, target)
    return target
