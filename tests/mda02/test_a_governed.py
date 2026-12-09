"""MDA-02 A: the governed query path adds no permission (V01, V06 security probes)."""

from __future__ import annotations


import pytest

from mini_data_agent.app.session import AppSession
from mini_data_agent.budgets import HARD_MAX_OUTPUT_BYTES, HARD_MAX_ROWS
from mini_data_agent.mcp_adapter.service import TOOL_NAMES
from mini_data_agent.pro.query import KIND_ADVISOR, GovernedQuery, Statement
from mini_data_agent.tools import PLAN_MODES, ToolRegistry, tool_schemas


def test_mcp_surface_and_model_tool_schemas_are_unchanged():
    assert TOOL_NAMES == (
        "data_agent_list_assets",
        "data_agent_describe_asset",
        "data_agent_profile_asset",
        "data_agent_inspect_relationship",
        "data_agent_get_semantics",
        "data_agent_compute_metric",
    )
    advertised = {s["name"] for kind in (None, {"kind": "candidate"}, {"kind": "metric"}) for s in tool_schemas(kind)}
    assert "plan_query" not in advertised
    assert advertised <= {"list_assets", "describe_asset", "profile_asset", "execute_query", "inspect_relationship", "get_semantics", "compute_metric"}


def test_queries_run_through_the_gateway_with_hash_checked_evidence(retail_dq):
    q = GovernedQuery(retail_dq.session())
    out = q.run_one(Statement("SELECT COUNT(*) AS n, COUNT(customer_id) AS c FROM main.orders", label="t"))
    assert out.complete and out.evidence_id and out.task_id
    n = len(retail_dq.csv("orders"))
    assert out.records() == [{"n": n, "c": sum(1 for r in retail_dq.csv("orders") if r["customer_id"] != "")}]
    session = retail_dq.session()
    from mini_data_agent.app.evidence import load_run

    run = load_run(session.root, task_id=out.task_id, trace_ref=f"traces/{out.task_id}.json", evidence_ids=[out.evidence_id], snapshot_id=session.snapshot_id)
    assert run.all_verified and run.evidence and run.audit


@pytest.mark.parametrize(
    "sql,code",
    [
        ("SELECT * FROM main.internal_notes", "relation_not_allowed"),
        ("SELECT 1 FROM main.orders; DELETE FROM main.orders", "multi_statement"),
        ("DELETE FROM main.orders", "unsupported_syntax"),
        ("INSERT INTO main.orders SELECT * FROM main.orders", "unsupported_syntax"),
        ("COPY main.orders TO 'x.csv'", "unsupported_syntax"),
        ("SELECT * FROM read_csv('/etc/passwd')", "table_function"),
        ("SELECT * FROM information_schema.tables", "system_relation"),
        ("SELECT evil(order_id) FROM main.orders", "unknown_function"),
    ],
)
def test_gate_denials_are_not_executed(retail_dq, sql, code):
    q = GovernedQuery(retail_dq.session())
    out = q.run_one(Statement(sql))
    assert out.status == "rejected" and out.code == code and out.rows == []


def test_known_gate_limitation_g1_and_or_are_refused_and_not_widened(retail_dq):
    """G1: the kernel gate rejects AND/OR. This stage does not change that; the test pins it so a silent gate change is noticed."""

    q = GovernedQuery(retail_dq.session())
    out = q.run_one(Statement("SELECT COUNT(*) AS n FROM main.orders WHERE status = 'completed' AND region = 'east'"))
    assert out.status == "rejected" and out.code == "unknown_function"


def test_plan_query_needs_the_trusted_task_kind(retail_dq):
    session = retail_dq.session()
    plain = GovernedQuery(session)  # kind app_analysis
    out = plain.run_one(Statement("SELECT order_id FROM main.orders", tool="plan_query", mode="explain"))
    assert out.status == "needs_verification" and out.code == "unknown_tool"
    advisor = GovernedQuery(session, kind=KIND_ADVISOR)
    ok = advisor.run_one(Statement("SELECT order_id FROM main.orders", tool="plan_query", mode="describe"))
    assert ok.ok and ok.payload["columns"] == [{"name": "order_id", "type": "BIGINT"}]


def test_plan_query_still_applies_the_sql_gate_and_fixed_modes(retail_dq):
    advisor = GovernedQuery(retail_dq.session(), kind=KIND_ADVISOR)
    denied = advisor.run_one(Statement("DELETE FROM main.orders", tool="plan_query", mode="explain"))
    assert denied.status == "rejected"
    bad_mode = advisor.run_one(Statement("SELECT 1 FROM main.orders", tool="plan_query", mode="explain; DROP TABLE x"))
    assert bad_mode.status == "needs_verification" and bad_mode.code == "malformed_arguments"
    assert PLAN_MODES == ("describe", "explain", "analyze")
    assert ToolRegistry().known("plan_query")


def test_analyze_runs_read_only_and_leaves_the_snapshot_unchanged(retail_dq):
    session = retail_dq.session()
    before = session.snapshot_id
    advisor = GovernedQuery(session, kind=KIND_ADVISOR)
    out = advisor.run_one(Statement("SELECT region AS r, COUNT(*) AS n FROM main.orders GROUP BY region", tool="plan_query", mode="analyze"))
    assert out.ok and "Total Time" in out.payload["plan_text"] and out.payload["worker_elapsed_ms"] > 0
    from mini_data_agent.app.workspace import summarize

    assert summarize(retail_dq.workspace).snapshot_id == before


def test_ceilings_are_the_kernel_ceilings_and_cannot_be_raised(retail_dq):
    session = retail_dq.session()
    assert session.config.budget.max_rows == 1000 == HARD_MAX_ROWS
    assert session.config.budget.max_output_bytes == HARD_MAX_OUTPUT_BYTES
    from mini_data_agent.app import AppError

    with pytest.raises(AppError):
        AppSession.open(retail_dq.workspace, budget={"max_rows": 5000})


def test_statement_budget_stops_further_statements_without_running_them(retail_dq):
    q = GovernedQuery(retail_dq.session(), statement_budget=2)
    outs = q.run([Statement("SELECT COUNT(*) AS n FROM main.orders") for _ in range(4)])
    assert [o.status for o in outs] == ["ok", "ok", "budget_exhausted", "budget_exhausted"]
    assert q.used == 2


def test_oversized_result_is_marked_truncated_and_never_complete(retail_dq):
    q = GovernedQuery(retail_dq.session())
    out = q.run_one(Statement("SELECT order_id, customer_id, status, region FROM main.orders ORDER BY order_id"))
    assert out.ok and out.truncated and not out.complete


def test_a_changed_workspace_binding_stops_the_run(retail_dq, tmp_path):
    import shutil

    from mini_data_agent.app import AppError

    root = tmp_path / "copy"
    shutil.copytree(retail_dq.workspace, root, symlinks=True)
    session = AppSession.open(root, budget={"max_rows": 1000})
    policy = root / "policy.json"
    policy.write_text(policy.read_text() + " ")
    policy.chmod(0o600)
    with pytest.raises(AppError) as err:
        GovernedQuery(session).run_one(Statement("SELECT COUNT(*) AS n FROM main.orders"))
    assert err.value.code == "binding_changed"
