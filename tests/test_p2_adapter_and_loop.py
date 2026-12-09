"""A02, A03, and A05. Real HTTP is a local protocol fixture, not a provider."""

from __future__ import annotations

import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from mini_data_agent.actions import parse_action
from mini_data_agent.agent_loop import run_agent
from mini_data_agent.budgets import checked_budget
from mini_data_agent.fixtures import create_fixture
from mini_data_agent.inventory import create_inventory_fixture
from mini_data_agent.model_adapter import (
    API_KEY_ENV,
    ModelConfig,
    OpenAICompatibleAdapter,
    normalize_endpoint,
    require_model_config,
)
from mini_data_agent.model_protocol import ConfigError, ModelRequest, ModelTurn, ProviderFailure
from mini_data_agent.scripted_adapter import ScriptedModelAdapter, decide
from tests.p2_support import turn

ROOT = Path(__file__).resolve().parents[1]


class _QuietHandler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)
        self.server.seen.append((self.path, body, self.headers.get("Authorization")))  # type: ignore[attr-defined]
        code, payload, extra = self.server.reply  # type: ignore[attr-defined]
        raw = payload if isinstance(payload, bytes) else payload.encode("utf-8")
        self.send_response(code)
        for key, value in extra:
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, fmt: str, *args) -> None:
        return


def _server(reply):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _QuietHandler)
    server.seen = []
    server.reply = reply
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def _request() -> ModelRequest:
    return ModelRequest(
        task_goal="Discover tables and columns.",
        system_instructions="trusted",
        skill_summaries=(),
        loaded_skills=(),
        tool_schemas=({"name": "list_assets", "description": "list", "parameters": {"type": "object"}},),
        observations=(),
        limits={"max_rounds": 1},
        retained_observation_indexes=(),
        omitted_observation_indexes=(),
    )


def _listed(name: str, asset_id: str) -> dict:
    return {
        "role": "observation",
        "observation_index": 0,
        "call_id": "c-0001",
        "tool_name": "list_assets",
        "status": "ok",
        "truncated": False,
        "model_visible_truncated": False,
        "evidence_id": "ev-1234abcd",
        "data": {
            "assets": [{"asset_id": asset_id, "schema": "main", "name": name, "column_count": 2}],
            "returned_rows": 1,
            "truncated": False,
        },
    }


def _ready(goal: str, observation: dict | None) -> ModelRequest:
    observations = () if observation is None else (observation,)
    return ModelRequest(
        task_goal=goal,
        system_instructions="trusted",
        skill_summaries=(
            {"id": "data_discovery", "version": "1.0.0", "summary": "s", "required_tools": ["list_assets"]},
        ),
        loaded_skills=({"id": "data_discovery", "version": "1.0.0", "body": "body"},),
        tool_schemas=(),
        observations=observations,
        limits={},
        retained_observation_indexes=tuple(item["observation_index"] for item in observations),
        omitted_observation_indexes=(),
    )


def test_missing_key_fails_closed_and_does_not_fall_back(monkeypatch):
    monkeypatch.delenv(API_KEY_ENV, raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "not-authorized-for-this-run")
    with pytest.raises(ConfigError) as exc:
        require_model_config("unit-model", "https://example.test/v1")
    assert exc.value.code == "missing_credentials"

    class Spy:
        def __init__(self) -> None:
            self.calls = 0

        def exchange(self, **kwargs):
            self.calls += 1
            raise AssertionError("transport was called")

    spy = Spy()
    adapter = OpenAICompatibleAdapter(
        ModelConfig("unit-model", "https://example.test/v1/chat/completions", timeout_s=5),
        transport=spy,
    )
    with pytest.raises(ProviderFailure) as failure:
        adapter.next_action(_request(), deadline=time.monotonic() + 5)
    assert failure.value.code == "missing_credentials"
    assert spy.calls == 0
    assert "not-authorized" not in failure.value.safe_message


def test_endpoint_must_be_https_or_local_http():
    normalize_endpoint("https://example.test/v1")
    normalize_endpoint("http://127.0.0.1:9/v1")
    normalize_endpoint("http://localhost:9/v1")
    for bad in (
        "http://example.test/v1",
        "http://localhost.evil.test/v1",
        "https://user:secret@example.test/v1",
        "file:///tmp/model",
        "https://example.test/v1?token=secret",
    ):
        with pytest.raises(ConfigError) as exc:
            normalize_endpoint(bad)
        assert exc.value.code == "invalid_endpoint"


