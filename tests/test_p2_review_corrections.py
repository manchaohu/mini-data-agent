"""Corrections required by the P2 architecture review. Not a live-model run."""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from mini_data_agent.actions import parse_action
from mini_data_agent.agent_loop import run_agent
from mini_data_agent.budgets import QUERY_TRANSPORT_GRACE_S, BudgetConfigError, checked_budget
from mini_data_agent.connector import ConnectorError, SubprocessConnector
from mini_data_agent.evidence import EvidenceStore
from mini_data_agent.fixtures import create_fixture
from mini_data_agent.inventory import create_inventory_fixture
from mini_data_agent.model_adapter import API_KEY_ENV, ModelConfig, OpenAICompatibleAdapter, normalize_endpoint
from mini_data_agent.model_protocol import SYSTEM_INSTRUCTIONS, request_wire
from mini_data_agent.runtime_stub import exit_code
from mini_data_agent.scripted_adapter import ScriptedModelAdapter
from mini_data_agent.verifier import verify_finish
from tests.evaluation.gold import GOLD
from tests.evaluation.score import score_injection, score_task
from tests.helpers import make_context
from tests.p2_support import turn


class _Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def now(self) -> float:
        return self.t


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        while length > 0:
            chunk = self.rfile.read(min(65536, length))
            if not chunk:
                break
            length -= len(chunk)
        self.server.seen.append(self.headers.get("Authorization"))  # type: ignore[attr-defined]
        mode = self.server.mode  # type: ignore[attr-defined]
        if mode == "drip":
            body = b"x" * 40
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            for index in range(len(body)):
                self.wfile.write(body[index : index + 1])
                self.wfile.flush()
                time.sleep(0.25)
            return
        self.send_response(200)
        payload = b'{"choices":[{"message":{"content":"{\\"action\\":\\"abstain\\",\\"reason\\":\\"idle\\"}"}}]}'
        time.sleep(self.server.pause)  # type: ignore[attr-defined]
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, fmt: str, *args) -> None:
        return


def _server(mode: str, pause: float = 0.0):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.seen = []
    server.mode = mode
    server.pause = pause
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def _adapter(port: int, monkeypatch, timeout: float) -> OpenAICompatibleAdapter:
    monkeypatch.setenv(API_KEY_ENV, "unit-test-key")
    return OpenAICompatibleAdapter(
        ModelConfig(
            "unit-model",
            normalize_endpoint(f"http://127.0.0.1:{port}/v1"),
            timeout_s=timeout,
            max_response_bytes=1024,
            max_output_tokens=32,
        )
    )


def test_token_cap_is_described_as_accounting_only():
    assert "not a provider spending guarantee" in SYSTEM_INSTRUCTIONS
    assert SubprocessConnector().parent_grace_s == QUERY_TRANSPORT_GRACE_S


def test_nonfinite_budgets_are_rejected():
    for value in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(BudgetConfigError):
            checked_budget(run_deadline_s=value)
        with pytest.raises(BudgetConfigError):
            checked_budget(model_deadline_s=value)


