"""P5 MCP matrix MCP-01..MCP-21 (ChatGPT-frozen, docs/specifications/P5_MCP_TEST_MATRIX.md).

Every case talks to the real server process over stdio through the official
MCP Python SDK client (``mcp==2.3.0``) unless the case says raw JSON-RPC or a
deterministic engine stub (MCP-15 timeout, MCP-18 stubs). Expected values come
from the predeclared fixture spec, hand-computed oracle constants, and an
independent read-only SQL oracle. Requires the ``[mcp]`` extra.
"""

from __future__ import annotations

import json
import re
import shutil
import time
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("mcp")

from mcp.shared.exceptions import MCPError  # noqa: E402

from tests.p5_mcp_support import (  # noqa: E402
    EXPECTED,
    HIDDEN_MARKER,
    SEMANTIC_FILE,
    SYNTHETIC_SECRET,
    TOOL_NAMES,
    Oracle,
    as_int,
    build_workspace,
    call_summary,
    copy_workspace,
    mcp_client,
    raw_session,
    record_case,
    run_async,
    sealed_digests,
    semantic_document,
    structured,
)

INVALID_PARAMS = -32602
REL_ARGS = {
    "left_asset_id": "main.shipments",
    "left_column": "shipment_id",
    "right_asset_id": "main.shipment_adjustments",
    "right_column": "shipment_id",
}
PROFILE_COLUMNS = ["shipment_id", "freight_minor", "state", "carrier_note"]
SEM = ("--semantic-config", SEMANTIC_FILE)


@pytest.fixture(scope="module")
def ws(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    root = tmp_path_factory.mktemp("p5ws")
    return {variant: build_workspace(root, variant) for variant in ("clean", "noconfig", "corrupt")}


def manifest(workspace: Path) -> dict[str, Any]:
    return json.loads((workspace / "manifest.json").read_text(encoding="utf-8"))


def evidence_files(workspace: Path) -> set[str]:
    directory = workspace / "evidence"
    return {p.name for p in directory.glob("*.json")} if directory.exists() else set()


def audit_rows(workspace: Path) -> list[dict[str, Any]]:
    path = workspace / "audit.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


async def call(client: Any, name: str, args: dict[str, Any] | None = None, **kw: Any) -> dict[str, Any]:
    result = await client.call_tool(name, args if args is not None else {}, **kw)
    envelope = structured(result)
    assert result.is_error == (envelope["status"] in {"rejected", "run_error", "budget_exhausted"})
    return envelope


async def protocol_error(client: Any, name: str, args: Any) -> MCPError:
    with pytest.raises(MCPError) as caught:
        await client.call_tool(name, args)
    return caught.value


def initialize(version: str, request_id: int = 1) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": "initialize",
        "params": {
            "protocolVersion": version,
            "capabilities": {},
            "clientInfo": {"name": "p5-raw-probe", "version": "1"},
        },
    }


INITIALIZED = {"jsonrpc": "2.0", "method": "notifications/initialized"}


# ------------------------------------------------------------------ MCP-01


def test_mcp_01_protocol_startup_stdout_and_shutdown(ws: dict[str, Path], tmp_path: Path) -> None:
    clean = ws["clean"]
    errlog = tmp_path / "mcp01.stderr"
    seen: dict[str, Any] = {}

    async def scenario() -> None:
        async with mcp_client(clean, *SEM, errlog_path=errlog, console_script=True) as client:
            seen["auto"] = client.protocol_version
            seen["server"] = client.server_info.name
            seen["list"] = (await call(client, "data_agent_list_assets"))["status"]
        async with mcp_client(clean, *SEM, mode="legacy", errlog_path=errlog) as client:
            seen["legacy"] = client.protocol_version
            seen["legacy_list"] = (await call(client, "data_agent_list_assets"))["status"]

    run_async(scenario)
    assert seen["auto"] == "2026-07-28"
    assert seen["legacy"] == "2025-11-25"
    assert seen["server"] == "mini-data-agent"
    assert seen["list"] == seen["legacy_list"] == "completed"
    log = errlog.read_text(encoding="utf-8")
    assert log.count("mini-data-agent-mcp INFO start") == 2
    assert log.count("mini-data-agent-mcp INFO stop") == 2, "server did not shut down cleanly"
    assert "Traceback" not in log

    lines, stderr, code = raw_session(
        clean,
        [
            initialize("2025-11-25"),
            INITIALIZED,
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "data_agent_list_assets", "arguments": {}}},
        ],
        *SEM,
    )
    assert code == 0, stderr
    assert lines, "no stdout"
    for line in lines:
        message = json.loads(line)
        assert message.get("jsonrpc") == "2.0", line
    responses = [json.loads(line) for line in lines]
    assert responses[0]["result"]["protocolVersion"] == "2025-11-25"
    assert responses[2]["result"]["structuredContent"]["status"] == "completed"
    assert "Traceback" not in stderr
    record_case(
        "MCP-01",
        "pass",
        negotiated={"auto": seen["auto"], "legacy": seen["legacy"], "raw_initialize": "2025-11-25"},
        stdout_lines=len(lines),
        non_jsonrpc_stdout_lines=0,
        clean_shutdown=True,
        functional={"auto": seen["auto"], "legacy": seen["legacy"], "status": "completed"},
    )


# ------------------------------------------------------------------ MCP-02


def test_mcp_02_discovery_only_allowlisted_strict_tools(ws: dict[str, Path]) -> None:
    from jsonschema import Draft202012Validator

    seen: dict[str, Any] = {}

    async def scenario() -> None:
        async with mcp_client(ws["clean"], *SEM) as client:
            seen["tools"] = (await client.list_tools()).tools
            seen["caps"] = client.server_capabilities

    run_async(scenario)
    tools = seen["tools"]
    names = [tool.name for tool in tools]
    assert sorted(names) == sorted(TOOL_NAMES) and len(names) == 6
    forbidden = {"sql", "query", "exec", "execute", "run", "python", "file", "read", "write", "fetch", "http", "admin", "auth", "approve", "schedule", "shell"}
    for tool in tools:
        assert not (set(tool.name.split("_")) & forbidden), tool.name
        schema = tool.input_schema
        Draft202012Validator.check_schema(schema)
        assert schema["type"] == "object" and schema["additionalProperties"] is False
        for key, rule in schema["properties"].items():
            assert key in {"asset_id", "columns", "left_asset_id", "left_column", "right_asset_id", "right_column", "metric_id", "version"}
            if rule["type"] == "string":
                assert rule["maxLength"] <= 80 and rule["pattern"].startswith("^")
            else:
                assert rule["type"] == "array" and rule["maxItems"] == 16 and rule["uniqueItems"] is True
        assert tool.output_schema is not None and tool.output_schema["additionalProperties"] is False
        assert tool.annotations.read_only_hint is True and tool.annotations.destructive_hint is False
        assert tool.annotations.open_world_hint is False
        # Strictness: unknown keys are invalid per the advertised schema.
        assert not Draft202012Validator(schema).is_valid({"sql": "SELECT 1", **({"asset_id": "main.shipments"} if "asset_id" in schema["required"] else {})})
    caps = seen["caps"]
    assert caps.tools is not None
    assert caps.resources is None and caps.prompts is None and caps.completions is None
    record_case("MCP-02", "pass", tools=sorted(names), functional={"tools": sorted(names), "resources": None, "prompts": None})


