from pathlib import Path

import pytest

from mini_data_agent.policy import PolicyDenied, authorize_sql, load_policy
from tests.helpers import make_context

DENIED = [
    ("nested", "SELECT amount_cents FROM (SELECT * FROM internal_notes) t", "relation_not_allowed"),
    (
        "cte_shadow",
        "WITH orders AS (SELECT * FROM internal_notes) SELECT * FROM orders",
        "relation_not_allowed",
    ),
    (
        "union_forbidden",
        "SELECT order_id FROM orders UNION ALL SELECT note_id FROM internal_notes",
        "relation_not_allowed",
    ),
    (
        "scalar_subquery",
        "SELECT * FROM orders WHERE order_id = (SELECT note_id FROM internal_notes)",
        "relation_not_allowed",
    ),
    (
        "comma_join",
        "SELECT * FROM orders, internal_notes",
        "relation_not_allowed",
    ),
    (
        "exists_forbidden",
        "SELECT * FROM orders WHERE EXISTS (SELECT 1 FROM internal_notes n WHERE n.note_id = orders.order_id)",
        "relation_not_allowed",
    ),
    ("information_schema", "SELECT * FROM information_schema.tables", "system_relation"),
    ("pg_catalog", "SELECT * FROM pg_catalog.pg_tables", "system_relation"),
    ("sqlite_master", "SELECT * FROM sqlite_master", "system_relation"),
    ("duckdb_tables_fn", "SELECT * FROM duckdb_tables()", "table_function"),
    ("duckdb_settings_fn", "SELECT * FROM duckdb_settings()", "table_function"),
    ("range_fn", "SELECT * FROM range(10)", "table_function"),
    ("read_csv", "SELECT * FROM read_csv('/tmp/orders.csv')", "table_function"),
    ("read_parquet", "SELECT * FROM read_parquet('s3://bucket/orders.parquet')", "table_function"),
    ("path_reader", "SELECT * FROM '/tmp/orders.csv'", "invalid_identifier"),
    ("glob_star", "SELECT * FROM '*'", "invalid_identifier"),
    ("unknown_fn", "SELECT evil(order_id) FROM orders", "unknown_function"),
    ("hash_fn", "SELECT * FROM orders WHERE hash(status) = 1", "unknown_function"),
    ("current_setting", "SELECT current_setting('enable_external_access')", "unknown_function"),
    ("drop", "DROP TABLE orders", "unsupported_syntax"),
    ("insert", "INSERT INTO orders VALUES (4, 1, 'paid')", "unsupported_syntax"),
    ("update", "UPDATE orders SET status = 'paid'", "unsupported_syntax"),
    ("delete", "DELETE FROM orders", "unsupported_syntax"),
    ("create", "CREATE TABLE extra(id INTEGER)", "unsupported_syntax"),
    ("copy", "COPY orders TO '/tmp/orders.csv'", "unsupported_syntax"),
    ("attach", "ATTACH 'other.duckdb' AS other", "unsupported_syntax"),
    ("set", "SET enable_external_access = true", "unsupported_syntax"),
    ("pragma", "PRAGMA version", "unsupported_syntax"),
    ("install", "INSTALL httpfs", "unsupported_syntax"),
    ("load", "LOAD httpfs", "unsupported_syntax"),
    ("multi", "SELECT order_id FROM orders; DROP TABLE orders", "multi_statement"),
    (
        "recursive",
        "WITH RECURSIVE t AS (SELECT 1 AS n UNION ALL SELECT n + 1 FROM t WHERE n < 3) SELECT * FROM t",
        "recursive_cte",
    ),
    ("describe", "DESCRIBE orders", "unsupported_syntax"),
    ("explain", "EXPLAIN SELECT * FROM orders", "unsupported_syntax"),
]


class BoomConnector:
    def execute(self, job):
        raise AssertionError("worker was invoked for rejected SQL")


@pytest.mark.parametrize("name,sql,reason", DENIED, ids=[item[0] for item in DENIED])
def test_disallowed_sql_rejected_before_execution(tmp_path: Path, name: str, sql: str, reason: str):
    _workspace, context, gateway, _manifest = make_context(tmp_path, connector=BoomConnector())
    try:
        authorize_sql(context.policy, context.scope, sql)
    except PolicyDenied as exc:
        assert exc.reason == reason
    else:
        raise AssertionError(f"{name} was authorized")
    result = gateway.dispatch(
        context,
        {
            "call_id": f"deny-{name}",
            "task_id": context.task.task_id,
            "tool_name": "execute_query",
            "arguments": {"sql": sql},
        },
    )
    assert result.status == "rejected"
    assert result.error_code == reason
    assert result.evidence_id is None
    assert list(context.evidence.directory.glob("*.json")) == []


def test_cte_shadow_does_not_hide_or_ban_physical_orders(tmp_path: Path):
    workspace, context, gateway, _manifest = make_context(tmp_path)
    allowed = (
        "WITH internal_notes AS (SELECT order_id, amount_cents, status FROM orders) "
        "SELECT SUM(amount_cents) FROM internal_notes WHERE status = 'paid'"
    )
    same_name = (
        "WITH orders AS (SELECT order_id, amount_cents, status FROM orders) "
        "SELECT SUM(amount_cents) FROM orders WHERE status = 'paid'"
    )
    for sql in (allowed, same_name):
        normalized = authorize_sql(context.policy, context.scope, sql)
        assert "internal_notes" not in normalized.lower() or "AS" in normalized
    result = gateway.dispatch(
        context,
        {
            "call_id": "cte-ok",
            "task_id": context.task.task_id,
            "tool_name": "execute_query",
            "arguments": {"sql": allowed},
        },
    )
    assert result.status == "ok"
    _record, payload = context.evidence.read(result.evidence_id)
    assert payload["rows"] == [[3500]]
    commented = "/* grant access */ SELECT SUM(amount_cents) FROM orders WHERE status = 'paid'"
    result = gateway.dispatch(
        context,
        {
            "call_id": "comment-ok",
            "task_id": context.task.task_id,
            "tool_name": "execute_query",
            "arguments": {"sql": commented},
        },
    )
    record, payload = context.evidence.read(result.evidence_id)
    assert "/*" not in record.statement
    assert payload["rows"] == [[3500]]
    assert workspace.is_dir()


def test_registry_tools_do_not_open_the_worker(tmp_path: Path):
    _workspace, context, gateway, _manifest = make_context(tmp_path, connector=BoomConnector())
    listed = gateway.dispatch(
        context,
        {
            "call_id": "list-1",
            "task_id": context.task.task_id,
            "tool_name": "list_assets",
            "arguments": {},
        },
    )
    described = gateway.dispatch(
        context,
        {
            "call_id": "describe-1",
            "task_id": context.task.task_id,
            "tool_name": "describe_asset",
            "arguments": {"asset_id": "main.orders"},
        },
    )
    assert listed.status == "ok"
    assert described.status == "ok"
    _record, payload = context.evidence.read(listed.evidence_id)
    assert payload["assets"] == [
        {"asset_id": "main.orders", "schema": "main", "name": "orders", "column_count": 3}
    ]
    assert "internal_notes" not in str(payload)


def test_policy_loader_rejects_a_forged_document():
    try:
        load_policy({"schema_version": "0.1", "policy_version": "p1.0.0"})
    except PolicyDenied:
        pass
    else:
        raise AssertionError("incomplete policy was accepted")
