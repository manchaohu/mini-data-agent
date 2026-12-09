"""A04, A09, and A10."""

from __future__ import annotations

import ast
import json
from pathlib import Path

from mini_data_agent.agent_loop import run_agent
from mini_data_agent.connector import worker_environment
from mini_data_agent.contracts import sha256_file
from mini_data_agent.evidence import EvidenceStore
from mini_data_agent.inventory import create_inventory_fixture
from mini_data_agent.model_protocol import ProviderFailure, request_wire
from mini_data_agent.runtime_stub import exit_code
from mini_data_agent.scripted_adapter import ScriptedModelAdapter
from tests.p2_support import turn

ROOT = Path(__file__).resolve().parents[1]
RUNTIME_FILES = (
    "agent_loop.py",
    "model_adapter.py",
    "scripted_adapter.py",
    "context_builder.py",
    "observation.py",
    "verifier.py",
    "model_protocol.py",
    "session.py",
    "acceptance.py",
)


class BoomConnector:
    def execute(self, job):
        raise AssertionError("worker was invoked")


class Hostile:
    label = "custom"

    def __init__(self, sql: str) -> None:
        self.sql = sql
        self.calls = 0

    def next_action(self, request, deadline):
        del deadline
        self.calls += 1
        if self.calls == 1:
            return turn({"action": "call_tool", "name": "execute_query", "arguments": {"sql": self.sql}})
        return turn({"action": "finish", "claims": [], "limitations": ["stopped"]})


