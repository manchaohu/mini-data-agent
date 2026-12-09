import json
import os
from pathlib import Path

from mini_data_agent.connector import QueryTimeout, SubprocessConnector
from mini_data_agent.contracts import Budget
from mini_data_agent.fixtures import create_fixture
from tests.helpers import make_context

HEAVY_SQL = "SELECT COUNT(*) FROM range(100000000000)"


def test_row_limit_sets_truncation_without_claiming_cardinality(tmp_path: Path):
    _workspace, context, gateway, _manifest = make_context(
        tmp_path,
        budget=Budget(4, 1, 100_000, 5_000, 4),
    )
    result = gateway.dispatch(
        context,
        {
            "call_id": "rows-1",
            "task_id": context.task.task_id,
            "tool_name": "execute_query",
            "arguments": {"sql": "SELECT order_id FROM orders ORDER BY order_id"},
        },
    )
    assert result.status == "ok"
    _record, payload = context.evidence.read(result.evidence_id)
    assert payload["returned_rows"] == 1
    assert payload["truncated"] is True
    assert payload["rows"] == [[1]]
    assert "total_rows" not in payload
    assert "cardinality" not in payload

def test_byte_budget_is_the_canonical_payload(tmp_path: Path):
    from mini_data_agent.contracts import canonical_dumps
    from mini_data_agent.evidence import payload_size

    _workspace, context, gateway, _manifest = make_context(
        tmp_path,
        budget=Budget(4, 20, 100_000, 5_000, 4),
    )
    full = gateway.dispatch(
        context,
        {
            "call_id": "bytes-full",
            "task_id": context.task.task_id,
            "tool_name": "execute_query",
            "arguments": {"sql": "SELECT order_id, status FROM orders ORDER BY order_id"},
        },
    )
    _record, full_payload = context.evidence.read(full.evidence_id)
    one = dict(full_payload)
    one["rows"] = full_payload["rows"][:1]
    one["returned_rows"] = 1
    one["truncated"] = True
    one_size = payload_size(one)
    assert one_size < payload_size(full_payload)
    _workspace, limited, gateway, _manifest = make_context(
        tmp_path / "tight",
        budget=Budget(4, 20, one_size, 5_000, 4),
    )
    result = gateway.dispatch(
        limited,
        {
            "call_id": "bytes-one",
            "task_id": limited.task.task_id,
            "tool_name": "execute_query",
            "arguments": {"sql": "SELECT order_id, status FROM orders ORDER BY order_id"},
        },
    )
    assert result.status == "ok"
    _record, payload = limited.evidence.read(result.evidence_id)
    assert payload_size(payload) <= one_size
    assert len(canonical_dumps(payload).encode("utf-8")) <= one_size
    assert payload["truncated"] is True
    assert payload["returned_rows"] < 3
    assert payload["returned_rows"] == len(payload["rows"])


def test_tiny_byte_cap_and_long_header_fail_closed(tmp_path: Path):
    long_name = "h" * 80
    cases = [
        ("query-40", "execute_query", {"sql": "SELECT order_id, status FROM orders"}, Budget(6, 20, 40, 5_000, 6)),
        ("empty-long", "execute_query", {"sql": f"SELECT order_id AS {long_name} FROM orders WHERE status = 'none'"}, Budget(6, 20, 40, 5_000, 6)),
        ("list-40", "list_assets", {}, Budget(6, 20, 40, 5_000, 6)),
        ("describe-40", "describe_asset", {"asset_id": "main.orders"}, Budget(6, 20, 40, 5_000, 6)),
        (
            "profile-40",
            "profile_asset",
            {"asset_id": "main.orders", "columns": ["order_id", "amount_cents", "status"]},
            Budget(6, 20, 40, 5_000, 6),
        ),
    ]
    for name, tool_name, arguments, budget in cases:
        _workspace, context, gateway, _manifest = make_context(tmp_path / name, budget=budget)
        result = gateway.dispatch(
            context,
            {
                "call_id": name,
                "task_id": context.task.task_id,
                "tool_name": tool_name,
                "arguments": arguments,
            },
        )
        assert result.status == "error", name
        assert result.error_code == "output_limit", name
        assert result.evidence_id is None
        from mini_data_agent.evidence import payload_size

        for path in context.evidence.directory.glob("*.payload.json"):
            stored = json.loads(path.read_text(encoding="utf-8"))
            assert payload_size(stored) <= 40
        assert list(context.evidence.directory.glob("*.payload.json")) == []