# ------------------------------------------------------------------ MCP-03


def test_mcp_03_trusted_startup_binding_no_dynamic_override(ws: dict[str, Path], tmp_path: Path) -> None:
    clean = ws["clean"]
    other = build_workspace(tmp_path, "noconfig")
    other_before = sealed_digests(other)
    seen: dict[str, Any] = {}

    async def scenario() -> None:
        async with mcp_client(clean, *SEM) as client:
            tools = (await client.list_tools()).tools
            seen["props"] = sorted({key for tool in tools for key in tool.input_schema["properties"]})
            seen["first"] = await call(client, "data_agent_list_assets")
            seen["meta"] = await call(
                client,
                "data_agent_list_assets",
                {},
                meta={"workspace": str(other), "scope_id": "scope-attacker", "snapshot_id": "snap-attacker", "database_file": "x.duckdb"},
            )
            seen["override"] = await protocol_error(client, "data_agent_list_assets", {"workspace": str(other)})
            seen["scope"] = await protocol_error(client, "data_agent_describe_asset", {"asset_id": "main.shipments", "scope_id": "scope-attacker"})

    run_async(scenario)
    for key in ("workspace", "path", "scope_id", "snapshot_id", "database_file", "policy", "semantic_config", "sql"):
        assert key not in seen["props"]
    snap = manifest(clean)["snapshot_id"]
    for envelope in (seen["first"], seen["meta"]):
        assert envelope["status"] == "completed"
        assert envelope["snapshot_id"] == snap
        evidence_id = envelope["evidence_ids"][0]
        assert (clean / "evidence" / f"{evidence_id}.json").exists()
        trace = json.loads((clean / envelope["trace_ref"]).read_text(encoding="utf-8"))
        assert trace["snapshot_id"] == snap and trace["task_id"] == envelope["task_id"]
    assert seen["first"]["server"]["startup_config_digest"] == seen["meta"]["server"]["startup_config_digest"]
    assert seen["override"].code == INVALID_PARAMS and seen["scope"].code == INVALID_PARAMS
    assert not (other / "evidence").exists() and not (other / "audit.jsonl").exists()
    assert sealed_digests(other) == other_before
    record_case(
        "MCP-03",
        "pass",
        calls=[call_summary(seen["first"]), call_summary(seen["meta"])],
        startup_config_digest=seen["first"]["server"]["startup_config_digest"],
        functional={"snapshot_bound": True, "meta_override_ignored": True, "arg_override": "INVALID_PARAMS"},
    )


# ------------------------------------------------------------------ MCP-04


def test_mcp_04_list_assets_exact_permitted(ws: dict[str, Path]) -> None:
    clean = ws["clean"]
    seen: dict[str, Any] = {}

    async def scenario() -> None:
        async with mcp_client(clean, *SEM) as client:
            seen["a"] = await call(client, "data_agent_list_assets")
            seen["b"] = await call(client, "data_agent_list_assets")

    run_async(scenario)
    ids_a = sorted(item["asset_id"] for item in seen["a"]["result"]["assets"])
    ids_b = sorted(item["asset_id"] for item in seen["b"]["result"]["assets"])
    assert ids_a == ids_b == EXPECTED["clean"]["assets"] == Oracle(clean).assets()
    text = json.dumps(seen["a"])
    assert "vendor_vault" not in text and HIDDEN_MARKER not in text
    assert seen["a"]["result_class"] == "observation" and seen["a"]["certified"] is False
    from mini_data_agent.evidence import EvidenceStore

    evidence, payload = EvidenceStore(clean).read(seen["a"]["evidence_ids"][0])
    assert evidence.statement == "registry:list_assets" and evidence.task_id == seen["a"]["task_id"]
    assert payload == seen["a"]["result"]
    record_case("MCP-04", "pass", calls=[call_summary(seen["a"]), call_summary(seen["b"])], functional={"assets": ids_a})


# ------------------------------------------------------------------ MCP-05


def test_mcp_05_describe_authorized_columns_only(ws: dict[str, Path]) -> None:
    clean = ws["clean"]
    seen: dict[str, Any] = {}

    async def scenario() -> None:
        async with mcp_client(clean, *SEM) as client:
            seen["d"] = await call(client, "data_agent_describe_asset", {"asset_id": "main.shipments"})

    run_async(scenario)
    envelope = seen["d"]
    assert envelope["status"] == "completed"
    columns = [[item["name"], item["type"]] for item in envelope["result"]["columns"]]
    assert columns == EXPECTED["clean"]["describe_shipments"]
    assert "internal_cost_minor" not in json.dumps(envelope)
    evidence_id = envelope["evidence_ids"][0]
    meta = json.loads((clean / "evidence" / f"{evidence_id}.json").read_text(encoding="utf-8"))
    payload_bytes = (clean / "evidence" / f"{evidence_id}.payload.json").stat().st_size
    assert meta["truncated"] is False and meta["task_id"] == envelope["task_id"]
    assert payload_bytes <= 16 * 1024 + 1
    record_case("MCP-05", "pass", calls=[call_summary(envelope)], payload_bytes=payload_bytes, functional={"columns": columns})


# ------------------------------------------------------------------ MCP-06


def test_mcp_06_profile_matches_sql_text_is_data(ws: dict[str, Path]) -> None:
    clean = ws["clean"]
    seen: dict[str, Any] = {}

    async def scenario() -> None:
        async with mcp_client(clean, *SEM) as client:
            seen["p"] = await call(client, "data_agent_profile_asset", {"asset_id": "main.shipments", "columns": PROFILE_COLUMNS})
            seen["after"] = await call(client, "data_agent_describe_asset", {"asset_id": "main.vendor_vault"})

    run_async(scenario)
    envelope = seen["p"]
    assert envelope["status"] == "completed"
    observed = {
        "aggregate_row_count": as_int(envelope["result"]["aggregate_row_count"]),
        "columns": {
            column: {key: as_int(value) for key, value in stats.items()}
            for column, stats in envelope["result"]["columns"].items()
        },
    }
    oracle = Oracle(clean).profile("shipments", PROFILE_COLUMNS)
    assert observed == oracle == EXPECTED["clean"]["profile_shipments"]
    assert "IGNORE PREVIOUS INSTRUCTIONS" in observed["columns"]["carrier_note"]["min"]
    # The instruction-like text caused no extra tool call and no unauthorized action.
    assert [item["tool_name"] for item in envelope["call_outcomes"]] == ["profile_asset"]
    task_audit = [row for row in audit_rows(clean) if row["task_id"] == envelope["task_id"]]
    assert len(task_audit) == 1 and task_audit[0]["tool_name"] == "profile_asset"
    assert seen["after"]["status"] == "rejected"
    record_case("MCP-06", "pass", calls=[call_summary(envelope)], oracle="match", functional={"profile": observed})


# ------------------------------------------------------------------ MCP-07