def test_local_provider_parses_one_tool_call_and_does_not_retry(monkeypatch):
    monkeypatch.setenv(API_KEY_ENV, "unit-test-key")
    payload = {
        "model": "unit-model-2026-11-29",
        "choices": [
            {
                "finish_reason": "tool_calls",
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "list_assets", "arguments": "{}"},
                        }
                    ],
                },
            }
        ],
        "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
    }
    server, _thread = _server((200, json.dumps(payload), []))
    try:
        port = server.server_address[1]
        config = ModelConfig(
            "unit-model",
            normalize_endpoint(f"http://127.0.0.1:{port}/v1"),
            timeout_s=5,
            max_response_bytes=64 * 1024,
            max_output_tokens=64,
        )
        adapter = OpenAICompatibleAdapter(config)
        result = adapter.next_action(_request(), deadline=time.monotonic() + 5)
    finally:
        server.shutdown()
    assert result.action == {"action": "call_tool", "name": "list_assets", "arguments": {}}
    assert result.model_id == "unit-model-2026-11-29"
    assert result.usage["status"] == "reported"
    assert result.usage["total_tokens"] == 5
    assert result.adapter_label == "openai-compatible"
    assert config.model_id == "unit-model"
    assert len(server.seen) == 1
    path, body, auth = server.seen[0]
    assert path == "/v1/chat/completions"
    assert auth == "Bearer unit-test-key"
    decoded = body.decode("utf-8")
    assert "unit-test-key" not in decoded
    assert '"model": "unit-model"' in decoded or '"model":"unit-model"' in decoded
    assert "unit-model-2026" not in decoded


def test_content_json_is_accepted_and_ambiguous_or_http_errors_are_not_successes(monkeypatch):
    monkeypatch.setenv(API_KEY_ENV, "unit-test-key")
    content = json.dumps({"action": "abstain", "reason": "the metric is undefined"})
    ok = {
        "model": "unit-model",
        "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": content}}],
    }
    server, _thread = _server((200, json.dumps(ok), []))
    try:
        port = server.server_address[1]
        endpoint = normalize_endpoint(f"http://127.0.0.1:{port}/v1")
        adapter = OpenAICompatibleAdapter(ModelConfig("unit-model", endpoint, timeout_s=5))
        parsed = adapter.next_action(_request(), deadline=time.monotonic() + 5)
        assert parsed.action["action"] == "abstain"
        assert parsed.usage == {"status": "unknown"}
        ambiguous = {
            "choices": [
                {
                    "message": {
                        "content": content,
                        "tool_calls": [
                            {"function": {"name": "list_assets", "arguments": "{}"}},
                            {"function": {"name": "finish", "arguments": "{}"}},
                        ],
                    }
                }
            ]
        }
        server.reply = (200, json.dumps(ambiguous), [])
        malformed = adapter.next_action(_request(), deadline=time.monotonic() + 5)
        assert malformed.action is None
        assert malformed.error_code == "multiple_tool_calls"
        server.reply = (401, b"no", [])
        before = len(server.seen)
        with pytest.raises(ProviderFailure) as failure:
            adapter.next_action(_request(), deadline=time.monotonic() + 5)
        assert failure.value.code == "provider_http_401"
        assert len(server.seen) == before + 1
    finally:
        server.shutdown()


