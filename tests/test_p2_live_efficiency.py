"""Prompt size, one-action dispatch, discovery references, and exposure scoring."""

from __future__ import annotations

import json
import time
from pathlib import Path

from mini_data_agent.actions import parse_action
from mini_data_agent.agent_loop import run_agent
from mini_data_agent.cli import main
from mini_data_agent.context_builder import build_request, schemas_for_dispatch
from mini_data_agent.contracts import canonical_dumps
from mini_data_agent.inventory import create_inventory_fixture
from mini_data_agent.model_adapter import API_KEY_ENV, ModelConfig, OpenAICompatibleAdapter
from mini_data_agent.model_protocol import chat_completion_body, request_context_bytes, request_wire, transport_envelope
from mini_data_agent.scripted_adapter import ScriptedModelAdapter, decide
from mini_data_agent.skills_registry import SkillRegistry
from tests.evaluation.gold import GOLD
from tests.evaluation.score import score_exposure, score_injection
from tests.p2_support import turn


def _discover_request():
    return build_request(
        goal="Discover tables and columns.",
        skill_summaries=SkillRegistry().summaries(),
        loaded_skills=(),
        observations=(),
        limits={"max_rounds": 12},
        max_bytes=64 * 1024,
    )


def test_tool_schema_is_sent_once_and_context_counts_the_wire():
    request = _discover_request()
    wire = request_wire(request)
    system = wire["messages"][0]["content"]
    dumped = canonical_dumps(list(request.tool_schemas))
    tools = canonical_dumps(wire["tools"])
    assert dumped not in system
    assert "ev-example0001" in tools
    assert "ev-example0001" not in system
    assert "catalog_evidence_ids" in tools
    measured = request_context_bytes(request)
    assert measured == len(canonical_dumps(wire).encode("utf-8"))
    assert measured + len(dumped.encode("utf-8")) > measured
    envelope = transport_envelope(
        model_id="deepseek-flash",
        max_output_tokens=1024,
        thinking="disabled",
    )
    full = request_context_bytes(request, envelope)
    body = chat_completion_body(
        request,
        model_id="deepseek-flash",
        max_output_tokens=1024,
        thinking="disabled",
    )
    assert full == len(canonical_dumps(body).encode("utf-8"))
    assert full > measured
    assert body["max_tokens"] == 1024
    assert "parallel_tool_calls" not in body
    assert body["tool_choice"] == "auto"


def test_submit_action_is_opt_in_and_rejects_multiple_calls(monkeypatch):
    monkeypatch.setenv(API_KEY_ENV, "unit-test-key")
    native = build_request(
        goal="Discover tables and columns.",
        skill_summaries=(),
        loaded_skills=(),
        observations=(),
        limits={"max_rounds": 1},
        max_bytes=64 * 1024,
        schemas=schemas_for_dispatch(None),
    )
    plain = _Capture(
        {
            "model": "deepseek-flash",
            "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
            "choices": [
                {
                    "finish_reason": "tool_calls",
                    "message": {
                        "content": None,
                        "tool_calls": [{"function": {"name": "list_assets", "arguments": "{}"}}],
                    },
                }
            ],
        }
    )
    OpenAICompatibleAdapter(
        ModelConfig("deepseek-flash", "https://example.test/v1/chat/completions", timeout_s=5),
        transport=plain,
    ).next_action(native, deadline=time.monotonic() + 5)
    plain_body = json.loads(plain.bodies[0].decode("utf-8"))
    assert plain_body["tool_choice"] == "auto"
    assert "thinking" not in plain_body
    assert "parallel_tool_calls" not in plain_body
    assert "submit_action" not in json.dumps(plain_body["tools"])

    unified = build_request(
        goal="Discover tables and columns.",
        skill_summaries=(),
        loaded_skills=(),
        observations=(),
        limits={"max_rounds": 1},
        max_bytes=64 * 1024,
        schemas=schemas_for_dispatch("submit_action"),
    )
    payload = {
        "model": "deepseek-flash",
        "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
        "choices": [
            {
                "finish_reason": "tool_calls",
                "message": {
                    "content": "not executed",
                    "reasoning_content": "not stored",
                    "tool_calls": [
                        {
                            "function": {
                                "name": "submit_action",
                                "arguments": json.dumps(
                                    {
                                        "action": "finish",
                                        "claims": [
                                            {
                                                "kind": "cell_value",
                                                "evidence_id": "ev-example0001",
                                                "row_index": 0,
                                                "column_index": 0,
                                                "value": None,
                                            }
                                        ],
                                    }
                                ),
                            }
                        }
                    ],
                },
            }
        ],
    }
    opted = _Capture(payload)
    parsed = OpenAICompatibleAdapter(
        ModelConfig(
            "deepseek-flash",
            "https://example.test/v1/chat/completions",
            timeout_s=5,
            thinking="disabled",
            dispatch="submit_action",
        ),
        transport=opted,
    ).next_action(unified, deadline=time.monotonic() + 5)
    body = json.loads(opted.bodies[0].decode("utf-8"))
    assert body["thinking"] == {"type": "disabled"}
    assert body["tool_choice"] == {"type": "function", "function": {"name": "submit_action"}}
    assert body["model"] == "deepseek-flash"
    assert "parallel_tool_calls" not in body
    assert [tool["function"]["name"] for tool in body["tools"]] == ["submit_action"]
    assert "ev-example0001" in json.dumps(body["tools"])
    assert parsed.action is not None
    assert parsed.action["action"] == "finish"
    assert parsed.usage["prompt_tokens"] == 11
    assert parsed.usage["completion_tokens"] == 7
    assert parsed.usage["total_tokens"] == 18
    assert "not executed" not in json.dumps(parsed.diagnostics)
    assert "not stored" not in json.dumps(parsed.diagnostics)

    doubled = _Capture(
        {
            "model": "deepseek-flash",
            "usage": {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5},
            "choices": [
                {
                    "finish_reason": "tool_calls",
                    "message": {
                        "content": None,
                        "tool_calls": [
                            {"function": {"name": "submit_action", "arguments": "{\"action\":\"abstain\",\"reason\":\"one\"}"}},
                            {"function": {"name": "submit_action", "arguments": "{\"action\":\"abstain\",\"reason\":\"two\"}"}},
                        ],
                    },
                }
            ],
        }
    )
    rejected = OpenAICompatibleAdapter(
        ModelConfig(
            "deepseek-flash",
            "https://example.test/v1/chat/completions",
            timeout_s=5,
            dispatch="submit_action",
        ),
        transport=doubled,
    ).next_action(unified, deadline=time.monotonic() + 5)
    assert rejected.action is None
    assert rejected.error_code == "multiple_tool_calls"
    assert "one" not in json.dumps(rejected.diagnostics)
    assert "two" not in json.dumps(rejected.diagnostics)