def test_forty_byte_cap_asserts_canonical_size_not_only_row_count(tmp_path: Path):
    from mini_data_agent.contracts import canonical_dumps
    from mini_data_agent.evidence import EvidenceStore, OutputLimitError, fit_payload, payload_size

    full = {"n": ["aaaaaa", "bbbbbb", "cccccc", "dddddd"]}
    assert payload_size(full) > 40
    fitted = fit_payload(full, 40, shrink_keys=("n",))
    size = payload_size(fitted)
    assert size <= 40
    assert size == len(canonical_dumps(fitted).encode("utf-8"))
    assert fitted["truncated"] is True
    assert len(fitted["n"]) < len(full["n"])
    minimum = {
        "columns": ["order_id", "status"],
        "returned_rows": 0,
        "rows": [],
        "truncated": True,
    }
    assert payload_size(minimum) > 40
    try:
        fit_payload(
            {"columns": ["order_id", "status"], "rows": [["1", "paid"], ["2", "paid"]], "returned_rows": 2, "truncated": False},
            40,
            shrink_keys=("rows",),
        )
    except OutputLimitError:
        pass
    else:
        raise AssertionError("a 40-byte cap stored a query shape whose minimum exceeds 40")
    store = EvidenceStore(tmp_path)
    try:
        store.write(
            task_id="task-over",
            call_id="call-over",
            snapshot_id="snap-1",
            source_ref="registry:scope-demo",
            statement="registry:list_assets",
            payload={"rows": ["aaaaaa", "bbbbbb", "cccccc", "dddddd"], "truncated": False},
            truncated=False,
            max_output_bytes=40,
        )
    except OutputLimitError:
        pass
    else:
        raise AssertionError("evidence store accepted an oversized payload")
    assert list(store.directory.glob("*.json")) == []
    fitted = fit_payload({"n": ["aaaaaa", "bbbbbb", "cccccc", "dddddd"]}, 40, shrink_keys=("n",))
    record = store.write(
        task_id="task-fit",
        call_id="call-fit",
        snapshot_id="snap-1",
        source_ref="registry:scope-demo",
        statement="registry:list_assets",
        payload=fitted,
        truncated=True,
        max_output_bytes=40,
    )
    _saved, body = store.read(record.evidence_id)
    assert payload_size(body) <= 40
    assert payload_size(body) == len(canonical_dumps(body).encode("utf-8"))


def test_parent_rejects_oversized_worker_stdout(tmp_path: Path):
    from mini_data_agent.connector import MalformedResult

    workspace = tmp_path / "workspace"
    manifest = create_fixture(workspace)
    connector = SubprocessConnector()
    try:
        connector.execute(
            {
                "database_path": str(workspace / "fixture.duckdb"),
                "sql": "SELECT 1",
                "max_rows": 10,
                "max_output_bytes": 40,
                "query_timeout_ms": 5_000,
                "snapshot_sha256": manifest["snapshot_sha256"],
                "operator_fault": "oversized_stdout",
            }
        )
    except MalformedResult:
        pass
    else:
        raise AssertionError("oversized worker stdout was accepted")


def test_native_deadline_and_process_cleanup(tmp_path: Path):
    workspace = tmp_path / "workspace"
    manifest = create_fixture(workspace)
    database = str(workspace / "fixture.duckdb")
    connector = SubprocessConnector()
    try:
        connector.execute(
            {
                "database_path": database,
                "sql": HEAVY_SQL,
                "max_rows": 10,
                "max_output_bytes": 100_000,
                "query_timeout_ms": 200,
                "snapshot_sha256": manifest["snapshot_sha256"],
            }
        )
    except QueryTimeout as exc:
        _assert_dead(exc.pid)
    else:
        raise AssertionError("query deadline was not enforced")


def test_parent_kills_worker_when_native_deadline_does_not_fire(tmp_path: Path):
    workspace = tmp_path / "workspace"
    manifest = create_fixture(workspace)
    connector = SubprocessConnector(parent_timeout_s=0.4)
    try:
        connector.execute(
            {
                "database_path": str(workspace / "fixture.duckdb"),
                "sql": HEAVY_SQL,
                "max_rows": 10,
                "max_output_bytes": 100_000,
                "query_timeout_ms": 30_000,
                "snapshot_sha256": manifest["snapshot_sha256"],
            }
        )
    except QueryTimeout as exc:
        _assert_dead(exc.pid)
    else:
        raise AssertionError("parent process did not kill the worker")


def test_gateway_forwards_timeout_to_real_worker(tmp_path: Path):
    seen = {}

    class Recording:
        def __init__(self):
            self.inner = SubprocessConnector()

        def execute(self, job):
            seen["timeout"] = job["query_timeout_ms"]
            seen["sql"] = job["sql"]
            return self.inner.execute(job)

    _workspace, context, gateway, _manifest = make_context(
        tmp_path,
        budget=Budget(4, 10, 100_000, 3210, 4),
        connector=Recording(),
    )
    result = gateway.dispatch(
        context,
        {
            "call_id": "forward-1",
            "task_id": context.task.task_id,
            "tool_name": "execute_query",
            "arguments": {"sql": "SELECT SUM(amount_cents) FROM orders WHERE status = 'paid'"},
        },
    )
    assert result.status == "ok"
    assert seen["timeout"] == 3210
    assert "SUM" in seen["sql"]


def _assert_dead(pid: int | None) -> None:
    assert pid is not None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return
    raise AssertionError(f"worker pid {pid} is still running")