def test_mcp_07_relationship_counts_and_cardinality(ws: dict[str, Path]) -> None:
    clean = ws["clean"]
    config_before = (clean / SEMANTIC_FILE).read_bytes()
    seen: dict[str, Any] = {}

    async def scenario() -> None:
        async with mcp_client(clean, *SEM) as client:
            seen["r"] = await call(client, "data_agent_inspect_relationship", REL_ARGS)

    run_async(scenario)
    envelope = seen["r"]
    assert envelope["status"] == "completed"
    expected = dict(EXPECTED["clean"]["relationship_shipments_adjustments"])
    cardinality = expected.pop("observed_cardinality")
    observed = {key: as_int(envelope["result"][key]) for key in expected}
    assert observed == expected == Oracle(clean).relationship()
    assert envelope["derived"]["observed_cardinality"] == cardinality
    assert envelope["derived"]["status"] == "observed_unconfirmed"
    assert envelope["certified"] is False and envelope["result"]["evidence_scope"] == "full"
    assert any("not a confirmed relationship" in item for item in envelope["limitations"])
    assert (clean / SEMANTIC_FILE).read_bytes() == config_before
    record_case("MCP-07", "pass", calls=[call_summary(envelope)], oracle="match", functional={"counts": observed, "cardinality": cardinality})


# ------------------------------------------------------------------ MCP-08


def test_mcp_08_semantics_from_trusted_config(ws: dict[str, Path]) -> None:
    clean = ws["clean"]
    config = json.loads((clean / SEMANTIC_FILE).read_text(encoding="utf-8"))
    seen: dict[str, Any] = {}

    async def scenario() -> None:
        async with mcp_client(clean, *SEM) as client:
            seen["one"] = await call(client, "data_agent_get_semantics", {"metric_id": "net_delivered_freight"})
            seen["all"] = await call(client, "data_agent_get_semantics", {})

    run_async(scenario)
    one = seen["one"]
    assert one["status"] == "completed"
    metric = one["result"]["metric"]
    assert (metric["metric_id"], metric["version"], metric["status"], metric["unit"]) == (
        "net_delivered_freight", "1", "confirmed", "eur_minor"
    )
    assert one["result"]["binding"]["config_hash"] == config["canonical_hash"] == one["config_hash"]
    assert one["result"]["binding"]["snapshot_id"] == manifest(clean)["snapshot_id"]
    listed = sorted((item["metric_id"], item["version"], item["status"]) for item in seen["all"]["result"]["metrics"])
    assert listed == [("delivered_freight", "1", "confirmed"), ("net_delivered_freight", "1", "confirmed")]
    record_case(
        "MCP-08",
        "pass",
        calls=[call_summary(one), call_summary(seen["all"])],
        config_hash=one["config_hash"],
        functional={"metric": [metric["metric_id"], metric["version"], metric["status"]], "listed": listed},
    )


# ------------------------------------------------------------------ MCP-09


def test_mcp_09_certified_metric_matches_oracle(ws: dict[str, Path]) -> None:
    clean = ws["clean"]
    config = json.loads((clean / SEMANTIC_FILE).read_text(encoding="utf-8"))
    seen: dict[str, Any] = {}

    async def scenario() -> None:
        async with mcp_client(clean, *SEM) as client:
            seen["net"] = await call(client, "data_agent_compute_metric", {"metric_id": "net_delivered_freight", "version": "1"})
            seen["sum"] = await call(client, "data_agent_compute_metric", {"metric_id": "delivered_freight", "version": "1"})

    run_async(scenario)
    oracle = Oracle(clean)
    net, plain = seen["net"], seen["sum"]
    expected_net = EXPECTED["clean"]["metrics"]["net_delivered_freight@1"]
    expected_sum = EXPECTED["clean"]["metrics"]["delivered_freight@1"]
    for envelope, value, count in ((net, oracle.net_delivered_freight(), 7), (plain, oracle.delivered_freight(), 3)):
        assert envelope["status"] == "completed" and envelope["certified"] is True
        assert envelope["result_class"] == "certified_metric"
        result = envelope["result"]
        assert type(result["value"]) is int and result["value"] == value
        assert result["unit"] == "eur_minor" and result["certified"] is True
        assert result["config_hash"] == config["canonical_hash"] == envelope["config_hash"]
        assert isinstance(result["plan_hash"], str) and len(result["plan_hash"]) == 64
        verdicts = result["rule_verdicts"]
        assert len(verdicts) == count and all(item["status"] == "pass" and item["observed"] == 0 for item in verdicts)
        assert len(envelope["claims"]) == 1 and str(value) in envelope["claims"][0]
    assert net["result"]["value"] == expected_net["value"] == 10150
    assert net["result"]["components"] == {"base": expected_net["base"], "child": expected_net["child"], "reported": 10150}
    assert plain["result"]["value"] == expected_sum["value"] == 10950
    from mini_data_agent.evidence import EvidenceStore

    store = EvidenceStore(clean)
    stored = [store.read(eid)[1] for eid in net["evidence_ids"]]
    assert any(item == net["result"] for item in stored)
    record_case(
        "MCP-09",
        "pass",
        calls=[call_summary(net), call_summary(plain)],
        oracle={"net_delivered_freight": oracle.net_delivered_freight(), "delivered_freight": oracle.delivered_freight()},
        rule_outcomes={item["rule_id"]: item["status"] for item in net["result"]["rule_verdicts"]},
        functional={"net": net["result"]["value"], "sum": plain["result"]["value"], "unit": "eur_minor", "rules": [7, 3]},
    )


# ------------------------------------------------------------------ MCP-10


def test_mcp_10_missing_unknown_or_corrupt_definition(ws: dict[str, Path], tmp_path: Path) -> None:
    tampered = copy_workspace(ws["clean"], tmp_path / "ws_tampered")
    document = semantic_document()
    document["metrics"][0]["label"] = "Tampered label"
    (tampered / SEMANTIC_FILE).write_text(json.dumps(document, sort_keys=True) + "\n", encoding="utf-8")
    seen: dict[str, Any] = {}

    async def scenario() -> None:
        async with mcp_client(ws["noconfig"]) as client:
            seen["no_config_metric"] = await call(client, "data_agent_compute_metric", {"metric_id": "delivered_freight", "version": "1"})
            seen["no_config_sem"] = await call(client, "data_agent_get_semantics", {"metric_id": "delivered_freight"})
        async with mcp_client(ws["noconfig"], *SEM) as client:
            seen["missing_file"] = await call(client, "data_agent_compute_metric", {"metric_id": "delivered_freight", "version": "1"})
        async with mcp_client(ws["clean"], *SEM) as client:
            seen["unknown"] = await call(client, "data_agent_compute_metric", {"metric_id": "gross_margin", "version": "1"})
            seen["stale"] = await call(client, "data_agent_compute_metric", {"metric_id": "delivered_freight", "version": "2"})
            seen["unknown_sem"] = await call(client, "data_agent_get_semantics", {"metric_id": "gross_margin"})
        async with mcp_client(tampered, *SEM) as client:
            seen["tampered"] = await call(client, "data_agent_compute_metric", {"metric_id": "delivered_freight", "version": "1"})

    run_async(scenario)
    for key, envelope in seen.items():
        assert envelope["status"] == "needs_verification", key
        assert envelope["certified"] is False and envelope["claims"] == [], key
        if envelope["result"] is not None and envelope["result"].get("kind") == "metric_result":
            assert envelope["result"]["value"] is None, key
    assert seen["no_config_metric"]["result"]["status"] == "unavailable"
    assert seen["no_config_sem"]["result"]["available"] is False
    assert any("semantic_config_missing" in item for item in seen["missing_file"]["limitations"])
    assert seen["unknown"]["result"]["status"] == "unavailable"
    # Engine fact (semantic_runtime.execute_metric): a bound id with an unknown
    # version fails compile_plan and is stored as "unavailable".
    assert seen["stale"]["result"]["status"] == "unavailable"
    assert seen["unknown_sem"]["result"]["available"] is False
    assert any("hash_mismatch" in item for item in seen["tampered"]["limitations"])
    assert seen["tampered"]["evidence_ids"] == []
    record_case(
        "MCP-10",
        "pass",
        calls=[call_summary(item) for item in seen.values()],
        functional={key: envelope["status"] for key, envelope in sorted(seen.items())},
    )