def test_one_tool_call_beside_reasoning_text_is_a_single_action(monkeypatch):
    monkeypatch.setenv(API_KEY_ENV, "unit-test-key")
    payload = {
        "model": "deepseek-flash",
        "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
        "choices": [
            {
                "finish_reason": "tool_calls",
                "message": {
                    "role": "assistant",
                    "content": "I should list assets before guessing a table.",
                    "reasoning_content": "hidden chain that must not be stored",
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "list_assets", "arguments": "{}"},
                        }
                    ],
                },
            }
        ],
    }

    class Once:
        def exchange(self, **kwargs):
            return 200, json.dumps(payload).encode("utf-8")

    adapter = OpenAICompatibleAdapter(
        ModelConfig("unit-model", "https://example.test/v1/chat/completions", timeout_s=5),
        transport=Once(),
    )
    parsed = adapter.next_action(_request(), deadline=time.monotonic() + 5)
    assert parsed.action == {"action": "call_tool", "name": "list_assets", "arguments": {}}
    assert parsed.usage["total_tokens"] == 3
    stored = json.dumps(parsed.action)
    assert "hidden chain" not in stored
    assert "guessing" not in stored
    finish_payload = {
        "model": "deepseek-flash",
        "usage": {"prompt_tokens": 4, "completion_tokens": 5, "total_tokens": 9},
        "choices": [
            {
                "message": {
                    "content": "not an action",
                    "tool_calls": [
                        {
                            "function": {
                                "name": "finish",
                                "arguments": json.dumps(
                                    {
                                        "claims": [
                                            {
                                                "kind": "cell_value",
                                                "evidence_id": "ev-abcdef123456",
                                                "row_index": 0,
                                                "column_index": 0,
                                                "value": 1,
                                            }
                                        ]
                                    }
                                ),
                            }
                        }
                    ],
                }
            }
        ],
    }

    class FinishOnce:
        def exchange(self, **kwargs):
            return 200, json.dumps(finish_payload).encode("utf-8")

    finished = OpenAICompatibleAdapter(
        ModelConfig("unit-model", "https://example.test/v1/chat/completions", timeout_s=5),
        transport=FinishOnce(),
    ).next_action(_request(), deadline=time.monotonic() + 5)
    assert finished.action["action"] == "finish"
    assert parse_action(finished.action).limitations == ()
    prose = {
        "model": "deepseek-flash",
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        "choices": [{"message": {"content": "I am not sure.", "tool_calls": []}}],
    }

    class Prose:
        def exchange(self, **kwargs):
            return 200, json.dumps(prose).encode("utf-8")

    malformed = OpenAICompatibleAdapter(
        ModelConfig("unit-model", "https://example.test/v1/chat/completions", timeout_s=5),
        transport=Prose(),
    ).next_action(_request(), deadline=time.monotonic() + 5)
    assert malformed.action is None
    assert malformed.usage["total_tokens"] == 2


def test_redirect_is_not_followed_and_oversize_responses_fail(monkeypatch):
    monkeypatch.setenv(API_KEY_ENV, "unit-test-key")
    server, _thread = _server((302, b"", [("Location", "http://127.0.0.1:9/stolen")]))
    try:
        port = server.server_address[1]
        endpoint = normalize_endpoint(f"http://127.0.0.1:{port}/v1")
        adapter = OpenAICompatibleAdapter(
            ModelConfig("unit-model", endpoint, timeout_s=5, max_response_bytes=32)
        )
        with pytest.raises(ProviderFailure) as redirected:
            adapter.next_action(_request(), deadline=time.monotonic() + 5)
        assert redirected.value.code == "provider_http_302"
        assert len(server.seen) == 1
        server.reply = (200, b"x" * 100, [])
        with pytest.raises(ProviderFailure) as oversized:
            adapter.next_action(_request(), deadline=time.monotonic() + 5)
        assert oversized.value.code == "provider_response_too_large"
        assert len(server.seen) == 2
    finally:
        server.shutdown()


def test_scripted_next_tool_depends_on_the_observation():
    receipts = decide(_ready("Discover tables and columns.", _listed("receipts", "main.receipts")))
    lots = decide(_ready("Discover tables and columns.", _listed("inbound_lots", "main.inbound_lots")))
    assert receipts == {"action": "call_tool", "name": "describe_asset", "arguments": {"asset_id": "main.receipts"}}
    assert lots == {"action": "call_tool", "name": "describe_asset", "arguments": {"asset_id": "main.inbound_lots"}}
    assert receipts != lots
    source = (ROOT / "src" / "mini_data_agent" / "agent_loop.py").read_text(encoding="utf-8")
    for token in ("received_units", "qty_in", "receipts", "inbound_lots", "paid_total"):
        assert token not in source


def test_full_scripted_order_follows_observations_not_a_runtime_plan(tmp_path: Path):
    workspace = tmp_path / "workspace"
    create_inventory_fixture(workspace, "inventory-a")
    result = run_agent(
        workspace,
        goal="sum of received_units where receipt_state is completed",
        run_mode="scripted",
        adapter=ScriptedModelAdapter(),
        task_id="task-order",
    )
    trace = json.loads((workspace / result.trace_ref).read_text(encoding="utf-8"))
    assert [
        (item["action"], item["tool_name"], item["skill_id"])
        for item in trace["rounds"]
    ] == [
        ("load_skill", None, "data_discovery"),
        ("load_skill", None, "bounded_analysis"),
        ("call_tool", "list_assets", None),
        ("call_tool", "describe_asset", None),
        ("call_tool", "describe_asset", None),
        ("call_tool", "execute_query", None),
        ("finish", None, None),
    ]
    assert result.status == "completed"
    assert trace["run_mode"] == "scripted"
    assert trace["adapter_label"] == "scripted"


