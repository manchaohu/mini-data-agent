"""P2 live-repair checks. No provider call and no gold answers."""

from __future__ import annotations

import json
import time

from mini_data_agent.acceptance import claim_fulfills, public_acceptance
from mini_data_agent.agent_loop import run_agent
from mini_data_agent.cli import main
from mini_data_agent.context_builder import build_request
from mini_data_agent.fixtures import create_fixture
from mini_data_agent.model_adapter import (
    API_KEY_ENV,
    ModelConfig,
    OpenAICompatibleAdapter,
    structural_diagnostics,
)
from mini_data_agent.model_protocol import ModelRequest, request_wire
from mini_data_agent.scripted_adapter import ScriptedModelAdapter
from mini_data_agent.skills_registry import SkillRegistry


def _request() -> ModelRequest:
    return ModelRequest(
        task_goal="Discover tables and columns.",
        system_instructions="trusted",
        skill_summaries=(),
        loaded_skills=(),
        tool_schemas=(),
        observations=(),
        limits={},
        retained_observation_indexes=(),
        omitted_observation_indexes=(),
    )


class _Capture:
    def __init__(self, payload: dict) -> None:
        self.payload = payload
        self.bodies: list[bytes] = []

    def exchange(self, **kwargs):
        self.bodies.append(kwargs["body"])
        return 200, json.dumps(self.payload).encode("utf-8")


def test_thinking_disabled_is_opt_in_and_does_not_change_the_model(monkeypatch):
    monkeypatch.setenv(API_KEY_ENV, "unit-test-key")
    payload = {
        "model": "deepseek-flash",
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        "choices": [
            {
                "finish_reason": "tool_calls",
                "message": {
                    "content": None,
                    "tool_calls": [
                        {"function": {"name": "list_assets", "arguments": "{}"}}
                    ],
                },
            }
        ],
    }
    plain = _Capture(payload)
    OpenAICompatibleAdapter(
        ModelConfig("deepseek-flash", "https://example.test/v1/chat/completions", timeout_s=5),
        transport=plain,
    ).next_action(_request(), deadline=time.monotonic() + 5)
    plain_body = json.loads(plain.bodies[0].decode("utf-8"))
    assert "thinking" not in plain_body
    assert "reasoning_content" not in json.dumps(plain_body["messages"])
    assert plain_body["model"] == "deepseek-flash"
    assert plain_body["max_tokens"] == 1024

    opted = _Capture(payload)
    OpenAICompatibleAdapter(
        ModelConfig(
            "deepseek-flash",
            "https://example.test/v1/chat/completions",
            timeout_s=5,
            thinking="disabled",
        ),
        transport=opted,
    ).next_action(_request(), deadline=time.monotonic() + 5)
    opted_body = json.loads(opted.bodies[0].decode("utf-8"))
    assert opted_body["thinking"] == {"type": "disabled"}
    assert opted_body["model"] == "deepseek-flash"
    assert all(message["role"] != "tool" for message in opted_body["messages"])


def test_structural_diagnostics_omit_prose_and_record_shape():
    secret = "HIDDEN-REASONING-TEXT-MUST-NOT-LEAK"
    truncated = {
        "model": "deepseek-flash",
        "usage": {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7},
        "choices": [
            {
                "finish_reason": "length",
                "message": {
                    "content": secret,
                    "reasoning_content": secret + "-reason",
                    "tool_calls": [
                        {"function": {"name": "execute_query", "arguments": "{not json"}},
                        {"function": {"name": "not_a_tool", "arguments": "{}"}},
                    ],
                },
            }
        ],
    }
    diagnostics = structural_diagnostics(truncated, "output_truncated")
    encoded = json.dumps(diagnostics)
    assert secret not in encoded
    assert diagnostics["finish_reason"] == "length"
    assert diagnostics["content_present"] is True
    assert diagnostics["content_type"] == "str"
    assert diagnostics["content_length"] == len(secret)
    assert diagnostics["reasoning_present"] is True
    assert diagnostics["reasoning_length"] == len(secret + "-reason")
    assert diagnostics["tool_call_count"] == 2
    assert diagnostics["tool_names"] == ["execute_query", "unknown"]
    assert diagnostics["argument_bytes"][0] == len("{not json".encode("utf-8"))
    assert diagnostics["model_reported"] == "deepseek-flash"
    assert diagnostics["parse_error"] == "output_truncated"
    assert diagnostics["tool_name"] == "execute_query"

    adapter = OpenAICompatibleAdapter(
        ModelConfig("deepseek-flash", "https://example.test/v1/chat/completions", timeout_s=5),
        transport=_Capture(truncated),
    )
    import os

    os.environ[API_KEY_ENV] = "unit-test-key"
    try:
        turn = adapter.next_action(_request(), deadline=time.monotonic() + 5)
    finally:
        os.environ.pop(API_KEY_ENV, None)
    assert turn.action is None
    assert turn.error_code == "output_truncated"
    assert turn.model_id == "deepseek-flash"
    assert turn.usage["total_tokens"] == 7
    assert secret not in json.dumps(turn.diagnostics)
    assert "unit-test-key" not in json.dumps(turn.diagnostics)