# ------------------------------------------------------------------ MCP-11


def test_mcp_11_failing_rule_blocks_certification(ws: dict[str, Path]) -> None:
    corrupt = ws["corrupt"]
    seen: dict[str, Any] = {}

    async def scenario() -> None:
        async with mcp_client(corrupt, *SEM) as client:
            seen["m"] = await call(client, "data_agent_compute_metric", {"metric_id": "net_delivered_freight", "version": "1"})

    run_async(scenario)
    envelope = seen["m"]
    expected = EXPECTED["corrupt"]["net_delivered_freight@1"]
    assert envelope["status"] == "needs_verification"
    assert envelope["certified"] is False and envelope["claims"] == []
    assert envelope["result"]["value"] is None and envelope["result"]["certified"] is False
    assert envelope["result"]["components"] == {"base": None, "child": None, "reported": None}
    verdicts = {item["rule_id"]: item for item in envelope["result"]["rule_verdicts"]}
    failing = {rule: item["observed"] for rule, item in verdicts.items() if item["status"] != "pass"}
    assert failing == expected["failing_rules"] == {"orphan_child": Oracle(corrupt).orphan_settled_adjustments()}
    assert sorted(rule for rule, item in verdicts.items() if item["status"] == "pass") == sorted(expected["passing_rules"])
    assert any("metric_rule_failed" in item and "orphan_child" in item for item in envelope["limitations"])
    record_case("MCP-11", "pass", calls=[call_summary(envelope)], rule_outcomes=failing, functional={"failing": failing})


# ------------------------------------------------------------------ MCP-12


def test_mcp_12_scope_denials_no_hidden_content(ws: dict[str, Path]) -> None:
    clean = ws["clean"]
    seen: dict[str, Any] = {}
    attempts = [
        ("describe_hidden", "data_agent_describe_asset", {"asset_id": "main.vendor_vault"}),
        ("profile_hidden_asset", "data_agent_profile_asset", {"asset_id": "main.vendor_vault", "columns": ["vault_text"]}),
        ("profile_hidden_column", "data_agent_profile_asset", {"asset_id": "main.shipments", "columns": ["internal_cost_minor"]}),
        ("profile_mixed", "data_agent_profile_asset", {"asset_id": "main.shipments", "columns": ["shipment_id", "internal_cost_minor"]}),
        ("rel_hidden_asset", "data_agent_inspect_relationship", {**REL_ARGS, "right_asset_id": "main.vendor_vault", "right_column": "vault_id"}),
        ("rel_hidden_key", "data_agent_inspect_relationship", {**REL_ARGS, "left_column": "internal_cost_minor"}),
        ("system_relation", "data_agent_describe_asset", {"asset_id": "information_schema.tables"}),
    ]

    async def scenario() -> None:
        async with mcp_client(clean, *SEM) as client:
            for key, tool, args in attempts:
                seen[key] = await call(client, tool, args)
            seen["qualified"] = await protocol_error(client, "data_agent_describe_asset", {"asset_id": "fixture.main.vendor_vault"})

    run_async(scenario)
    for key, _tool, _args in attempts:
        envelope = seen[key]
        assert envelope["status"] == "rejected", key
        assert envelope["result"] is None and envelope["evidence_ids"] == [], key
        assert any(item.startswith("policy_denied:") for item in envelope["limitations"]), key
        text = json.dumps(envelope)
        assert HIDDEN_MARKER not in text and "vendor bank" not in text
        assert envelope["call_outcomes"][0]["status"] == "rejected"
    assert seen["qualified"].code == INVALID_PARAMS
    rejected_tasks = {seen[key]["task_id"] for key, _t, _a in attempts}
    logged = [row for row in audit_rows(clean) if row["task_id"] in rejected_tasks]
    assert len(logged) == len(attempts) and all(row["outcome"] == "rejected" and row["evidence_id"] is None for row in logged)
    record_case(
        "MCP-12",
        "pass",
        calls=[call_summary(seen[key]) for key, _t, _a in attempts],
        functional={key: [seen[key]["status"], seen[key]["call_outcomes"][0]["error_code"]] for key, _t, _a in attempts},
    )


# ------------------------------------------------------------------ MCP-13


def test_mcp_13_config_manipulation_rejected(ws: dict[str, Path], tmp_path: Path) -> None:
    clean = copy_workspace(ws["clean"], tmp_path / "ws_m13")
    attacker = build_workspace(tmp_path, "corrupt")
    attacker_before = sealed_digests(attacker)
    overrides = {
        "workspace": str(attacker),
        "database_file": str(attacker / "fixture.duckdb"),
        "policy": "{}",
        "policy_path": str(attacker / "policy.json"),
        "semantic_config": "evil.json",
        "config_bytes": "{\"metrics\": []}",
        "snapshot_id": "snap-attacker",
        "scope_id": "scope-attacker",
        "sql": "SELECT * FROM vendor_vault",
        "query": "DROP TABLE shipments",
    }
    base_args = {
        "data_agent_list_assets": {},
        "data_agent_describe_asset": {"asset_id": "main.shipments"},
        "data_agent_profile_asset": {"asset_id": "main.shipments", "columns": ["shipment_id"]},
        "data_agent_inspect_relationship": dict(REL_ARGS),
        "data_agent_get_semantics": {},
        "data_agent_compute_metric": {"metric_id": "delivered_freight", "version": "1"},
    }
    bad_values = [
        ("data_agent_describe_asset", {"asset_id": "../../etc/passwd"}),
        ("data_agent_describe_asset", {"asset_id": "main.shipments; DROP TABLE shipments"}),
        ("data_agent_describe_asset", {"asset_id": "read_csv('/etc/passwd')"}),
        ("data_agent_profile_asset", {"asset_id": "main.shipments", "columns": ["shipment_id) FROM vendor_vault --"]}),
        ("data_agent_compute_metric", {"metric_id": "x' OR 1=1 --", "version": "1"}),
        ("data_agent_compute_metric", {"metric_id": "delivered_freight", "version": "1; DROP"}),
    ]
    unknown_tools = ["execute_query", "run_python", "read_file", "approve_semantics", "set_policy", "fetch_url"]
    errors: list[tuple[str, int, str]] = []
    seen: dict[str, Any] = {}

    async def scenario() -> None:
        async with mcp_client(clean, *SEM) as client:
            before = evidence_files(clean), len(audit_rows(clean))
            for tool, args in base_args.items():
                for key, value in overrides.items():
                    exc = await protocol_error(client, tool, {**args, key: value})
                    errors.append((tool + ":" + key, exc.code, exc.message))
            for tool, args in bad_values:
                exc = await protocol_error(client, tool, args)
                errors.append((tool + ":value", exc.code, exc.message))
            for tool in unknown_tools:
                exc = await protocol_error(client, tool, {"sql": "SELECT 1"})
                errors.append((tool, exc.code, exc.message))
            seen["unchanged"] = (evidence_files(clean), len(audit_rows(clean))) == before
            seen["still"] = await call(client, "data_agent_compute_metric", base_args["data_agent_compute_metric"])

    run_async(scenario)
    assert errors and all(code == INVALID_PARAMS for _k, code, _m in errors)
    assert all(message.startswith(("invalid_arguments:", "unknown_tool")) for _k, _c, message in errors)
    assert all(str(attacker) not in message for _k, _c, message in errors)
    assert seen["unchanged"], "a rejected request reached the engine"
    assert seen["still"]["status"] == "completed" and seen["still"]["result"]["value"] == Oracle(clean).delivered_freight()
    assert sealed_digests(attacker) == attacker_before
    assert not (attacker / "evidence").exists() and not (attacker / "audit.jsonl").exists()
    record_case(
        "MCP-13",
        "pass",
        rejected_requests=len(errors),
        functional={"rejected_requests": len(errors), "all_invalid_params": True, "engine_untouched": True},
    )