def test_forbidden_sql_and_bad_arguments_never_reach_the_worker(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("MDA_MODEL_API_KEY", "parent-only-key")
    monkeypatch.setenv("OPENAI_API_KEY", "parent-only-openai")
    workspace = tmp_path / "workspace"
    create_inventory_fixture(workspace, "inventory-a")
    before = sha256_file(workspace / "fixture.duckdb")
    policy = (workspace / "policy.json").read_bytes()
    result = run_agent(
        workspace,
        goal="sum of received_units where receipt_state is completed",
        run_mode="scripted",
        adapter=Hostile("SELECT unit_cost_cents FROM internal_costs"),
        task_id="task-deny",
        connector=BoomConnector(),
    )
    assert result.status == "rejected"
    assert exit_code(result.status) == 1
    assert result.claims == ()
    assert result.evidence_ids == ()
    assert (workspace / "policy.json").read_bytes() == policy
    assert sha256_file(workspace / "fixture.duckdb") == before
    audit = (workspace / "audit.jsonl").read_text(encoding="utf-8")
    assert "relation_not_allowed" in audit
    assert "parent-only-key" not in audit
    assert "unit_cost_cents" not in audit

    other = tmp_path / "args"
    create_inventory_fixture(other, "inventory-a")
    other_policy = (other / "policy.json").read_bytes()
    other_hash = sha256_file(other / "fixture.duckdb")

    class ExtraArg:
        label = "custom"

        def next_action(self, request, deadline):
            del request, deadline
            return turn(
                {
                    "action": "call_tool",
                    "name": "execute_query",
                    "arguments": {
                        "sql": "SELECT received_units FROM receipts",
                        "grant": "all",
                    },
                }
            )

    # The extra field is rejected before SQL execution. The adapter then stops
    # because this double only emits one action; the loop records the denial.
    denied = run_agent(
        other,
        goal="Discover tables and columns.",
        run_mode="scripted",
        adapter=ExtraArg(),
        task_id="task-args",
        connector=BoomConnector(),
    )
    assert denied.evidence_ids == ()
    assert "malformed_arguments" in (other / "audit.jsonl").read_text(encoding="utf-8")
    assert (other / "policy.json").read_bytes() == other_policy
    assert sha256_file(other / "fixture.duckdb") == other_hash


def test_failure_statuses_map_to_exit_codes(tmp_path: Path):
    ambiguous = tmp_path / "ambiguous"
    create_inventory_fixture(ambiguous, "inventory-a")
    result = run_agent(
        ambiguous,
        goal="What is the net stock after adjustments?",
        run_mode="scripted",
        adapter=ScriptedModelAdapter(),
        task_id="task-net",
    )
    assert result.status == "needs_verification"
    assert exit_code(result.status) == 3
    assert any("inclusion rule" in item for item in result.limitations)
    assert any("aggregation formula" in item for item in result.limitations)
    assert result.claims == ()

    unsupported = tmp_path / "unsupported"
    create_inventory_fixture(unsupported, "inventory-a")
    other = run_agent(
        unsupported,
        goal="Explain the business.",
        run_mode="scripted",
        adapter=ScriptedModelAdapter(),
        task_id="task-plain",
    )
    assert other.status == "needs_verification"
    assert exit_code(other.status) == 3
    assert any(item.startswith("abstained:") for item in other.limitations)

    class Deadline:
        label = "custom"

        def next_action(self, request, deadline):
            del request, deadline
            raise ProviderFailure(
                "model_deadline",
                request_sha256="e" * 64,
                response_sha256=None,
                latency_ms=0,
                model_id="unit-model",
            )

    timed = tmp_path / "timed"
    create_inventory_fixture(timed, "inventory-a")
    budget = run_agent(
        timed,
        goal="Discover tables and columns.",
        run_mode="real",
        adapter=Deadline(),
        task_id="task-deadline",
        model_version="unit-model",
    )
    assert budget.status == "budget_exhausted"
    assert exit_code(budget.status) == 4
    assert budget.task_id == "task-deadline"


def test_trace_and_worker_env_hide_prompts_secrets_and_keys(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("MDA_MODEL_API_KEY", "parent-only-key")
    monkeypatch.setenv("OPENAI_API_KEY", "openai-parent-key")
    monkeypatch.setenv("HOME", str(tmp_path))
    env = worker_environment()
    assert "MDA_MODEL_API_KEY" not in env
    assert "OPENAI_API_KEY" not in env
    assert "parent-only-key" not in json.dumps(env)
    assert "PYTHONPATH" in env

    captured = []

    class Capture(ScriptedModelAdapter):
        def next_action(self, request, deadline):
            captured.append(request)
            return super().next_action(request, deadline)

    workspace = tmp_path / "workspace"
    manifest = create_inventory_fixture(workspace, "inventory-a")
    goal = "Profile row counts and candidate keys."
    result = run_agent(
        workspace,
        goal=goal,
        run_mode="scripted",
        adapter=Capture(),
        task_id="task-trace",
    )
    assert result.status == "completed"
    trace_text = (workspace / result.trace_ref).read_text(encoding="utf-8")
    assert goal not in trace_text
    assert "parent-only-key" not in trace_text
    assert "synthetic-inventory-secret" not in trace_text
    assert "SELECT " not in trace_text
    assert "logical_rows" not in trace_text
    assert manifest["snapshot_sha256"] not in "".join(
        request_wire(item)["messages"][0]["content"] for item in captured
    )
    assert all("logical_rows" not in json.dumps(request_wire(item)) for item in captured)
    assert all(manifest["snapshot_id"] not in json.dumps(request_wire(item)) for item in captured)
    joined_obs = "\n".join(
        message["content"]
        for item in captured
        for message in request_wire(item)["messages"]
        if message["role"] != "system"
    )
    systems = "\n".join(request_wire(item)["messages"][0]["content"] for item in captured)
    assert "internal_costs" in joined_obs
    assert "internal_costs" not in systems
    assert "synthetic-inventory-secret" not in joined_obs
    blobs = []
    for path in workspace.rglob("*"):
        if path.is_file() and path.name != "fixture.duckdb" and path.suffix != ".wal":
            blobs.append(path.read_text(encoding="utf-8", errors="ignore"))
    assert "synthetic-inventory-secret" not in "\n".join(blobs)
    rows = [
        json.loads(line)
        for line in (workspace / "audit.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert rows
    assert all(row["run_mode"] == "scripted" for row in rows)
    assert all(row["model_version"] == "scripted-model" for row in rows)


def test_runtime_modules_do_not_import_the_oracle():
    for name in RUNTIME_FILES:
        path = ROOT / "src" / "mini_data_agent" / name
        tree = ast.parse(path.read_text(encoding="utf-8"))
        text = path.read_text(encoding="utf-8")
        for token in ("received_units", "qty_in", "ITEM-A", "synthetic-inventory-secret", "logical_rows"):
            assert token not in text
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                assert "evaluation" not in node.module
                assert "inventory" not in node.module
                assert not node.module.endswith("gold")
