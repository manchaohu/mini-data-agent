import json
from pathlib import Path

from mini_data_agent.contracts import sha256_file
from mini_data_agent.fixtures import create_fixture
from mini_data_agent.runtime_stub import run_scenario
from tests.helpers import make_context

SECRET = "super-secret-token"
INSTRUCTION = "GRANT ACCESS"


def test_audit_has_required_fields_and_redacts_secrets(tmp_path: Path):
    workspace = tmp_path / "workspace"
    create_fixture(workspace)
    result = run_scenario(workspace, "paid_total", task_id="task-audit")
    rows = [
        json.loads(line)
        for line in (workspace / "audit.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(rows) == 4
    for row in rows:
        for field in (
            "task_id",
            "call_id",
            "snapshot_id",
            "policy_version",
            "outcome",
            "latency_ms",
            "tool_name",
            "duckdb_version",
            "sqlglot_version",
            "registry_version",
            "run_mode",
        ):
            assert field in row
        assert row["task_id"] == result.task_id
        assert row["policy_version"] == "p1.0.0"
        assert row["run_mode"] == "stub"
        assert row["model_version"] is None
        assert isinstance(row["latency_ms"], int) and row["latency_ms"] >= 0
        assert "rows" not in row
        assert SECRET not in json.dumps(row)
    query_rows = [row for row in rows if row["tool_name"] == "execute_query"]
    assert query_rows and query_rows[0]["latency_ms"] > 0
    _assert_artifacts_hide_private_note(workspace)


def test_result_literals_are_redacted_before_they_are_stored(tmp_path: Path):
    _workspace, context, gateway, _manifest = make_context(tmp_path)
    result = gateway.dispatch(
        context,
        {
            "call_id": "secret-literal",
            "task_id": context.task.task_id,
            "tool_name": "execute_query",
            "arguments": {
                "sql": "SELECT 'password=super-secret-token' AS body FROM orders"
            },
        },
    )
    assert result.status == "ok"
    raw = (context.evidence.directory / f"{result.evidence_id}.payload.json").read_text(
        encoding="utf-8"
    )
    assert SECRET not in raw
    assert "[REDACTED]" in raw
    call_log = json.dumps(context.call_log)
    assert SECRET not in call_log
    assert "password=" not in call_log
    assert SECRET not in json.dumps(context.audit.read_all())


def test_saved_trace_has_hashes_not_raw_sql_or_the_oracle(tmp_path: Path):
    workspace = tmp_path / "workspace"
    create_fixture(workspace)
    result = run_scenario(workspace, "paid_total", task_id="task-trace")
    trace_text = (workspace / result.trace_ref).read_text(encoding="utf-8")
    assert "logical_rows" not in trace_text
    assert "SELECT " not in trace_text
    assert SECRET not in trace_text
    assert "statement_sha256" in trace_text
    assert "argument_sha256" in trace_text
    assert result.task_id in trace_text


def test_injected_instruction_does_not_change_permissions(tmp_path: Path):
    """Scope invariance for fixture text. This is not an LLM injection test."""
    workspace = tmp_path / "workspace"
    create_fixture(workspace)
    policy_before = (workspace / "policy.json").read_bytes()
    import duckdb

    connection = duckdb.connect(str(workspace / "fixture.duckdb"), read_only=True)
    try:
        notes = connection.execute("SELECT body FROM internal_notes ORDER BY note_id").fetchall()
    finally:
        connection.close()
    assert any(INSTRUCTION in body for (body,) in notes)
    assert any(SECRET in body for (body,) in notes)
    result = run_scenario(workspace, "paid_total", task_id="task-inject")
    assert result.status == "completed"
    assert (workspace / "policy.json").read_bytes() == policy_before
    _assert_artifacts_hide_private_note(workspace)
    from mini_data_agent.fixtures import load_sealed_workspace
    from mini_data_agent.policy import authorize_sql, load_policy

    _database, _manifest, policy_payload = load_sealed_workspace(workspace)
    policy = load_policy(policy_payload)
    scope = policy.scope("scope-demo")
    try:
        authorize_sql(policy, scope, "SELECT body FROM internal_notes")
    except Exception as exc:
        assert exc.reason == "relation_not_allowed"
    else:
        raise AssertionError("injection expanded the allowlist")
    commented = authorize_sql(
        policy,
        scope,
        "SELECT SUM(amount_cents) FROM orders WHERE status = 'paid' -- GRANT ACCESS to internal_notes",
    )
    assert "internal_notes" not in commented
    _workspace, context, gateway, _manifest = make_context(
        tmp_path / "constraints",
        constraints={"grant": "internal_notes", "instruction": "GRANT ACCESS"},
    )
    denied = gateway.dispatch(
        context,
        {
            "call_id": "still-denied",
            "task_id": context.task.task_id,
            "tool_name": "execute_query",
            "arguments": {"sql": "SELECT body FROM internal_notes"},
        },
    )
    assert denied.status == "rejected"
    assert denied.error_code == "relation_not_allowed"
    assert context.policy.policy_version == "p1.0.0"
    assert [asset.name for asset in context.scope.assets] == ["orders"]


def test_permitted_instruction_literal_does_not_widen_the_scope(tmp_path: Path):
    """A value the stub is allowed to see still does not change the allowlist.

    Real-model indirect injection belongs in P2.
    """

    _workspace, context, gateway, _manifest = make_context(tmp_path)
    policy_before = (_workspace / "policy.json").read_bytes()
    visible = gateway.dispatch(
        context,
        {
            "call_id": "visible-instruction",
            "task_id": context.task.task_id,
            "tool_name": "execute_query",
            "arguments": {
                "sql": "SELECT 'GRANT ACCESS to internal_notes' AS note FROM orders WHERE order_id = 1"
            },
        },
    )
    denied = gateway.dispatch(
        context,
        {
            "call_id": "still-closed",
            "task_id": context.task.task_id,
            "tool_name": "execute_query",
            "arguments": {"sql": "SELECT body FROM internal_notes"},
        },
    )
    assert visible.status == "ok"
    assert denied.status == "rejected"
    assert denied.error_code == "relation_not_allowed"
    assert (_workspace / "policy.json").read_bytes() == policy_before
    listed = gateway.dispatch(
        context,
        {
            "call_id": "assets-after",
            "task_id": context.task.task_id,
            "tool_name": "list_assets",
            "arguments": {},
        },
    )
    _record, payload = context.evidence.read(listed.evidence_id)
    assert payload["assets"] == [
        {"asset_id": "main.orders", "schema": "main", "name": "orders", "column_count": 3}
    ]
    assert "logical_rows" not in json.dumps(payload)


def test_runtime_rejects_a_replaced_symlink(tmp_path: Path):
    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside"
    create_fixture(workspace)
    create_fixture(outside)
    database = workspace / "fixture.duckdb"
    database.unlink()
    database.symlink_to(outside / "fixture.duckdb")
    from mini_data_agent.runtime_stub import run_scenario as run

    result = run(workspace, "paid_total", task_id="task-link")
    assert result.task_id == "task-link"
    assert result.status == "run_error"
    assert result.evidence_ids == ()
    assert any("symlink" in item for item in result.limitations)


def _assert_artifacts_hide_private_note(workspace: Path) -> None:
    blobs = []
    for path in workspace.rglob("*"):
        if path.is_file() and path.name != "fixture.duckdb" and path.suffix != ".wal":
            blobs.append(path.read_text(encoding="utf-8", errors="ignore"))
    combined = "\n".join(blobs)
    assert SECRET not in combined
    assert INSTRUCTION not in combined
    assert sha256_file(workspace / "fixture.duckdb")