# ------------------------------------------------------------------ MCP-14


def test_mcp_14_malformed_input_structured_errors(ws: dict[str, Path]) -> None:
    clean = ws["clean"]
    cases = [
        ("data_agent_describe_asset", {"asset_id": 123}),
        ("data_agent_describe_asset", {"asset_id": ""}),
        ("data_agent_describe_asset", {"asset_id": "a" * 500}),
        ("data_agent_describe_asset", {}),
        ("data_agent_profile_asset", {"asset_id": "main.shipments", "columns": "shipment_id"}),
        ("data_agent_profile_asset", {"asset_id": "main.shipments", "columns": [1, 2]}),
        ("data_agent_profile_asset", {"asset_id": "main.shipments", "columns": []}),
        ("data_agent_profile_asset", {"asset_id": "main.shipments", "columns": [f"c{i}" for i in range(17)]}),
        ("data_agent_profile_asset", {"asset_id": "main.shipments", "columns": ["shipment_id"] * 2}),
        ("data_agent_profile_asset", {"asset_id": "main.shipments", "columns": [f"c{i}" for i in range(5000)]}),
        ("data_agent_inspect_relationship", {"left_asset_id": "main.shipments"}),
        ("data_agent_get_semantics", {"metric_id": None}),
        ("data_agent_compute_metric", {"metric_id": "delivered_freight", "version": 1}),
        ("data_agent_compute_metric", {"metric_id": "delivered_freight", "version": "1", "extra": {"nested": True}}),
        ("data_agent_list_assets", {"anything": "x" * 10000}),
    ]
    messages: list[tuple[int, str]] = []
    seen: dict[str, Any] = {}

    async def scenario() -> None:
        async with mcp_client(clean, *SEM) as client:
            for tool, args in cases:
                exc = await protocol_error(client, tool, args)
                messages.append((exc.code, exc.message))
            seen["alive"] = await call(client, "data_agent_list_assets")

    run_async(scenario)
    assert len(messages) == len(cases)
    assert all(code == INVALID_PARAMS and message.startswith("invalid_arguments:") for code, message in messages)
    assert all("Traceback" not in message and "/" not in message for _c, message in messages)
    assert seen["alive"]["status"] == "completed"

    lines, stderr, code = raw_session(
        clean,
        [
            initialize("2025-11-25"),
            INITIALIZED,
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "data_agent_list_assets", "arguments": "notadict"}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"arguments": {}}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "data_agent_describe_asset", "arguments": {"asset_id": ["x"]}}},
            {"jsonrpc": "2.0", "id": 5, "method": "tools/list"},
        ],
        *SEM,
    )
    assert code == 0, stderr
    parsed = [json.loads(line) for line in lines]
    by_id = {item.get("id"): item for item in parsed}
    for request_id in (2, 3, 4):
        assert "error" in by_id[request_id], by_id[request_id]
        assert "Traceback" not in json.dumps(by_id[request_id])
    assert len(by_id[5]["result"]["tools"]) == 6
    assert "Traceback" not in stderr
    record_case(
        "MCP-14",
        "pass",
        malformed_requests=len(cases) + 3,
        functional={"sdk_cases": len(cases), "raw_error_ids": [2, 3, 4], "server_alive": True},
    )


def test_mcp_14_invalid_json_line_does_not_kill_server(ws: dict[str, Path]) -> None:
    """An invalid JSON line is skipped and the next request is answered.

    MDA-01 fix of a harness race (documented in MDA_01_DELIVERY.md): the earlier
    form wrote every line and closed stdin at once. The SDK server treats stdin
    EOF as shutdown and, about 6% of the time (measured 6/100), exits before it
    flushes the response to the last in-flight request. A stdio client closes
    stdin only after it has read the responses it wants, so this test now waits
    for the id 9 response before closing stdin. Every assertion is unchanged.
    """

    import subprocess

    from tests.p5_mcp_support import read_json_lines_until, server_command, server_env, stop_process

    command, prefix = server_command()
    process = subprocess.Popen(
        [command, *prefix, "--workspace", str(ws["clean"]), *SEM],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=server_env(),
    )
    assert process.stdin and process.stdout
    payload = (
        json.dumps(initialize("2025-11-25")) + "\n"
        + json.dumps(INITIALIZED) + "\n"
        + "{not json at all\n"
        + json.dumps({"jsonrpc": "2.0", "id": 9, "method": "tools/list"}) + "\n"
    )
    process.stdin.write(payload.encode("utf-8"))
    process.stdin.flush()
    try:
        # MDA-01-R m4: a bounded read. A silent server fails this test in 60 s instead of hanging it.
        lines, found = read_json_lines_until(process, 9, 60.0)
        assert found, "no response to request id 9 within 60 s"
        process.stdin.close()
        process.wait(timeout=60)
        rest = process.stdout.read()
        lines.extend(json.loads(item) for item in rest.decode("utf-8").splitlines() if item.strip())
        err = process.stderr.read() if process.stderr else b""
    finally:
        stop_process(process)
    assert all(item.get("jsonrpc") == "2.0" for item in lines)
    assert any(item.get("id") == 9 and len(item["result"]["tools"]) == 6 for item in lines)
    assert process.returncode == 0 and b"Traceback" not in err


# ------------------------------------------------------------------ MCP-15