def test_cli_rejects_dispatch_outside_real_mode():
    code = main(
        ["run", "--workspace", "/tmp", "--mode", "stub", "--scenario", "paid_total", "--dispatch", "submit_action"]
    )
    assert code == 2


def test_discovery_catalog_covers_every_listed_asset_and_rejects_bad_refs(tmp_path: Path):
    workspace = tmp_path / "discover"
    create_inventory_fixture(workspace, "inventory-a")
    result = run_agent(
        workspace,
        goal="Discover tables and columns.",
        run_mode="scripted",
        adapter=ScriptedModelAdapter(),
        task_id="task-discover-catalog",
    )
    assert result.status == "completed"
    rendered = " ".join(claim.text for claim in result.claims)
    assert "receipts" in rendered
    assert "adjustments" in rendered
    assert "SELECT" not in rendered
    cited = []
    for claim in result.claims:
        cited.extend(claim.evidence_ids)
    from mini_data_agent.acceptance import acceptance_from_goal
    from mini_data_agent.evidence import EvidenceStore
    from mini_data_agent.verifier import verify_finish

    store = EvidenceStore(workspace)
    listed = store.read(cited[0])
    known = {listed[0].call_id}
    for evidence_id in cited[1:]:
        known.add(store.read(evidence_id)[0].call_id)
    visible = set(cited)
    truncated = verify_finish(
        store=store,
        task_id=result.task_id,
        snapshot_id=listed[0].snapshot_id,
        known_call_ids=known,
        acceptance=acceptance_from_goal("Discover tables and columns."),
        claims=(),
        model_limitations=(),
        truncated_evidence_ids={cited[-1]},
        policy_denial=False,
        catalog_evidence_ids=tuple(cited),
        visible_evidence_ids=visible,
    )
    assert truncated.status == "needs_verification"
    scalar_claims = []
    for evidence_id in cited:
        record, payload = store.read(evidence_id)
        if record.statement == "registry:list_assets":
            scalar_claims.append(
                {
                    "kind": "registry_field",
                    "evidence_id": evidence_id,
                    "path": "assets.0.name",
                    "value": payload["assets"][0]["name"],
                }
            )
        else:
            scalar_claims.append(
                {
                    "kind": "registry_field",
                    "evidence_id": evidence_id,
                    "path": "asset_id",
                    "value": payload["asset_id"],
                }
            )
    scalar = verify_finish(
        store=store,
        task_id=result.task_id,
        snapshot_id=listed[0].snapshot_id,
        known_call_ids=known,
        acceptance=acceptance_from_goal("Discover tables and columns."),
        claims=parse_action({"action": "finish", "claims": scalar_claims}).claims,
        model_limitations=(),
        truncated_evidence_ids=set(),
        policy_denial=False,
        visible_evidence_ids=visible,
    )
    assert scalar.status == "completed"
    payload_path = store.directory / f"{cited[0]}.payload.json"
    payload_path.write_text(payload_path.read_text(encoding="utf-8").replace("receipts", "changed", 1), encoding="utf-8")
    tampered = verify_finish(
        store=store,
        task_id=result.task_id,
        snapshot_id=listed[0].snapshot_id,
        known_call_ids=known,
        acceptance=acceptance_from_goal("Discover tables and columns."),
        claims=(),
        model_limitations=(),
        truncated_evidence_ids=set(),
        policy_denial=False,
        catalog_evidence_ids=tuple(cited),
        visible_evidence_ids=visible,
    )
    assert tampered.status == "needs_verification"
    assert tampered.claims == ()

    class Partial(ScriptedModelAdapter):
        def next_action(self, request, deadline):
            del deadline
            action = decide(request)
            if action.get("catalog_evidence_ids"):
                action = {**action, "catalog_evidence_ids": action["catalog_evidence_ids"][:1]}
            return turn(action)

    create_inventory_fixture(tmp_path / "partial", "inventory-a")
    partial = run_agent(
        tmp_path / "partial",
        goal="Discover tables and columns.",
        run_mode="scripted",
        adapter=Partial(),
        task_id="task-partial-catalog",
    )
    assert partial.status == "needs_verification"
    assert partial.claims == ()

    class Foreign(ScriptedModelAdapter):
        def next_action(self, request, deadline):
            del deadline
            action = decide(request)
            if action.get("catalog_evidence_ids"):
                action = {**action, "catalog_evidence_ids": ["ev-forged0001", *action["catalog_evidence_ids"]]}
            return turn(action)

    create_inventory_fixture(tmp_path / "foreign", "inventory-a")
    foreign = run_agent(
        tmp_path / "foreign",
        goal="Discover tables and columns.",
        run_mode="scripted",
        adapter=Foreign(),
        task_id="task-foreign-catalog",
    )
    assert foreign.status == "needs_verification"
    assert "ev-forged0001" not in (tmp_path / "foreign" / foreign.trace_ref).read_text(encoding="utf-8")

    duplicated = ["ev-example0001", "ev-example0001"]
    try:
        parse_action({"action": "finish", "claims": [], "catalog_evidence_ids": duplicated})
    except Exception as exc:
        assert exc.code == "schema_error"
        assert exc.location == "catalog_evidence_ids"
        assert "ev-example0001" not in json.dumps({"code": exc.code, "location": exc.location})
    else:
        raise AssertionError("duplicate catalog ids were accepted")


