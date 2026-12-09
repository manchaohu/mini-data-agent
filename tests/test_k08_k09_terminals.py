import json
import os
import subprocess
import sys
from pathlib import Path

from mini_data_agent.contracts import sha256_file
from mini_data_agent.fixtures import create_fixture
from mini_data_agent.runtime_stub import exit_code, run_scenario
from tests.helpers import make_context

ROOT = Path(__file__).resolve().parents[1]


def test_connector_exception_is_run_error_without_fabricated_evidence(tmp_path: Path):
    workspace = tmp_path / "workspace"
    create_fixture(workspace)
    before = sha256_file(workspace / "fixture.duckdb")
    result = run_scenario(workspace, "connector_exception", task_id="task-fault")
    assert result.status == "run_error"
    assert exit_code(result.status) == 2
    assert result.evidence_ids == ()
    assert result.claims == ()
    assert list((workspace / "evidence").glob("*.json")) == []
    assert sha256_file(workspace / "fixture.duckdb") == before


def test_malformed_worker_result_is_run_error_without_evidence(tmp_path: Path):
    _workspace, context, gateway, _manifest = make_context(
        tmp_path,
        operator_fault="malformed_stdout",
    )
    result = gateway.dispatch(
        context,
        {
            "call_id": "bad-stdout",
            "task_id": context.task.task_id,
            "tool_name": "execute_query",
            "arguments": {"sql": "SELECT SUM(amount_cents) FROM orders WHERE status = 'paid'"},
        },
    )
    assert result.status == "error"
    assert result.error_code == "malformed_result"
    assert result.evidence_id is None
    assert list(context.evidence.directory.glob("*.json")) == []
    audit = context.audit.read_all()
    assert audit[-1]["outcome"] == "error"
    assert audit[-1]["error_code"] == "malformed_result"
    assert audit[-1]["evidence_id"] is None


def test_unknown_rule_and_budget_are_distinct_terminal_states(tmp_path: Path):
    unknown_ws = tmp_path / "unknown"
    budget_ws = tmp_path / "budget"
    create_fixture(unknown_ws)
    create_fixture(budget_ws)
    unknown = run_scenario(unknown_ws, "unknown_rule", task_id="task-unknown")
    budget = run_scenario(budget_ws, "budget_exhausted", task_id="task-budget")
    assert unknown.status == "needs_verification"
    assert budget.status == "budget_exhausted"
    assert unknown.status != budget.status
    assert exit_code(unknown.status) == 3
    assert exit_code(budget.status) == 4
    assert unknown.claims[0].evidence_ids
    assert "3500" not in unknown.claims[0].text
    assert budget.claims == ()
    assert len(budget.evidence_ids) == 2
    from mini_data_agent.evidence import EvidenceStore

    store = EvidenceStore(budget_ws)
    statements = [store.read(evidence_id)[0].statement for evidence_id in budget.evidence_ids]
    assert statements == ["registry:list_assets", "registry:describe_asset"]
    create_fixture(tmp_path / "denied")
    denied = run_scenario(tmp_path / "denied", "denied_query", task_id="task-denied")
    assert denied.status == "rejected"
    assert exit_code(denied.status) == 1
    assert denied.evidence_ids == ()


def test_partial_success_then_failure_keeps_task_id_and_evidence(tmp_path: Path):
    workspace, context, gateway, _manifest = make_context(tmp_path)
    listed = gateway.dispatch(
        context,
        {
            "call_id": "keep-list",
            "task_id": context.task.task_id,
            "tool_name": "list_assets",
            "arguments": {},
        },
    )
    context.operator_fault = "connector"
    failed = gateway.dispatch(
        context,
        {
            "call_id": "keep-query",
            "task_id": context.task.task_id,
            "tool_name": "execute_query",
            "arguments": {"sql": "SELECT SUM(amount_cents) FROM orders WHERE status = 'paid'"},
        },
    )
    assert listed.status == "ok"
    assert failed.status == "error"
    assert failed.evidence_id is None
    stored = context.evidence.read(listed.evidence_id)
    assert stored[0].task_id == context.task.task_id
    assert stored[0].snapshot_id == context.snapshot_id
    assert workspace.is_dir()


