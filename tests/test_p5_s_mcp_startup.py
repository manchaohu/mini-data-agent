"""P5-S S04, S05, S08, S09 (ChatGPT-frozen P5_S_SECURE_WORKSPACE_TEST_MATRIX.md).

The real stdio server runs in a fresh subprocess whose umask is 022, set by
the launcher before the server module is imported and before any thread
starts (the role of the operator's shell). Clients are the official MCP
Python SDK (``mcp==2.3.0``) or raw newline-delimited JSON-RPC.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

import pytest

pytest.importorskip("mcp")

from tests.p5_mcp_support import (  # noqa: E402
    EXPECTED,
    SEMANTIC_FILE,
    SYNTHETIC_SECRET,
    TOOL_NAMES,
    build_workspace,
    copy_workspace,
    server_env,
    structured,
    run_async,
)
from tests.p5_s_support import (  # noqa: E402
    COMMERCE_SEMANTIC,
    SRC,
    artifact,
    evidence_hashes_ok,
    install_private,
    make_insecure,
    mode_table,
    private_violations,
    run_cli,
    tree_state,
)

SEM = ("--semantic-config", SEMANTIC_FILE)
REL_ARGS = {
    "left_asset_id": "main.shipments",
    "left_column": "shipment_id",
    "right_asset_id": "main.shipment_adjustments",
    "right_column": "shipment_id",
}
# Shell role: set the umask, then exec the shipped entry point unchanged.
LAUNCHER = (
    "import os, sys; os.umask(int(sys.argv[1], 8)); "
    "from mini_data_agent.mcp_adapter.cli import main; sys.exit(main(sys.argv[2:]))"
)


def _env() -> dict[str, str]:
    return server_env({"PYTHONPATH": str(SRC)})


@asynccontextmanager
async def client_022(workspace: Path, *flags: str, log: Path) -> AsyncIterator[Any]:
    from mcp import Client, StdioServerParameters
    from mcp.client.stdio import stdio_client

    params = StdioServerParameters(
        command=sys.executable,
        args=["-c", LAUNCHER, "022", "--workspace", str(workspace), *flags],
        env=_env(),
        cwd=str(workspace.parent),
    )
    with open(log, "a", encoding="utf-8") as errlog:
        async with Client(stdio_client(params, errlog=errlog), read_timeout_seconds=120) as client:
            yield client


async def call(client: Any, name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    result = await client.call_tool(name, args or {})
    envelope = structured(result)
    assert result.is_error == (envelope["status"] in {"rejected", "run_error", "budget_exhausted"})
    return envelope


def raw_start_022(workspace: Path, *flags: str) -> subprocess.CompletedProcess[bytes]:
    initialize = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "p5s", "version": "0"}},
    }
    listing = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "data_agent_list_assets", "arguments": {}}}
    stdin = (json.dumps(initialize) + "\n" + json.dumps(listing) + "\n").encode("utf-8")
    return subprocess.run(
        [sys.executable, "-c", LAUNCHER, "022", "--workspace", str(workspace), *flags],
        input=stdin,
        capture_output=True,
        env=_env(),
        cwd=str(workspace.parent),
        timeout=60,
        check=False,
    )


@pytest.fixture()
def clean(tmp_path: Path) -> Path:
    parent = tmp_path / "public"
    workspace = build_workspace(parent, "clean")
    os.chmod(parent, 0o755)
    return workspace


def _assert_refusal(done: subprocess.CompletedProcess[bytes], workspace: Path, code: str) -> str:
    stderr = done.stderr.decode("utf-8")
    assert done.returncode == 2
    assert done.stdout == b""
    lines = stderr.splitlines()
    assert len(lines) == 1 and lines[0].startswith(f"mini-data-agent-mcp: startup refused: {code}: "), stderr
    assert "/" not in stderr and str(workspace) not in stderr and workspace.name not in stderr
    assert SYNTHETIC_SECRET not in stderr and "password" not in stderr.lower()
    return lines[0]


# --------------------------------------------------------------------- S04 / S09 (refused startup)


def test_s04_s09_insecure_existing_workspace_refused_before_any_call(clean: Path) -> None:
    make_insecure(clean, semantic=SEMANTIC_FILE)
    before = tree_state(clean)
    done = raw_start_022(clean, *SEM)
    line = _assert_refusal(done, clean, "workspace_insecure")
    assert "chmod 700 WORKSPACE" in line
    # Nothing was served, written, or chmod-ed.
    assert tree_state(clean) == before
    assert not (clean / "evidence").exists() and not (clean / "audit.jsonl").exists() and not (clean / "traces").exists()

    # The official SDK client cannot get past initialize.
    log = clean.parent / "s04-sdk.log"

    async def scenario() -> None:
        async with client_022(clean, *SEM, log=log) as client:
            await client.list_tools()

    with pytest.raises(BaseException):
        run_async(scenario)
    assert tree_state(clean) == before
    sdk_stderr = log.read_text(encoding="utf-8")
    assert "workspace_insecure" in sdk_stderr and "/" not in sdk_stderr.replace("\n", "")
    artifact("S04", {"verdict": "pass", "exit_code": done.returncode, "stdout_bytes": 0, "stderr": line})


def test_s09_each_refusal_code_is_stable_and_redacted(clean: Path, tmp_path: Path) -> None:
    seen = {}
    os.chmod(clean / "policy.json", 0o644)
    seen["workspace_insecure"] = _assert_refusal(raw_start_022(clean, *SEM), clean, "workspace_insecure")
    os.chmod(clean / "policy.json", 0o600)
    moved = tmp_path / "policy.json"
    os.replace(clean / "policy.json", moved)
    os.symlink(moved, clean / "policy.json")
    seen["symlink_escape"] = _assert_refusal(raw_start_022(clean, *SEM), clean, "symlink_escape")
    artifact("S09-refusals", {"verdict": "pass", "stderr": seen})


# --------------------------------------------------------------------- S05


async def _six_tools(client: Any, metric: tuple[str, str], asset: str, columns: list[str]) -> dict[str, Any]:
    tools = sorted(tool.name for tool in (await client.list_tools()).tools)
    assert tools == sorted(TOOL_NAMES)
    seen = {"list": await call(client, "data_agent_list_assets")}
    seen["describe"] = await call(client, "data_agent_describe_asset", {"asset_id": asset})
    seen["profile"] = await call(client, "data_agent_profile_asset", {"asset_id": asset, "columns": columns})
    seen["semantics"] = await call(client, "data_agent_get_semantics", {"metric_id": metric[0]})
    seen["metric"] = await call(client, "data_agent_compute_metric", {"metric_id": metric[0], "version": metric[1]})
    return seen


def test_s05_after_operator_migration_six_tools_work(clean: Path) -> None:
    make_insecure(clean, semantic=SEMANTIC_FILE)
    _assert_refusal(raw_start_022(clean, *SEM), clean, "workspace_insecure")
    # Documented migration, run by the operator exactly as written.
    migrated = subprocess.run(["sh", "-c", 'chmod 700 "$1" && chmod -R go-rwx "$1"', "sh", str(clean)], check=False)
    assert migrated.returncode == 0
    seen: dict[str, Any] = {}
    log = clean.parent / "s05.log"

    async def scenario() -> None:
        async with client_022(clean, *SEM, log=log) as client:
            seen.update(await _six_tools(client, ("net_delivered_freight", "1"), "main.shipments", ["shipment_id", "freight_minor", "state", "carrier_note"]))
            seen["relationship"] = await call(client, "data_agent_inspect_relationship", REL_ARGS)

    run_async(scenario)
    for key in ("list", "describe", "profile", "semantics", "relationship"):
        assert seen[key]["status"] == "completed", key
        assert seen[key]["certified"] is False
    metric = seen["metric"]
    assert metric["status"] == "completed" and metric["certified"] is True
    assert metric["result"]["value"] == EXPECTED["clean"]["metrics"]["net_delivered_freight@1"]["value"] == 10150
    assert all(item["status"] == "pass" for item in metric["result"]["rule_verdicts"])
    # Artifacts the server created under umask 022 are private.
    assert private_violations(clean) == [], private_violations(clean)
    assert evidence_hashes_ok(clean) > 0
    artifact("S05-migrated", {"verdict": "pass", "value": metric["result"]["value"], "modes": sorted(set(mode_table(clean).values()))})


@pytest.mark.parametrize(("dataset", "certified"), [("commerce", True), ("commerce-orphan-refund", False)])
def test_s05_new_cli_workspace_served_and_verifier_decides(tmp_path: Path, dataset: str, certified: bool) -> None:
    parent = tmp_path / "public"
    parent.mkdir()
    os.chmod(parent, 0o755)
    assert run_cli(["fixture", "--workspace", "ws", "--dataset", dataset], umask=0o022, cwd=parent).returncode == 0
    workspace = parent / "ws"
    install_private(COMMERCE_SEMANTIC, workspace / "semantic.json")
    seen: dict[str, Any] = {}

    async def scenario() -> None:
        async with client_022(workspace, "--semantic-config", "semantic.json", log=parent / "s05.log") as client:
            seen.update(await _six_tools(client, ("net_paid_sales", "1"), "main.sale_lines", ["line_id", "state", "amount_cents"]))

    run_async(scenario)
    for key in ("list", "describe", "profile", "semantics"):
        assert seen[key]["status"] == "completed", (key, seen[key])
    metric = seen["metric"]
    if certified:
        assert metric["status"] == "completed" and metric["certified"] is True and metric["result"]["value"] == 3150
    else:
        assert metric["status"] == "needs_verification" and metric["certified"] is False
        assert metric["claims"] == [] and metric["result"]["value"] is None
        assert any("metric_rule_failed" in item and "orphan_child" in item for item in metric["limitations"])
    assert private_violations(workspace) == [], private_violations(workspace)
    artifact(f"S05-cli-{dataset}", {"verdict": "pass", "metric_status": metric["status"], "certified": metric["certified"]})


# --------------------------------------------------------------------- S08 / S09 (live session)


def test_s08_successive_and_concurrent_sessions_stay_private(clean: Path, tmp_path: Path) -> None:
    import anyio

    from mini_data_agent.fixtures import workspace_lock

    target = copy_workspace(clean, tmp_path / "s08" / "ws")
    seen: dict[str, Any] = {}
    log = target.parent / "s08.log"

    async def first() -> None:
        async with client_022(target, *SEM, log=log) as client:
            seen["first"] = await call(client, "data_agent_list_assets")

    async def second() -> None:
        async with client_022(target, *SEM, log=log) as client:
            results: list[dict[str, Any]] = []

            async def one() -> None:
                results.append(await call(client, "data_agent_compute_metric", {"metric_id": "net_delivered_freight", "version": "1"}))

            async with anyio.create_task_group() as group:
                group.start_soon(one)
                group.start_soon(one)
            seen["concurrent"] = results
            with workspace_lock(target):
                seen["locked"] = await call(client, "data_agent_list_assets")
            seen["after_lock"] = await call(client, "data_agent_list_assets")

    run_async(first)
    run_async(second)
    assert seen["first"]["status"] == "completed"
    assert len(seen["concurrent"]) == 2
    for envelope in seen["concurrent"]:
        assert envelope["status"] == "completed" and envelope["certified"] is True and envelope["result"]["value"] == 10150
    assert seen["concurrent"][0]["task_id"] != seen["concurrent"][1]["task_id"]
    assert seen["locked"]["status"] == "run_error" and seen["locked"]["evidence_ids"] == []
    assert seen["after_lock"]["status"] == "completed"
    assert private_violations(target) == [], private_violations(target)
    assert evidence_hashes_ok(target) >= 4
    artifact("S08", {"verdict": "pass", "statuses": {k: (v["status"] if isinstance(v, dict) else [x["status"] for x in v]) for k, v in seen.items()}})


def test_s09_permission_change_mid_session_fails_closed(clean: Path, tmp_path: Path) -> None:
    target = copy_workspace(clean, tmp_path / "s09" / "ws")
    seen: dict[str, Any] = {}
    log = target.parent / "s09.log"

    async def scenario() -> None:
        async with client_022(target, *SEM, log=log) as client:
            seen["ok"] = await call(client, "data_agent_list_assets")
            os.chmod(target / "policy.json", 0o644)
            seen["loosened"] = await call(client, "data_agent_compute_metric", {"metric_id": "net_delivered_freight", "version": "1"})
            os.chmod(target / "policy.json", 0o600)
            seen["restored"] = await call(client, "data_agent_list_assets")

    run_async(scenario)
    assert seen["ok"]["status"] == "completed"
    loosened = seen["loosened"]
    assert loosened["status"] == "run_error" and loosened["certified"] is False
    assert loosened["evidence_ids"] == [] and not loosened.get("result") and loosened["claims"] == []
    assert loosened["limitations"] == ["binding_changed: workspace_insecure"]
    assert seen["restored"]["status"] == "completed"
    stderr = log.read_text(encoding="utf-8")
    assert str(target) not in stderr and SYNTHETIC_SECRET not in stderr
    artifact("S09-live", {"verdict": "pass", "loosened": {"status": loosened["status"], "limitations": loosened["limitations"]}})