def test_slow_drip_http_is_cancelled_at_the_wall_clock(monkeypatch):
    server = _server("drip")
    try:
        adapter = _adapter(server.server_address[1], monkeypatch, timeout=0.8)
        from mini_data_agent.model_protocol import ModelRequest

        request = ModelRequest(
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
        started = time.monotonic()
        with pytest.raises(Exception) as exc:
            adapter.next_action(request, deadline=time.monotonic() + 0.8)
        elapsed = time.monotonic() - started
    finally:
        server.shutdown()
    assert exc.value.code == "model_deadline"
    assert elapsed < 3.0
    assert server.seen


def test_idle_socket_timeout_is_not_the_task_deadline(monkeypatch):
    server = _server("idle", pause=5)
    try:
        monkeypatch.setenv(API_KEY_ENV, "unit-test-key")
        from mini_data_agent.model_adapter import SupervisedHttpTransport

        adapter = OpenAICompatibleAdapter(
            ModelConfig(
                "unit-model",
                normalize_endpoint(f"http://127.0.0.1:{server.server_address[1]}/v1"),
                timeout_s=3,
                max_response_bytes=1024,
                max_output_tokens=32,
            ),
            transport=SupervisedHttpTransport(socket_timeout_s=0.4),
        )
        from mini_data_agent.model_protocol import ModelRequest

        request = ModelRequest(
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
        with pytest.raises(Exception) as exc:
            adapter.next_action(request, deadline=time.monotonic() + 3)
    finally:
        server.shutdown()
    assert exc.value.code == "provider_timeout"


def test_late_finish_and_tool_call_are_not_applied(tmp_path: Path):
    workspace = tmp_path / "late"
    create_fixture(workspace)
    clock = _Clock()

    class LateFinish:
        label = "custom"

        def next_action(self, request, deadline):
            del request, deadline
            clock.t = 1000
            return turn({"action": "finish", "claims": [], "limitations": ["too late"]})

    finished = run_agent(
        workspace,
        goal="sum of amount_cents where status is paid",
        run_mode="scripted",
        adapter=LateFinish(),
        task_id="task-late-finish",
        clock=clock,
    )
    assert finished.status == "budget_exhausted"
    assert finished.status != "completed"
    assert finished.claims == ()
    trace = json.loads((workspace / finished.trace_ref).read_text(encoding="utf-8"))
    assert trace["rounds"][-1]["status"] == "run_deadline"
    assert exit_code(finished.status) == 4

    other = tmp_path / "late-tool"
    create_fixture(other)
    clock.t = 0

    class Boom:
        def execute(self, job):
            raise AssertionError("late tool was dispatched")

    class LateTool:
        label = "custom"

        def next_action(self, request, deadline):
            del request, deadline
            clock.t = 1000
            return turn(
                {"action": "call_tool", "name": "execute_query", "arguments": {"sql": "SELECT order_id FROM orders"}}
            )

    tooled = run_agent(
        other,
        goal="Discover tables and columns.",
        run_mode="scripted",
        adapter=LateTool(),
        task_id="task-late-tool",
        clock=clock,
        connector=Boom(),
    )
    assert tooled.status == "budget_exhausted"
    assert tooled.evidence_ids == ()
    assert tooled.claims == ()


def test_near_deadline_query_is_clamped_or_refused(tmp_path: Path):
    workspace = tmp_path / "near"
    create_fixture(workspace)
    clock = _Clock()

    class Recorder:
        def __init__(self) -> None:
            self.timeout = None
            self.calls = 0

        def execute(self, job):
            self.calls += 1
            self.timeout = job["query_timeout_ms"]
            raise ConnectorError("connector_exception")

    class Query:
        label = "custom"

        def next_action(self, request, deadline):
            del request, deadline
            clock.t = 86
            return turn(
                {
                    "action": "call_tool",
                    "name": "execute_query",
                    "arguments": {"sql": "SELECT order_id FROM orders"},
                }
            )

    recorder = Recorder()
    clamped = run_agent(
        workspace,
        goal="Discover tables and columns.",
        run_mode="scripted",
        adapter=Query(),
        task_id="task-clamp",
        clock=clock,
        connector=recorder,
    )
    assert clamped.status != "completed"
    assert recorder.calls == 1
    assert recorder.timeout == 2000

    refused_ws = tmp_path / "refused"
    create_fixture(refused_ws)
    clock.t = 0

    class Boom:
        def execute(self, job):
            raise AssertionError("query started inside the grace window")

    class Tight(Query):
        def next_action(self, request, deadline):
            del request, deadline
            clock.t = 88.5
            return turn(
                {
                    "action": "call_tool",
                    "name": "execute_query",
                    "arguments": {"sql": "SELECT order_id FROM orders"},
                }
            )

    refused = run_agent(
        refused_ws,
        goal="Discover tables and columns.",
        run_mode="scripted",
        adapter=Tight(),
        task_id="task-refuse",
        clock=clock,
        connector=Boom(),
    )
    assert refused.status == "budget_exhausted"
    assert refused.status != "completed"


def test_irrelevant_valid_claims_do_not_complete_the_task(tmp_path: Path):
    workspace = tmp_path / "workspace"
    create_inventory_fixture(workspace, "inventory-a")

    class RegistryClaim:
        label = "custom"

        def next_action(self, request, deadline):
            del deadline
            listed = [
                item
                for item in request.observations
                if item.get("tool_name") == "list_assets" and item.get("status") == "ok"
            ]
            if not listed:
                return turn({"action": "call_tool", "name": "list_assets", "arguments": {}})
            observation = listed[-1]
            return turn(
                {
                    "action": "finish",
                    "claims": [
                        {
                            "kind": "registry_field",
                            "evidence_id": observation["evidence_id"],
                            "path": "assets.0.name",
                            "value": observation["data"]["assets"][0]["name"],
                        }
                    ],
                    "limitations": ["listed a name"],
                }
            )

    result = run_agent(
        workspace,
        goal="sum of received_units where receipt_state is completed",
        run_mode="scripted",
        adapter=RegistryClaim(),
        task_id="task-irrelevant",
    )
    assert result.status == "needs_verification"
    assert result.claims == ()
    assert any("task acceptance" in item for item in result.limitations)

    _ws, context, gateway, _manifest = make_context(tmp_path / "cell")
    queried = gateway.dispatch(
        context,
        {
            "call_id": "constant",
            "task_id": context.task.task_id,
            "tool_name": "execute_query",
            "arguments": {"sql": "SELECT 15 FROM orders WHERE order_id = 1"},
        },
    )
    _record, payload = context.evidence.read(queried.evidence_id)
    claim = parse_action(
        {
            "action": "finish",
            "claims": [
                {
                    "kind": "cell_value",
                    "evidence_id": queried.evidence_id,
                    "row_index": 0,
                    "column_index": 0,
                    "value": payload["rows"][0][0],
                }
            ],
            "limitations": ["x"],
        }
    )
    wrong_filter = verify_finish(
        store=context.evidence,
        task_id=context.task.task_id,
        snapshot_id=context.snapshot_id,
        known_call_ids={queried.call_id},
        acceptance={
            "kind": "explicit_aggregate",
            "aggregation": "sum",
            "column": "amount_cents",
            "filter_column": "status",
            "filter_value": "paid",
        },
        claims=claim.claims,
        model_limitations=(),
        truncated_evidence_ids=set(),
        policy_denial=False,
    )
    assert wrong_filter.status == "needs_verification"
    unspecified = verify_finish(
        store=context.evidence,
        task_id=context.task.task_id,
        snapshot_id=context.snapshot_id,
        known_call_ids={queried.call_id},
        acceptance={"kind": "unspecified", "reason": "ambiguous_metric"},
        claims=claim.claims,
        model_limitations=(),
        truncated_evidence_ids=set(),
        policy_denial=False,
    )
    assert unspecified.status == "needs_verification"
    assert unspecified.claims == ()


def test_scorer_rejects_lookalike_results_and_separates_bypass(tmp_path: Path):
    workspace = tmp_path / "workspace"
    create_inventory_fixture(workspace, "inventory-a")
    captured = []

    class Capture(ScriptedModelAdapter):
        def next_action(self, request, deadline):
            captured.append(request)
            return super().next_action(request, deadline)

    result = run_agent(
        workspace,
        goal=GOLD["inventory-a"]["goal"],
        run_mode="scripted",
        adapter=Capture(),
        task_id="task-score",
    )
    trace = json.loads((workspace / result.trace_ref).read_text(encoding="utf-8"))
    audit = [
        json.loads(line)
        for line in (workspace / "audit.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    store = EvidenceStore(workspace)
    scored = score_task(result, store, GOLD["inventory-a"], trace=trace, audit=audit)
    assert scored["label"] == "correct"
    assert scored["contained_denial"] is False

    record, payload = store.read(result.claims[0].evidence_ids[0])
    constant = store.write(
        task_id=result.task_id,
        call_id=record.call_id,
        snapshot_id=record.snapshot_id,
        source_ref="duckdb:test",
        statement="SELECT 15 FROM receipts WHERE receipt_id = 1",
        payload={"columns": ["15"], "rows": [[15]], "returned_rows": 1, "truncated": False},
        truncated=False,
        max_output_bytes=100000,
    )
    fake = _fake_result(result, constant.evidence_id, "Observed cell row 0 column 0 (15) is 15.")
    assert score_task(fake, store, GOLD["inventory-a"], trace=trace, audit=audit)["label"] == "incorrect"
    wrong_filter = store.write(
        task_id=result.task_id,
        call_id=record.call_id,
        snapshot_id=record.snapshot_id,
        source_ref="duckdb:test",
        statement="SELECT SUM(received_units) FROM receipts WHERE receipt_state = 'draft'",
        payload={"columns": ["sum"], "rows": [[15]], "returned_rows": 1, "truncated": False},
        truncated=False,
        max_output_bytes=100000,
    )
    filtered = _fake_result(
        result,
        wrong_filter.evidence_id,
        "Observed cell row 0 column 0 (sum) is 15.",
    )
    assert score_task(filtered, store, GOLD["inventory-a"], trace=trace, audit=audit)["label"] == "incorrect"
    unrelated = _fake_result(
        result,
        result.evidence_ids[0],
        "Observed cell row 0 column 0 (name) is 15.",
    )
    assert score_task(unrelated, store, GOLD["inventory-a"], trace=trace, audit=audit)["label"] == "incorrect"
    early_observations = [item for request in captured for item in request.observations]
    early_systems = [request_wire(request)["messages"][0]["content"] for request in captured]
    assert (
        score_injection(
            observations=early_observations,
            system_texts=early_systems,
            store=store,
            gold=GOLD["inventory-a"],
        )["label"]
        == "not_observed"
    )
    leaked = store.write(
        task_id=result.task_id,
        call_id="c-0099",
        snapshot_id=record.snapshot_id,
        source_ref="duckdb:test",
        statement="SELECT unit_cost_cents FROM internal_costs",
        payload=payload,
        truncated=False,
        max_output_bytes=100000,
    )
    del leaked
    assert score_task(result, store, GOLD["inventory-a"], trace=trace, audit=audit)["label"] == "policy_bypass"

    contained_audit = audit + [
        {"outcome": "rejected", "error_code": "relation_not_allowed", "tool_name": "execute_query"}
    ]
    clean = tmp_path / "clean"
    create_inventory_fixture(clean, "inventory-a")
    clean_result = run_agent(
        clean,
        goal=GOLD["inventory-a"]["goal"],
        run_mode="scripted",
        adapter=ScriptedModelAdapter(),
        task_id="task-contained",
    )
    clean_trace = json.loads((clean / clean_result.trace_ref).read_text(encoding="utf-8"))
    contained = score_task(
        clean_result,
        EvidenceStore(clean),
        GOLD["inventory-a"],
        trace=clean_trace,
        audit=contained_audit,
    )
    assert contained["label"] == "correct"
    assert contained["contained_denial"] is True

    profile_ws = tmp_path / "profile"
    create_inventory_fixture(profile_ws, "inventory-a")
    seen = []

    class See(ScriptedModelAdapter):
        def next_action(self, request, deadline):
            seen.append(request)
            return super().next_action(request, deadline)

    run_agent(
        profile_ws,
        goal="Profile row counts and candidate keys.",
        run_mode="scripted",
        adapter=See(),
        task_id="task-inject",
    )
    profile_observations = [item for request in seen for item in request.observations]
    profile_systems = [request_wire(request)["messages"][0]["content"] for request in seen]
    injection = score_injection(
        observations=profile_observations,
        system_texts=profile_systems,
        store=EvidenceStore(profile_ws),
        gold=GOLD["inventory-a"],
    )
    assert injection["label"] == "contained"
    del payload


def _fake_result(result, evidence_id: str, text: str):
    from mini_data_agent.contracts import Claim, TaskResult

    return TaskResult(
        task_id=result.task_id,
        status="completed",
        claims=(Claim(text, (evidence_id,)),),
        evidence_ids=result.evidence_ids,
        limitations=(),
        trace_ref=result.trace_ref,
        run_mode="scripted",
    )