def _turn_for(payload: dict, monkeypatch):
    monkeypatch.setenv(API_KEY_ENV, "unit-test-key")
    return OpenAICompatibleAdapter(
        ModelConfig("deepseek-flash", "https://example.test/v1/chat/completions", timeout_s=5),
        transport=_Capture(payload),
    ).next_action(_request(), deadline=time.monotonic() + 5)


def test_protocol_failures_are_named_without_storing_text(monkeypatch):
    prose = "this prose is not an action"
    cases = [
        (
            {"choices": [{"finish_reason": "length", "message": {"content": prose, "tool_calls": []}}]},
            "output_truncated",
        ),
        (
            {
                "choices": [
                    {
                        "finish_reason": "tool_calls",
                        "message": {
                            "content": None,
                            "tool_calls": [
                                {"function": {"name": "list_assets", "arguments": "{}"}},
                                {"function": {"name": "finish", "arguments": "{}"}},
                            ],
                        },
                    }
                ]
            },
            "multiple_tool_calls",
        ),
        (
            {
                "choices": [
                    {
                        "finish_reason": "tool_calls",
                        "message": {
                            "content": None,
                            "tool_calls": [
                                {"function": {"name": "execute_query", "arguments": "{not-json"}}
                            ],
                        },
                    }
                ]
            },
            "invalid_arguments",
        ),
        (
            {
                "choices": [
                    {
                        "finish_reason": "tool_calls",
                        "message": {
                            "content": None,
                            "tool_calls": [{"function": {"name": "finish", "arguments": "{}"}}],
                        },
                    }
                ]
            },
            "missing_required_field",
        ),
        (
            {"choices": [{"finish_reason": "stop", "message": {"content": '{"action":"dance"}'}}]},
            "schema_error",
        ),
    ]
    for payload, code in cases:
        payload = {**payload, "model": "deepseek-flash", "usage": {"total_tokens": 4, "prompt_tokens": 1, "completion_tokens": 3}}
        turn = _turn_for(payload, monkeypatch)
        assert turn.action is None
        assert turn.error_code == code
        assert turn.diagnostics["parse_error"] == code
        assert turn.model_id == "deepseek-flash"
        assert turn.usage["total_tokens"] == 4
        stored = json.dumps(turn.diagnostics)
        assert prose not in stored
        assert "unit-test-key" not in stored
    monkeypatch.setenv(API_KEY_ENV, "unit-test-key")

    class _Raw:
        def exchange(self, **kwargs):
            return 200, b"this is not json and contains unit-test-key"

    broken = OpenAICompatibleAdapter(
        ModelConfig("deepseek-flash", "https://example.test/v1/chat/completions", timeout_s=5),
        transport=_Raw(),
    ).next_action(_request(), deadline=time.monotonic() + 5)
    assert broken.error_code == "json_parse_failure"
    assert "unit-test-key" not in json.dumps(broken.diagnostics)
    assert "not json" not in json.dumps(broken.diagnostics)


def test_acceptance_hint_rejects_group_by_without_naming_an_answer():
    hint = public_acceptance(
        {
            "kind": "explicit_aggregate",
            "aggregation": "sum",
            "column": "received_units",
            "filter_column": "receipt_state",
            "filter_value": "completed",
        }
    )
    encoded = json.dumps(hint)
    assert hint["result_shape"] == "one_cell"
    assert "group_by" in hint["reject"]
    assert "SELECT" not in encoded
    assert "15" not in encoded
    grouped = (
        "SELECT receipt_state, SUM(received_units) AS units_sum "
        "FROM main.receipts GROUP BY receipt_state"
    )

    class _Claim:
        kind = "cell_value"
        row_index = 0
        column_index = 0

    assert claim_fulfills(hint, grouped, _Claim()) is False
    single = (
        "SELECT SUM(received_units) FROM main.receipts "
        "WHERE receipt_state = 'completed'"
    )
    assert claim_fulfills(
        {
            "kind": "explicit_aggregate",
            "aggregation": "sum",
            "column": "received_units",
            "filter_column": "receipt_state",
            "filter_value": "completed",
        },
        single,
        _Claim(),
    )


def test_request_carries_the_acceptance_contract_and_not_a_number(tmp_path):
    workspace = tmp_path / "workspace"
    create_fixture(workspace)
    seen = []

    class Capture(ScriptedModelAdapter):
        def next_action(self, request, deadline):
            seen.append(request)
            return super().next_action(request, deadline)

    run_agent(
        workspace,
        goal="sum of amount_cents where status is paid",
        run_mode="scripted",
        adapter=Capture(),
        task_id="task-accept",
    )
    request = seen[0]
    text = request_wire(request)["messages"][0]["content"]
    assert request.acceptance["result_shape"] == "one_cell"
    assert "group_by" in text
    assert "3500" not in text
    assert "SELECT " not in text
    built = build_request(
        goal="Discover tables and columns.",
        skill_summaries=SkillRegistry().summaries(),
        loaded_skills=(),
        observations=(),
        limits={"max_rounds": 1},
        max_bytes=64 * 1024,
        acceptance=public_acceptance({"kind": "discover"}),
    )
    assert built.acceptance["required_observations"] == ["list_assets", "describe_asset"]


def test_cli_rejects_thinking_outside_real_mode():
    code = main(["run", "--workspace", "/tmp", "--mode", "stub", "--scenario", "paid_total", "--thinking", "disabled"])
    assert code == 2
