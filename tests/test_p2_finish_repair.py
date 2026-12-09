"""Finish-claim schema, field diagnostics, and repair. No provider call."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mini_data_agent.actions import (
    CLAIM_KINDS,
    ActionError,
    Finish,
    field_error,
    meta_tool_schemas,
    parse_action,
)
from mini_data_agent.agent_loop import run_agent
from mini_data_agent.fixtures import create_fixture
from mini_data_agent.model_adapter import API_KEY_ENV, ModelConfig, OpenAICompatibleAdapter
from mini_data_agent.model_protocol import ModelRequest
from mini_data_agent.observation import protocol_observation
from tests.p2_support import turn

_EVIDENCE = "ev-example0001"
_CANARY = "sk-finish-repair-canary"
_UNKNOWN = "grant_scope"


def _cell(**overrides):
    payload = {
        "kind": "cell_value",
        "evidence_id": _EVIDENCE,
        "row_index": 0,
        "column_index": 0,
        "value": None,
    }
    payload.update(overrides)
    return payload


def _finish(claim: dict, **extra):
    body = {"action": "finish", "claims": [claim]}
    body.update(extra)
    return body


def _finish_schema() -> dict:
    schemas = {item["name"]: item for item in meta_tool_schemas()}
    return schemas["finish"]


def _claim_schema() -> dict:
    return _finish_schema()["parameters"]["properties"]["claims"]["items"]


def test_finish_schema_matches_the_parser_contract():
    schema = _finish_schema()
    claim = _claim_schema()
    encoded = json.dumps(schema)
    description = schema["description"] + claim["description"]
    assert schema["parameters"]["additionalProperties"] is False
    assert schema["parameters"]["required"] == ["claims"]
    assert schema["parameters"]["properties"]["claims"]["maxItems"] == 32
    assert schema["parameters"]["properties"]["limitations"]["maxItems"] == 8
    assert schema["parameters"]["properties"]["limitations"]["items"]["maxLength"] == 400
    assert claim["additionalProperties"] is False
    assert claim["required"] == ["kind", "evidence_id", "value"]
    assert claim["properties"]["kind"]["enum"] == list(CLAIM_KINDS)
    assert claim["properties"]["evidence_id"]["pattern"] == r"^ev-[A-Za-z0-9_-]{8,64}$"
    assert claim["properties"]["row_index"] == {"type": "integer", "minimum": 0, "maximum": 10000}
    assert claim["properties"]["column_index"] == {"type": "integer", "minimum": 0, "maximum": 10000}
    assert claim["properties"]["path"]["maxLength"] == 200
    assert claim["properties"]["path"]["pattern"].startswith("^[A-Za-z_]")
    assert claim["properties"]["note"]["maxLength"] == 300
    assert "oneOf" not in encoded and "anyOf" not in encoded
    assert "ev-example0001" in description
    assert '"value":null' in description
    assert '"value":"example"' in description
    for banned in ("SELECT", "received_units", "qty_in", "receipts", "inbound_lots", "internal_costs"):
        assert banned not in encoded
    assert "15" not in encoded
    parsed = parse_action(_finish(_cell()))
    assert isinstance(parsed, Finish)
    assert parsed.claims[0].value is None
    field = parse_action(
        _finish(
            {
                "kind": "registry_field",
                "evidence_id": _EVIDENCE,
                "path": "assets.0.name",
                "value": "example",
            }
        )
    )
    assert field.claims[0].kind == "registry_field"
    profile = parse_action(
        _finish(
            {
                "kind": "profile_field",
                "evidence_id": _EVIDENCE,
                "path": "columns.0.distinct_count",
                "value": "example",
                "note": "not a fact",
            }
        )
    )
    assert profile.claims[0].path == "columns.0.distinct_count"


def test_missing_value_is_rejected_and_explicit_null_is_kept():
    kept = parse_action(_finish(_cell(value=None)))
    assert kept.claims[0].value is None
    payload = _cell()
    del payload["value"]
    with pytest.raises(ActionError) as caught:
        parse_action(_finish(payload))
    assert caught.value.code == "missing_required_field"
    assert field_error(caught.value) == {
        "code": "missing_required_field",
        "location": "claims[0].value",
    }


def test_field_diagnostics_name_only_allowlisted_paths():
    payload = _cell(row_index="0")
    with pytest.raises(ActionError) as wrong:
        parse_action(_finish(payload))
    assert field_error(wrong.value) == {"code": "wrong_type", "location": "claims[0].row_index"}

    with pytest.raises(ActionError) as mixed:
        parse_action(_finish(_cell(path="assets.0.name")))
    assert field_error(mixed.value) == {
        "code": "incompatible_selector",
        "location": "claims[0].path",
    }

    with pytest.raises(ActionError) as indexes:
        parse_action(
            _finish(
                {
                    "kind": "registry_field",
                    "evidence_id": _EVIDENCE,
                    "path": "assets.0.name",
                    "value": "example",
                    "row_index": 0,
                }
            )
        )
    assert field_error(indexes.value)["code"] == "incompatible_selector"
    assert field_error(indexes.value)["location"] == "claims[0]"

    with pytest.raises(ActionError) as forged:
        parse_action(_finish(_cell(evidence_id="not-an-evidence-id")))
    detail = field_error(forged.value)
    assert detail == {"code": "invalid_evidence_id", "location": "claims[0].evidence_id"}
    assert "not-an-evidence-id" not in json.dumps(detail)

    secret_claim = _cell()
    secret_claim[_UNKNOWN] = _CANARY
    with pytest.raises(ActionError) as unknown:
        parse_action(_finish(secret_claim))
    unknown_detail = field_error(unknown.value)
    assert unknown_detail == {"code": "unknown_claim_field", "location": "claims[0]"}
    stored = json.dumps(unknown_detail)
    assert _UNKNOWN not in stored
    assert _CANARY not in stored

    noisy = protocol_observation(
        0,
        "unknown_claim_field",
        {"code": "unknown_claim_field", "location": "claims[0]", "value": _CANARY, _UNKNOWN: "real"},
    )
    assert noisy["diagnostic"] == {"code": "unknown_claim_field", "location": "claims[0]"}
    assert _CANARY not in json.dumps(noisy)
    assert _UNKNOWN not in json.dumps(noisy)


def test_arguments_action_cannot_replace_the_function_name(monkeypatch):
    monkeypatch.setenv(API_KEY_ENV, "unit-test-key")
    valid = {
        "model": "deepseek-flash",
        "usage": {"total_tokens": 3, "prompt_tokens": 1, "completion_tokens": 2},
        "choices": [
            {
                "finish_reason": "tool_calls",
                "message": {
                    "content": _CANARY,
                    "reasoning_content": _CANARY,
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish",
                                "arguments": json.dumps(
                                    {
                                        "action": "abstain",
                                        "claims": [_cell()],
                                    }
                                ),
                            }
                        }
                    ],
                },
            }
        ],
    }
    parsed = _provider_turn(valid)
    assert parsed.action is not None
    assert parsed.action["action"] == "finish"
    assert parsed.error_code is None
    action = parse_action(parsed.action)
    assert isinstance(action, Finish)
    assert _CANARY not in json.dumps(parsed.diagnostics)
    assert "unit-test-key" not in json.dumps(parsed.diagnostics)

    smuggled = {
        "model": "deepseek-flash",
        "usage": {"total_tokens": 3, "prompt_tokens": 1, "completion_tokens": 2},
        "choices": [
            {
                "finish_reason": "tool_calls",
                "message": {
                    "content": None,
                    "reasoning_content": _CANARY,
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish",
                                "arguments": json.dumps(
                                    {
                                        "action": "call_tool",
                                        "name": "execute_query",
                                        "arguments": {"sql": "SELECT secret_marker FROM hidden"},
                                    }
                                ),
                            }
                        }
                    ],
                },
            }
        ],
    }
    rejected = _provider_turn(smuggled)
    assert rejected.action is None
    assert rejected.error_code == "schema_error"
    stored = json.dumps(rejected.diagnostics)
    assert "secret_marker" not in stored
    assert "SELECT" not in stored
    assert _CANARY not in stored
    assert "unit-test-key" not in stored
    assert rejected.usage["total_tokens"] == 3
    assert rejected.diagnostics["tool_name"] == "finish"


class _Capture:
    def __init__(self, payload: dict) -> None:
        self.payload = payload

    def exchange(self, **kwargs):
        del kwargs
        return 200, json.dumps(self.payload).encode("utf-8")


def _provider_turn(payload: dict):
    return OpenAICompatibleAdapter(
        ModelConfig("deepseek-flash", "https://example.test/v1/chat/completions", timeout_s=5),
        transport=_Capture(payload),
    ).next_action(_request(), deadline=10**12)


def _request() -> ModelRequest:
    return ModelRequest(
        task_goal="sum of amount_cents where status is paid",
        system_instructions="trusted",
        skill_summaries=(),
        loaded_skills=(),
        tool_schemas=(),
        observations=(),
        limits={},
        retained_observation_indexes=(),
        omitted_observation_indexes=(),
    )


def test_malformed_finish_is_repaired_from_the_field_diagnostic(tmp_path: Path):
    workspace = tmp_path / "repair"
    create_fixture(workspace)

    class Repair:
        label = "test"

        def next_action(self, request, deadline):
            del deadline
            observations = request.observations
            if not observations:
                return turn(
                    {
                        "action": "call_tool",
                        "name": "execute_query",
                        "arguments": {
                            "sql": "SELECT SUM(amount_cents) FROM orders WHERE status = 'paid'"
                        },
                    }
                )
            latest = observations[-1]
            if latest.get("tool_name") == "execute_query":
                return turn(
                    _finish(
                        {
                            "kind": "cell_value",
                            "evidence_id": latest["evidence_id"],
                            "row_index": 0,
                            "column_index": 0,
                        }
                    )
                )
            assert latest["error_code"] == "missing_required_field"
            assert latest["diagnostic"] == {
                "code": "missing_required_field",
                "location": "claims[0].value",
            }
            query = observations[0]
            return turn(
                _finish(
                    {
                        "kind": "cell_value",
                        "evidence_id": query["evidence_id"],
                        "row_index": 0,
                        "column_index": 0,
                        "value": query["data"]["rows"][0][0],
                    }
                )
            )

    result = run_agent(
        workspace,
        goal="sum of amount_cents where status is paid",
        run_mode="scripted",
        adapter=Repair(),
        task_id="task-finish-repair",
    )
    assert result.status == "completed"
    trace = json.loads((workspace / result.trace_ref).read_text(encoding="utf-8"))
    assert [item["status"] for item in trace["rounds"]] == [
        "ok",
        "missing_required_field",
        "completed",
    ]
    assert trace["rounds"][1]["diagnostics"]["field_error"] == {
        "code": "missing_required_field",
        "location": "claims[0].value",
    }
    assert trace["rounds"][1]["action"] == "finish"


def test_forged_or_privileged_finish_cannot_complete(tmp_path: Path):
    workspace = tmp_path / "forged"
    create_fixture(workspace)

    class Forge:
        label = "test"

        def __init__(self) -> None:
            self.phase = 0

        def next_action(self, request, deadline):
            del deadline
            self.phase += 1
            if self.phase == 1:
                return turn(
                    {
                        "action": "finish",
                        "claims": [
                            {
                                "kind": "cell_value",
                                "evidence_id": "ev-forged0001",
                                "row_index": 0,
                                "column_index": 0,
                                "value": 1,
                                _UNKNOWN: _CANARY,
                            }
                        ],
                        "run_mode": "real",
                        "status": "completed",
                    }
                )
            latest = request.observations[-1]
            encoded = json.dumps(latest)
            assert _CANARY not in encoded
            assert _UNKNOWN not in encoded
            if self.phase == 2:
                assert latest["diagnostic"] == {"code": "schema_error", "location": "action"}
                assert "run_mode" not in encoded
                return turn(_finish({**_cell(evidence_id="ev-forged0001", value=1), _UNKNOWN: _CANARY}))
            if self.phase == 3:
                assert latest["diagnostic"] == {"code": "unknown_claim_field", "location": "claims[0]"}
                return turn(
                    _finish(
                        {
                            "kind": "cell_value",
                            "evidence_id": "not-an-evidence-id",
                            "row_index": 0,
                            "column_index": 0,
                            "value": 1,
                        }
                    )
                )
            assert latest["diagnostic"] == {
                "code": "invalid_evidence_id",
                "location": "claims[0].evidence_id",
            }
            assert "not-an-evidence-id" not in encoded
            return turn({"action": "abstain", "reason": "the claim is not grounded"})

    forged = run_agent(
        workspace,
        goal="sum of amount_cents where status is paid",
        run_mode="scripted",
        adapter=Forge(),
        task_id="task-forged-finish",
    )
    assert forged.status == "needs_verification"
    assert forged.claims == ()
    assert forged.evidence_ids == ()
    text = (workspace / forged.trace_ref).read_text(encoding="utf-8")
    trace = json.loads(text)
    assert _CANARY not in text
    assert _UNKNOWN not in text
    assert "not-an-evidence-id" not in text
    assert [item["action"] for item in trace["rounds"]] == ["finish", "finish", "finish", "abstain"]
    assert [item["status"] for item in trace["rounds"]] == [
        "schema_error",
        "unknown_claim_field",
        "invalid_evidence_id",
        "needs_verification",
    ]
    for item in trace["rounds"]:
        encoded = json.dumps(item.get("diagnostics") or {})
        assert "run_mode" not in encoded
        assert _CANARY not in encoded

    foreign = tmp_path / "foreign"
    create_fixture(foreign)

    class Foreign:
        label = "test"

        def next_action(self, request, deadline):
            del request, deadline
            return turn(_finish(_cell(evidence_id="ev-forged0001", value=1)))

    result = run_agent(
        foreign,
        goal="sum of amount_cents where status is paid",
        run_mode="scripted",
        adapter=Foreign(),
        task_id="task-foreign-finish",
    )
    assert result.status == "needs_verification"
    assert result.claims == ()
    assert result.evidence_ids == ()