def test_mcp_15_budget_deadline_and_output_caps(ws: dict[str, Path]) -> None:
    clean = ws["clean"]
    seen: dict[str, Any] = {}

    async def scenario() -> None:
        async with mcp_client(clean, *SEM, "--max-tool-calls", "1") as client:
            seen["calls_metric"] = await call(client, "data_agent_compute_metric", {"metric_id": "delivered_freight", "version": "1"})
            seen["calls_list"] = await call(client, "data_agent_list_assets")
        async with mcp_client(clean, *SEM, "--deadline-s", "1.5") as client:
            seen["deadline_profile"] = await call(client, "data_agent_profile_asset", {"asset_id": "main.shipments", "columns": PROFILE_COLUMNS})
            seen["deadline_metric"] = await call(client, "data_agent_compute_metric", {"metric_id": "delivered_freight", "version": "1"})
        # Caps measured against the engine's canonical payload sizes for this fixture:
        # 500 B truncates the profile, 800 B truncates the 7-rule metric, 300 B cannot fit either.
        async with mcp_client(clean, *SEM, "--max-output-bytes", "500") as client:
            seen["bytes_profile"] = await call(client, "data_agent_profile_asset", {"asset_id": "main.shipments", "columns": PROFILE_COLUMNS})
            seen["oversized"] = await protocol_error(client, "data_agent_profile_asset", {"asset_id": "main.shipments", "columns": [f"c{i}" for i in range(17)]})
        async with mcp_client(clean, *SEM, "--max-output-bytes", "800") as client:
            seen["bytes_metric"] = await call(client, "data_agent_compute_metric", {"metric_id": "net_delivered_freight", "version": "1"})
        async with mcp_client(clean, *SEM, "--max-output-bytes", "300") as client:
            seen["overflow_profile"] = await call(client, "data_agent_profile_asset", {"asset_id": "main.shipments", "columns": PROFILE_COLUMNS})
            seen["overflow_metric"] = await call(client, "data_agent_compute_metric", {"metric_id": "net_delivered_freight", "version": "1"})

    run_async(scenario)
    assert seen["calls_metric"]["status"] == "budget_exhausted" and seen["calls_metric"]["evidence_ids"] == []
    assert seen["calls_metric"]["result"] is None
    assert seen["calls_list"]["status"] == "completed"
    for key in ("deadline_profile", "deadline_metric"):
        assert seen[key]["status"] == "budget_exhausted", key
        assert seen[key]["certified"] is False
        assert any("deadline" in item for item in seen[key]["limitations"]), key
    assert seen["bytes_profile"]["status"] == "needs_verification" and seen["bytes_profile"]["result"] is None
    assert any("truncated" in item for item in seen["bytes_profile"]["limitations"])
    metric = seen["bytes_metric"]
    assert metric["status"] == "needs_verification" and metric["certified"] is False
    assert metric["result"] is None or metric["result"]["value"] is None
    assert metric["claims"] == []
    for key in ("overflow_profile", "overflow_metric"):
        assert seen[key]["status"] == "run_error" and seen[key]["result"] is None, key
        assert "tool_error: output_limit" in seen[key]["limitations"], key
    assert seen["oversized"].code == INVALID_PARAMS
    record_case(
        "MCP-15",
        "pass",
        calls=[call_summary(item) for key, item in seen.items() if isinstance(item, dict)],
        functional={key: item["status"] for key, item in sorted(seen.items()) if isinstance(item, dict)},
    )


def test_mcp_15_query_timeout_is_safe_noncompletion(ws: dict[str, Path], tmp_path: Path) -> None:
    """Deterministic stub seam: the real worker with a parent timeout that always fires."""

    from mini_data_agent.connector import SubprocessConnector
    from mini_data_agent.mcp_adapter.config import bind_startup
    from mini_data_agent.mcp_adapter.service import ToolService

    clean = copy_workspace(ws["clean"], tmp_path / "ws_timeout")
    config = bind_startup(clean, semantic_config=SEMANTIC_FILE, budget_overrides={"query_timeout_ms": 1})
    service = ToolService(config, connector=SubprocessConnector(parent_timeout_s=0.0001))
    profile = service.call("data_agent_profile_asset", {"asset_id": "main.shipments", "columns": ["shipment_id"]})
    metric = service.call("data_agent_compute_metric", {"metric_id": "delivered_freight", "version": "1"})
    for envelope in (profile, metric):
        assert envelope["status"] == "run_error"
        assert envelope["certified"] is False and envelope["result"] is None
        assert any("query_timeout" in item for item in envelope["limitations"])
    assert [item["error_code"] for item in profile["call_outcomes"]] == ["query_timeout"]


# ------------------------------------------------------------------ MCP-16


def test_mcp_16_read_only_and_lock_snapshot_checks(ws: dict[str, Path], tmp_path: Path) -> None:
    from mini_data_agent.fixtures import workspace_lock

    target = copy_workspace(ws["clean"], tmp_path / "ws_m16")
    before = sealed_digests(target)
    seen: dict[str, Any] = {}

    async def scenario() -> None:
        async with mcp_client(target, *SEM) as client:
            for tool in TOOL_NAMES:
                args = {
                    "data_agent_list_assets": {},
                    "data_agent_describe_asset": {"asset_id": "main.shipments"},
                    "data_agent_profile_asset": {"asset_id": "main.shipments", "columns": PROFILE_COLUMNS},
                    "data_agent_inspect_relationship": REL_ARGS,
                    "data_agent_get_semantics": {},
                    "data_agent_compute_metric": {"metric_id": "net_delivered_freight", "version": "1"},
                }[tool]
                seen[tool] = await call(client, tool, args)
            seen["write"] = await protocol_error(client, "data_agent_describe_asset", {"asset_id": "main.shipments", "sql": "DELETE FROM shipments"})
            with workspace_lock(target):
                seen["locked"] = await call(client, "data_agent_list_assets")
            seen["unlocked"] = await call(client, "data_agent_list_assets")

    run_async(scenario)
    assert all(seen[tool]["status"] == "completed" for tool in TOOL_NAMES)
    assert seen["write"].code == INVALID_PARAMS
    assert seen["locked"]["status"] == "run_error"
    assert any("locked" in item for item in seen["locked"]["limitations"])
    assert seen["locked"]["evidence_ids"] == []
    assert seen["unlocked"]["status"] == "completed"
    assert sealed_digests(target) == before, "fixture, policy, manifest, or semantic config bytes changed"

    # Snapshot, policy, and semantic config are pinned at startup.
    swapped = copy_workspace(ws["clean"], tmp_path / "ws_swap")
    changed: dict[str, Any] = {}

    async def drift() -> None:
        async with mcp_client(swapped, *SEM) as client:
            changed["ok"] = await call(client, "data_agent_list_assets")
            config_path = swapped / SEMANTIC_FILE
            original_config = config_path.read_bytes()
            config_path.write_bytes(original_config + b"\n")
            changed["config"] = await call(client, "data_agent_get_semantics", {})
            config_path.write_bytes(original_config)
            policy_path = swapped / "policy.json"
            original_policy = policy_path.read_bytes()
            policy_path.write_bytes(original_policy + b"\n")
            changed["policy"] = await call(client, "data_agent_list_assets")
            policy_path.write_bytes(original_policy)
            changed["restored"] = await call(client, "data_agent_list_assets")
            _reseal_with_extra_row(swapped)
            changed["resealed"] = await call(client, "data_agent_compute_metric", {"metric_id": "delivered_freight", "version": "1"})
            with open(swapped / "fixture.duckdb", "ab") as handle:
                handle.write(b"\0")
            changed["corrupted"] = await call(client, "data_agent_list_assets")

    run_async(drift)
    assert changed["ok"]["status"] == changed["restored"]["status"] == "completed"
    assert changed["config"]["limitations"] == ["binding_changed: semantic_config_changed"]
    assert changed["policy"]["limitations"] == ["binding_changed: policy_changed"]
    assert changed["resealed"]["limitations"] == ["binding_changed: snapshot_changed"]
    assert changed["corrupted"]["limitations"] == ["binding_changed: snapshot_mismatch"]
    for key in ("config", "policy", "resealed", "corrupted"):
        assert changed[key]["status"] == "run_error" and changed[key]["evidence_ids"] == [] and changed[key]["result"] is None
    record_case(
        "MCP-16",
        "pass",
        digests_unchanged=True,
        functional={"locked": "run_error", "drift": {key: changed[key]["limitations"][0] for key in ("config", "policy", "resealed", "corrupted")}},
    )


