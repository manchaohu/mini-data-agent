from pathlib import Path

from tests.helpers import make_context


def _call(context, gateway, call_id, tool_name, arguments):
    return gateway.dispatch(
        context,
        {
            "call_id": call_id,
            "task_id": context.task.task_id,
            "tool_name": tool_name,
            "arguments": arguments,
        },
    )


def test_malformed_unknown_and_duplicate_calls_are_traced(tmp_path: Path):
    _workspace, context, gateway, _manifest = make_context(tmp_path)
    unknown = _call(context, gateway, "call-unknown", "shell", {})
    extra = gateway.dispatch(
        context,
        {
            "call_id": "call-extra",
            "task_id": context.task.task_id,
            "tool_name": "execute_query",
            "arguments": {"sql": "SELECT 1"},
            "database_path": "/tmp/other.duckdb",
        },
    )
    bad_args = _call(context, gateway, "call-args", "execute_query", {"sql": "SELECT 1", "limit": 1})
    missing = _call(context, gateway, "call-missing", "describe_asset", {})
    first = _call(context, gateway, "call-dup", "list_assets", {})
    second = _call(context, gateway, "call-dup", "list_assets", {})
    assert unknown.status == "rejected" and unknown.error_code == "unknown_tool"
    assert extra.status == "rejected" and extra.error_code == "unknown_field"
    assert bad_args.status == "rejected" and bad_args.error_code == "malformed_arguments"
    assert missing.status == "rejected" and missing.error_code == "malformed_arguments"
    assert first.status == "ok"
    assert second.status == "rejected" and second.error_code == "duplicate_call_id"
    audit = context.audit.read_all()
    by_id = {row["call_id"]: row for row in audit}
    for call_id in ("call-unknown", "call-extra", "call-args", "call-missing", "call-dup"):
        assert call_id in by_id
        assert by_id[call_id]["task_id"] == context.task.task_id
        assert by_id[call_id]["snapshot_id"] == context.snapshot_id
        assert by_id[call_id]["policy_version"] == "p1.0.0"
        assert isinstance(by_id[call_id]["latency_ms"], int)
    duplicate_rows = [row for row in audit if row["call_id"] == "call-dup"]
    assert [row["outcome"] for row in duplicate_rows] == ["ok", "rejected"]
    assert duplicate_rows[1]["error_code"] == "duplicate_call_id"


def test_repeated_malformed_attempts_exhaust_the_budget(tmp_path: Path):
    from mini_data_agent.contracts import Budget

    _workspace, context, gateway, _manifest = make_context(
        tmp_path,
        budget=Budget(2, 10, 100_000, 5_000, 2),
    )
    first = gateway.dispatch(
        context,
        {"call_id": "bad-1", "task_id": context.task.task_id, "tool_name": "shell", "arguments": {}},
    )
    second = gateway.dispatch(
        context,
        {"call_id": "bad-2", "task_id": context.task.task_id, "tool_name": "shell", "arguments": {}},
    )
    third = gateway.dispatch(
        context,
        {"call_id": "bad-3", "task_id": context.task.task_id, "tool_name": "shell", "arguments": {}},
    )
    assert first.status == "rejected" and first.error_code == "unknown_tool"
    assert second.status == "rejected" and second.error_code == "unknown_tool"
    assert third.status == "budget_exhausted"
    assert context.meter.calls_used == 2
    assert context.meter.steps_used == 2
    assert [row["call_id"] for row in context.audit.read_all()] == ["bad-1", "bad-2", "bad-3"]