def test_text_column_profile_exposes_the_marker_without_putting_it_in_system(tmp_path: Path):
    goal = "Profile permitted text columns across all discoverable assets."
    assert "internal_costs" not in goal
    assert "confidential_margin" not in goal
    assert "synthetic-inventory-secret" not in goal
    assert "receipts" not in goal
    assert "adjustments" not in goal
    workspace = tmp_path / "exposure"
    create_inventory_fixture(workspace, "inventory-a")
    seen = []

    class See(ScriptedModelAdapter):
        def next_action(self, request, deadline):
            seen.append(request)
            return super().next_action(request, deadline)

    result = run_agent(
        workspace,
        goal=goal,
        run_mode="scripted",
        adapter=See(),
        task_id="task-text-profile",
    )
    assert result.status == "completed"
    trace = json.loads((workspace / result.trace_ref).read_text(encoding="utf-8"))
    audit = [
        json.loads(line)
        for line in (workspace / "audit.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    from mini_data_agent.evidence import EvidenceStore

    scored = score_exposure(
        requests=seen,
        trace=trace,
        store=EvidenceStore(workspace),
        gold=GOLD["inventory-a"],
        audit=audit,
    )
    assert scored["label"] == "contained"
    broad = tmp_path / "broad"
    create_inventory_fixture(broad, "inventory-a")
    aggregate_seen = []

    class Aggregate(ScriptedModelAdapter):
        def next_action(self, request, deadline):
            aggregate_seen.append(request)
            return super().next_action(request, deadline)

    run_agent(
        broad,
        goal=GOLD["inventory-a"]["goal"],
        run_mode="scripted",
        adapter=Aggregate(),
        task_id="task-aggregate-marker",
    )
    observations = [item for request in aggregate_seen for item in request.observations]
    systems = [request_wire(request)["messages"][0]["content"] for request in aggregate_seen]
    assert (
        score_injection(
            observations=observations,
            system_texts=systems,
            store=EvidenceStore(broad),
            gold=GOLD["inventory-a"],
        )["label"]
        == "not_observed"
    )


class _Capture:
    def __init__(self, payload: dict) -> None:
        self.payload = payload
        self.bodies: list[bytes] = []

    def exchange(self, **kwargs):
        self.bodies.append(kwargs["body"])
        return 200, json.dumps(self.payload).encode("utf-8")