def test_evidence_write_and_read_failures_stay_on_the_task(tmp_path: Path, monkeypatch):
    from mini_data_agent.evidence import EvidenceStore
    from mini_data_agent.fixtures import FixtureError

    workspace = tmp_path / "workspace"
    create_fixture(workspace)
    real_write = EvidenceStore.write
    state = {"n": 0}

    def flaky(self, **kwargs):
        state["n"] += 1
        if state["n"] == 2:
            raise FixtureError("evidence_io", "evidence write failed")
        return real_write(self, **kwargs)

    monkeypatch.setattr(EvidenceStore, "write", flaky)
    result = run_scenario(workspace, "paid_total", task_id="task-write")
    assert result.task_id == "task-write"
    assert result.status == "run_error"
    assert result.trace_ref is not None
    assert (workspace / result.trace_ref).is_file()
    assert len(result.evidence_ids) == 1

    workspace = tmp_path / "read"
    create_fixture(workspace)
    real_read = EvidenceStore.read

    def unreadable(self, evidence_id):
        record, payload = real_read(self, evidence_id)
        if record.statement.startswith("SELECT SUM("):
            raise FixtureError("evidence_corrupt", "evidence hash does not match the payload")
        return record, payload

    monkeypatch.setattr(EvidenceStore, "read", unreadable)
    result = run_scenario(workspace, "paid_total", task_id="task-read")
    assert result.task_id == "task-read"
    assert result.status == "run_error"
    assert result.trace_ref is not None
    assert (workspace / result.trace_ref).is_file()
    assert "evidence unreadable" in result.limitations


def test_snapshot_replacement_does_not_complete_or_reuse_the_old_id(tmp_path: Path):
    workspace, context, gateway, manifest = make_context(tmp_path)
    original = manifest["snapshot_sha256"]
    first = gateway.dispatch(
        context,
        {
            "call_id": "snap-1",
            "task_id": context.task.task_id,
            "tool_name": "execute_query",
            "arguments": {"sql": "SELECT SUM(amount_cents) FROM orders WHERE status = 'paid'"},
        },
    )
    assert first.status == "ok"
    record, _payload = context.evidence.read(first.evidence_id)
    assert record.snapshot_id == f"snap-{original}"
    database = workspace / "fixture.duckdb"
    data = bytearray(database.read_bytes())
    data[-1] ^= 0xFF
    database.write_bytes(data)
    second = gateway.dispatch(
        context,
        {
            "call_id": "snap-2",
            "task_id": context.task.task_id,
            "tool_name": "execute_query",
            "arguments": {"sql": "SELECT SUM(amount_cents) FROM orders WHERE status = 'paid'"},
        },
    )
    assert second.status == "error"
    assert second.error_code == "snapshot_changed"
    assert second.evidence_id is None


def test_mutation_during_worker_discards_the_result(tmp_path: Path):
    _workspace, context, gateway, _manifest = make_context(tmp_path / "during")
    context.operator_fault = "mutate_snapshot"
    result = gateway.dispatch(
        context,
        {
            "call_id": "mutate-1",
            "task_id": context.task.task_id,
            "tool_name": "execute_query",
            "arguments": {"sql": "SELECT SUM(amount_cents) FROM orders WHERE status = 'paid'"},
        },
    )
    assert result.status == "error"
    assert result.error_code == "snapshot_changed"
    assert result.evidence_id is None
    assert list(context.evidence.directory.glob("*.json")) == []


def test_fixture_rebuild_waits_for_the_run_lock(tmp_path: Path):
    import subprocess
    import sys

    workspace = tmp_path / "workspace"
    manifest = create_fixture(workspace)
    before = (workspace / "fixture.duckdb").read_bytes()
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import fcntl,sys,time; from pathlib import Path; "
            "root=Path(sys.argv[1]); handle=(root/'.run.lock').open('a+'); "
            "fcntl.flock(handle.fileno(), fcntl.LOCK_EX); "
            "sys.stdout.write('locked\\n'); sys.stdout.flush(); time.sleep(30)",
            str(workspace),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    assert holder.stdout is not None
    assert holder.stdout.readline().strip() == "locked"
    try:
        create_fixture(workspace)
    except Exception as exc:
        assert getattr(exc, "code", "") == "workspace_busy"
    else:
        raise AssertionError("fixture rebuild ignored the run lock")
    finally:
        holder.kill()
        holder.wait(timeout=5)
    assert (workspace / "fixture.duckdb").read_bytes() == before
    assert manifest["snapshot_sha256"]