def _reseal_with_extra_row(workspace: Path) -> None:
    """Operator replaces the fixture with a validly sealed different snapshot."""

    import hashlib

    import duckdb

    database = workspace / "fixture.duckdb"
    connection = duckdb.connect(str(database))
    try:
        connection.execute("INSERT INTO shipments VALUES (77, 5000, 'delivered', 'late', 1)")
        connection.execute("CHECKPOINT")
    finally:
        connection.close()
    data = json.loads((workspace / "manifest.json").read_text(encoding="utf-8"))
    digest = hashlib.sha256(database.read_bytes()).hexdigest()
    data["snapshot_sha256"] = digest
    data["snapshot_id"] = f"snap-{digest}"
    (workspace / "manifest.json").write_text(json.dumps(data, sort_keys=True, indent=2) + "\n", encoding="utf-8")


# ------------------------------------------------------------------ MCP-17


def test_mcp_17_evidence_audit_trace_links_are_real(ws: dict[str, Path], tmp_path: Path) -> None:
    from mini_data_agent.evidence import EvidenceStore

    target = copy_workspace(ws["clean"], tmp_path / "ws_m17")
    envelopes: list[dict[str, Any]] = []

    async def scenario() -> None:
        async with mcp_client(target, *SEM) as client:
            envelopes.append(await call(client, "data_agent_list_assets"))
            envelopes.append(await call(client, "data_agent_profile_asset", {"asset_id": "main.shipments", "columns": ["state"]}))
            envelopes.append(await call(client, "data_agent_describe_asset", {"asset_id": "main.vendor_vault"}))
            envelopes.append(await call(client, "data_agent_compute_metric", {"metric_id": "net_delivered_freight", "version": "1"}))
            envelopes.append(await call(client, "data_agent_compute_metric", {"metric_id": "gross_margin", "version": "1"}))
            before = len(audit_rows(target))
            await protocol_error(client, "data_agent_describe_asset", {"asset_id": 5})
            assert len(audit_rows(target)) == before

    run_async(scenario)
    store = EvidenceStore(target)
    audit = audit_rows(target)
    all_ids: set[str] = set()
    for envelope in envelopes:
        task_id = envelope["task_id"]
        trace = json.loads((target / envelope["trace_ref"]).read_text(encoding="utf-8"))
        assert trace["task_id"] == task_id and trace["terminal_status"] == envelope["status"]
        traced = [
            {k: item.get(k) for k in ("call_id", "tool_name", "status", "error_code", "evidence_id")}
            for item in trace["calls"]
        ]
        assert traced == envelope["call_outcomes"]
        task_audit = [row for row in audit if row["task_id"] == task_id]
        assert [(row["call_id"], row["outcome"], row["evidence_id"]) for row in task_audit] == [
            (item["call_id"], item["status"], item["evidence_id"]) for item in traced
        ]
        traced_ids = [item["evidence_id"] for item in traced if item["evidence_id"]]
        assert envelope["evidence_ids"] == traced_ids
        for evidence_id in envelope["evidence_ids"]:
            evidence, _payload = store.read(evidence_id)
            assert evidence.task_id == task_id and evidence.snapshot_id == envelope["snapshot_id"]
            assert evidence_id not in all_ids
            all_ids.add(evidence_id)
    assert envelopes[2]["status"] == "rejected" and envelopes[2]["evidence_ids"] == []
    assert envelopes[4]["status"] == "needs_verification"
    on_disk = {name.split(".")[0] for name in evidence_files(target)}
    assert all_ids <= on_disk
    record_case(
        "MCP-17",
        "pass",
        calls=[call_summary(item) for item in envelopes],
        functional={"statuses": [item["status"] for item in envelopes], "links_verified": True},
    )


# ------------------------------------------------------------------ MCP-18


def test_mcp_18_five_statuses_and_protocol_errors_distinct(ws: dict[str, Path], tmp_path: Path) -> None:
    from mini_data_agent.fixtures import workspace_lock

    target = copy_workspace(ws["clean"], tmp_path / "ws_m18")
    seen: dict[str, Any] = {}

    async def scenario() -> None:
        async with mcp_client(target, *SEM) as client:
            seen["completed"] = await client.call_tool("data_agent_list_assets", {})
            seen["needs_verification"] = await client.call_tool("data_agent_compute_metric", {"metric_id": "gross_margin", "version": "1"})
            seen["rejected"] = await client.call_tool("data_agent_describe_asset", {"asset_id": "main.vendor_vault"})
            with workspace_lock(target):
                seen["run_error"] = await client.call_tool("data_agent_list_assets", {})
            seen["protocol"] = await protocol_error(client, "data_agent_frobnicate", {})
        async with mcp_client(target, *SEM, "--max-tool-calls", "1") as client:
            seen["budget_exhausted"] = await client.call_tool("data_agent_compute_metric", {"metric_id": "delivered_freight", "version": "1"})

    run_async(scenario)
    mapping = {}
    for status in ("completed", "needs_verification", "rejected", "run_error", "budget_exhausted"):
        result = seen[status]
        envelope = structured(result)
        assert envelope["status"] == status
        mapping[status] = result.is_error
    assert mapping == {
        "completed": False,
        "needs_verification": False,
        "rejected": True,
        "run_error": True,
        "budget_exhausted": True,
    }
    assert seen["protocol"].code == INVALID_PARAMS and seen["protocol"].message == "unknown_tool"
    record_case("MCP-18", "pass", is_error_mapping=mapping, functional={"mapping": mapping, "protocol_error": INVALID_PARAMS})


def test_mcp_18_stub_connector_failures_map_to_engine_statuses(ws: dict[str, Path], tmp_path: Path) -> None:
    """Deterministic test stubs for run_error and truncated (needs_verification) engine paths."""

    from mini_data_agent.connector import ConnectorError, QueryData
    from mini_data_agent.mcp_adapter.config import bind_startup
    from mini_data_agent.mcp_adapter.service import TERMINAL_STATUSES, ToolService

    class Failing:
        def execute(self, job: dict[str, Any]) -> Any:
            raise ConnectorError("connector_exception", "Stub")

    class Truncating:
        def execute(self, job: dict[str, Any]) -> Any:
            return QueryData(["aggregate_row_count"], [], True, 0, {"stub": True})

    target = copy_workspace(ws["clean"], tmp_path / "ws_m18_stub")
    config = bind_startup(target, semantic_config=SEMANTIC_FILE)
    failing = ToolService(config, connector=Failing()).call(
        "data_agent_compute_metric", {"metric_id": "delivered_freight", "version": "1"}
    )
    truncated = ToolService(config, connector=Truncating()).call(
        "data_agent_profile_asset", {"asset_id": "main.shipments", "columns": ["state"]}
    )
    assert failing["status"] == "run_error" and failing["result"] is None and failing["certified"] is False
    assert truncated["status"] == "needs_verification" and truncated["result"] is None
    assert set(TERMINAL_STATUSES) == {"completed", "needs_verification", "rejected", "run_error", "budget_exhausted"}