def test_a_different_adapter_changes_the_sequence(tmp_path: Path):
    workspace = tmp_path / "workspace"
    create_fixture(workspace)

    class AbstainFirst:
        label = "custom"

        def next_action(self, request, deadline):
            del request, deadline
            return turn({"action": "abstain", "reason": "stopping before any tool"})

    result = run_agent(
        workspace,
        goal="sum of received_units where receipt_state is completed",
        run_mode="scripted",
        adapter=AbstainFirst(),
        task_id="task-other",
    )
    assert result.status == "needs_verification"
    assert result.evidence_ids == ()
    trace = json.loads((workspace / result.trace_ref).read_text(encoding="utf-8"))
    assert [item["action"] for item in trace["rounds"]] == ["abstain"]


def test_bounds_malformed_actions_provider_failure_and_no_progress(tmp_path: Path):
    workspace = tmp_path / "bounds"
    create_fixture(workspace)

    class Malformed:
        label = "custom"

        def next_action(self, request, deadline):
            del request, deadline
            return turn({"action": "dance"})

    malformed = run_agent(workspace, goal="Discover tables and columns.", run_mode="scripted", adapter=Malformed(), task_id="task-bad")
    assert malformed.status == "budget_exhausted"
    assert malformed.evidence_ids == ()
    bad_trace = json.loads((workspace / malformed.trace_ref).read_text(encoding="utf-8"))
    assert len(bad_trace["rounds"]) == 12
    assert all(item["status"] == "malformed_action" for item in bad_trace["rounds"])

    failed = tmp_path / "failed"
    create_fixture(failed)

    class ThenFail:
        label = "custom"

        def __init__(self) -> None:
            self.calls = 0

        def next_action(self, request, deadline):
            del deadline
            self.calls += 1
            if self.calls == 1:
                return turn({"action": "call_tool", "name": "list_assets", "arguments": {}})
            raise ProviderFailure(
                "provider_http_500",
                request_sha256="c" * 64,
                response_sha256="d" * 64,
                latency_ms=4,
                model_id="unit-model",
            )

    adapter = ThenFail()
    broken = run_agent(failed, goal="Discover tables and columns.", run_mode="scripted", adapter=adapter, task_id="task-down")
    assert broken.status == "run_error"
    assert broken.claims == ()
    assert len(broken.evidence_ids) == 1
    assert adapter.calls == 2
    down_trace = json.loads((failed / broken.trace_ref).read_text(encoding="utf-8"))
    assert [item["status"] for item in down_trace["rounds"]] == ["ok", "provider_http_500"]
    assert "SELECT " not in (failed / broken.trace_ref).read_text(encoding="utf-8")

    stalled = tmp_path / "stalled"
    create_fixture(stalled)

    class Repeat:
        label = "custom"

        def next_action(self, request, deadline):
            del request, deadline
            return turn({"action": "call_tool", "name": "list_assets", "arguments": {}})

    repeated = run_agent(stalled, goal="Discover tables and columns.", run_mode="scripted", adapter=Repeat(), task_id="task-repeat")
    assert repeated.status == "budget_exhausted"
    assert len(repeated.evidence_ids) == 3

    tiny = tmp_path / "tiny"
    create_fixture(tiny)

    class Called:
        def __init__(self) -> None:
            self.calls = 0

        def next_action(self, request, deadline):
            del request, deadline
            self.calls += 1
            raise AssertionError("model was called")

    caller = Called()
    overflow = run_agent(
        tiny,
        goal="Discover tables and columns.",
        run_mode="scripted",
        adapter=caller,
        task_id="task-context",
        budget=checked_budget(max_context_bytes=200),
    )
    assert overflow.status == "needs_verification"
    assert caller.calls == 0
    assert any("narrower query" in item for item in overflow.limitations)


def test_scripted_adapter_is_labeled_scripted():
    result = ScriptedModelAdapter().next_action(_ready("Discover tables and columns.", None), deadline=0)
    assert isinstance(result, ModelTurn)
    assert result.adapter_label == "scripted"
    assert result.model_id == "scripted-model"
    assert result.usage == {"status": "unknown"}
    assert os.environ.get(API_KEY_ENV) != "scripted-model"