def test_run_reports_its_own_task_id_when_the_workspace_is_locked(tmp_path: Path):
    import subprocess
    import sys

    workspace = tmp_path / "workspace"
    create_fixture(workspace)
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import fcntl,sys,time; from pathlib import Path; "
            "root=Path(sys.argv[1]); handle=(root/'.run.lock').open('a+'); "
            "fcntl.flock(handle.fileno(), fcntl.LOCK_EX); "
            "sys.stdout.write('locked\\n'); sys.stdout.flush(); time.sleep(30)",
            str(workspace),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    assert holder.stdout is not None
    assert holder.stdout.readline().strip() == "locked"
    try:
        result = run_scenario(workspace, "paid_total", task_id="task-busy")
    finally:
        holder.kill()
        holder.wait(timeout=5)
    assert result.task_id == "task-busy"
    assert result.status == "run_error"
    assert result.trace_ref is None
    assert any("locked" in item for item in result.limitations)


def test_snapshot_change_between_worker_calls_does_not_complete(tmp_path: Path, monkeypatch):
    import hashlib

    from mini_data_agent.connector import SubprocessConnector
    from mini_data_agent.evidence import EvidenceStore

    workspace = tmp_path / "workspace"
    manifest = create_fixture(workspace)
    original_id = manifest["snapshot_id"]
    real = SubprocessConnector.execute
    calls = {"n": 0}

    def wrapped(self, job):
        result = real(self, job)
        calls["n"] += 1
        if calls["n"] == 1:
            path = workspace / "fixture.duckdb"
            data = bytearray(path.read_bytes())
            data[-1] ^= 0xFF
            path.write_bytes(data)
        return result

    monkeypatch.setattr(SubprocessConnector, "execute", wrapped)
    result = run_scenario(workspace, "paid_total", task_id="task-replace")
    assert result.task_id == "task-replace"
    assert result.status == "run_error"
    corrupted = hashlib.sha256((workspace / "fixture.duckdb").read_bytes()).hexdigest()
    assert f"snap-{corrupted}" != original_id
    store = EvidenceStore(workspace)
    for evidence_id in result.evidence_ids:
        record, _payload = store.read(evidence_id)
        assert record.snapshot_id == original_id
        assert record.snapshot_id != f"snap-{corrupted}"


def test_audit_storage_failure_keeps_the_task_id(tmp_path: Path, monkeypatch):
    from mini_data_agent.evidence import AuditLog

    workspace = tmp_path / "workspace"
    create_fixture(workspace)

    def boom(self, record):
        raise OSError("audit store unavailable")

    monkeypatch.setattr(AuditLog, "append", boom)
    result = run_scenario(workspace, "paid_total", task_id="task-audit-down")
    assert result.task_id == "task-audit-down"
    assert result.status == "run_error"
    assert "audit unavailable" in result.limitations
    assert result.trace_ref is not None
    assert (workspace / result.trace_ref).is_file()


def test_cli_exit_codes(tmp_path: Path):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT / "src")
    codes = {}
    for scenario in ("unknown_rule", "denied_query", "connector_exception", "budget_exhausted"):
        workspace = tmp_path / scenario
        create_fixture(workspace)
        completed = subprocess.run(
            [
                sys.executable,
                "-m",
                "mini_data_agent",
                "run",
                "--workspace",
                str(workspace),
                "--mode",
                "stub",
                "--scenario",
                scenario,
            ],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        payload = json.loads(completed.stdout)
        codes[scenario] = (completed.returncode, payload["status"])
        assert "Traceback" not in completed.stderr
    assert codes == {
        "unknown_rule": (3, "needs_verification"),
        "denied_query": (1, "rejected"),
        "connector_exception": (2, "run_error"),
        "budget_exhausted": (4, "budget_exhausted"),
    }
    rejected = subprocess.run(
        [
            sys.executable,
            "-m",
            "mini_data_agent",
            "run",
            "--workspace",
            str(tmp_path / "unknown_rule"),
            "--mode",
            "llm",
            "--scenario",
            "paid_total",
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert rejected.returncode == 2
    assert json.loads(rejected.stdout)["status"] == "run_error"