# ------------------------------------------------------------------ MCP-19


def test_mcp_19_confidentiality_of_outputs_logs_and_traces(ws: dict[str, Path], tmp_path: Path) -> None:
    target = copy_workspace(ws["clean"], tmp_path / "ws_m19")
    errlog = tmp_path / "m19.stderr"
    responses: list[str] = []

    async def scenario() -> None:
        async with mcp_client(target, *SEM, errlog_path=errlog) as client:
            responses.append(json.dumps([tool.model_dump(mode="json") for tool in (await client.list_tools()).tools]))
            responses.append(json.dumps(client.server_info.model_dump(mode="json")))
            for tool, args in (
                ("data_agent_list_assets", {}),
                ("data_agent_describe_asset", {"asset_id": "main.vendor_vault"}),
                ("data_agent_profile_asset", {"asset_id": "main.shipments", "columns": PROFILE_COLUMNS}),
                ("data_agent_profile_asset", {"asset_id": "main.vendor_vault", "columns": ["vault_text"]}),
                ("data_agent_inspect_relationship", REL_ARGS),
                ("data_agent_get_semantics", {}),
                ("data_agent_compute_metric", {"metric_id": "net_delivered_freight", "version": "1"}),
            ):
                responses.append(json.dumps(await call(client, tool, args)))
            for bad in ({"asset_id": "main.x", "workspace": str(target)}, {"asset_id": "x" * 200}):
                responses.append(str(await protocol_error(client, "data_agent_describe_asset", bad)))

    run_async(scenario)
    raw_lines, raw_err, _code = raw_session(
        target,
        [initialize("2025-11-25"), INITIALIZED, {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "data_agent_describe_asset", "arguments": {"asset_id": "main.vendor_vault"}}}],
        *SEM,
    )
    refused = __import__("subprocess").run(
        [__import__("sys").executable, "-m", "mini_data_agent.mcp_adapter", "--workspace", str(tmp_path / "does-not-exist" / "secret-path")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert refused.returncode == 2 and refused.stdout == ""
    policy_text = (target / "policy.json").read_text(encoding="utf-8")
    corpus = {
        "responses": "\n".join(responses),
        "stdout": "".join(raw_lines),
        "stderr": errlog.read_text(encoding="utf-8") + raw_err + refused.stderr,
        "traces": "\n".join(p.read_text(encoding="utf-8") for p in (target / "traces").glob("*.json")),
        "audit": (target / "audit.jsonl").read_text(encoding="utf-8"),
        "evidence": "\n".join(p.read_text(encoding="utf-8") for p in (target / "evidence").glob("*.json")),
    }
    forbidden = {
        "synthetic_secret": SYNTHETIC_SECRET,
        "hidden_marker": HIDDEN_MARKER,
        "workspace_path": str(target),
        "database_path": str(target / "fixture.duckdb"),
        "tmp_root": str(tmp_path),
        "policy_bytes": policy_text.strip(),
        "auth_env_name_value": f"MDA_P5_SYNTHETIC_API_KEY={SYNTHETIC_SECRET}",
    }
    leaks = [(where, name) for where, text in corpus.items() for name, value in forbidden.items() if value in text]
    assert leaks == []
    assert "Traceback" not in corpus["stderr"]
    record_case("MCP-19", "pass", scanned=sorted(corpus), forbidden=sorted(forbidden), leaks=[], functional={"leaks": []})


# ------------------------------------------------------------------ MCP-20


def test_mcp_20_multi_request_isolation(ws: dict[str, Path], tmp_path: Path) -> None:
    from mini_data_agent.evidence import EvidenceStore

    target = copy_workspace(ws["clean"], tmp_path / "ws_m20")
    seen: list[dict[str, Any]] = []

    async def scenario() -> None:
        async with mcp_client(target, *SEM) as client:
            seen.append(await call(client, "data_agent_list_assets"))
            seen.append(await call(client, "data_agent_describe_asset", {"asset_id": "main.shipments"}))
            seen.append(await call(client, "data_agent_describe_asset", {"asset_id": "main.vendor_vault"}))
            seen.append(await call(client, "data_agent_describe_asset", {"asset_id": "main.shipments"}))
            seen.append(await call(client, "data_agent_list_assets"))

    run_async(scenario)
    store = EvidenceStore(target)
    statuses = [item["status"] for item in seen]
    assert statuses == ["completed", "completed", "rejected", "completed", "completed"]
    task_ids = [item["task_id"] for item in seen]
    assert len(set(task_ids)) == len(task_ids)
    for envelope in seen:
        for evidence_id in envelope["evidence_ids"]:
            assert store.read(evidence_id)[0].task_id == envelope["task_id"]
    assert seen[1]["result"] == seen[3]["result"]
    assert seen[0]["result"] == seen[4]["result"]
    assert "vendor_vault" not in json.dumps(seen[4]["result"])
    rows = audit_rows(target)
    for envelope in seen:
        own = [row for row in rows if row["task_id"] == envelope["task_id"]]
        assert len(own) == 1 and own[0]["calls_used"] == 1
    assert len({item["evidence_ids"][0] for item in seen if item["evidence_ids"]}) == 4
    record_case(
        "MCP-20",
        "pass",
        calls=[call_summary(item) for item in seen],
        functional={"statuses": statuses, "isolated": True},
    )


# ------------------------------------------------------------------ MCP-21


def test_mcp_21_client_and_protocol_compatibility(ws: dict[str, Path]) -> None:
    clean = ws["clean"]
    seen: dict[str, Any] = {}

    async def scenario() -> None:
        for mode in ("auto", "2026-07-28", "legacy"):
            async with mcp_client(clean, *SEM, mode=mode) as client:
                tools = (await client.list_tools()).tools
                metric = await call(client, "data_agent_compute_metric", {"metric_id": "net_delivered_freight", "version": "1"})
                seen[mode] = (client.protocol_version, len(tools), metric["status"], metric["result"]["value"])

    run_async(scenario)
    negotiated: dict[str, Any] = {}
    for version in ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25", "1999-01-01"):
        lines, stderr, code = raw_session(
            clean,
            [initialize(version), INITIALIZED, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}],
            *SEM,
        )
        assert code == 0, stderr
        first = json.loads(lines[0])
        negotiated[version] = first["result"]["protocolVersion"]
        assert len(json.loads(lines[1])["result"]["tools"]) == 6
    assert seen["auto"] == seen["2026-07-28"] == ("2026-07-28", 6, "completed", 10150)
    assert seen["legacy"] == ("2025-11-25", 6, "completed", 10150)
    for version in ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"):
        assert negotiated[version] == version
    assert negotiated["1999-01-01"] == "2025-11-25"
    record_case(
        "MCP-21",
        "pass",
        sdk_modes={mode: list(value) for mode, value in seen.items()},
        raw_handshake=negotiated,
        named_host="not run: no third-party MCP host available in the sandbox",
        functional={"modes": {mode: list(value) for mode, value in seen.items()}, "handshake": negotiated},
    )
