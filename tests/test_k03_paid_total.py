import json
import os
import subprocess
import sys
from pathlib import Path

from mini_data_agent.contracts import sha256_file
from mini_data_agent.fixtures import create_fixture
from mini_data_agent.runtime_stub import exit_code, run_scenario

ROOT = Path(__file__).resolve().parents[1]
SPEC_ORDERS = (
    (1, 1000, "paid"),
    (2, 2500, "paid"),
    (3, 900, "cancelled"),
)


def test_paid_total_is_3500_and_evidence_resolves(tmp_path: Path):
    expected = sum(amount for _order_id, amount, status in SPEC_ORDERS if status == "paid")
    assert expected == 3500
    workspace = tmp_path / "workspace"
    create_fixture(workspace)
    before = sha256_file(workspace / "fixture.duckdb")
    result = run_scenario(workspace, "paid_total", task_id="task-paid")
    assert exit_code(result.status) == 0
    assert result.status == "completed"
    assert result.run_mode == "stub"
    assert len(result.claims) == 1
    claim = result.claims[0]
    assert claim.evidence_ids[0] in result.evidence_ids
    assert str(expected) in claim.text
    from mini_data_agent.evidence import EvidenceStore

    store = EvidenceStore(workspace)
    record, payload = store.read(claim.evidence_ids[0])
    assert record.task_id == result.task_id
    assert record.snapshot_id == f"snap-{before}"
    assert record.content_hash
    assert payload["truncated"] is False
    assert payload["rows"] == [[expected]]
    assert "total_rows" not in payload
    assert sha256_file(workspace / "fixture.duckdb") == before
    trace = json.loads((workspace / result.trace_ref).read_text(encoding="utf-8"))
    assert trace["terminal_status"] == "completed"
    assert trace["policy_version"] == "p1.0.0"
    assert trace["snapshot_id"] == record.snapshot_id


def test_cli_paid_total_smoke(tmp_path: Path):
    workspace = tmp_path / "workspace"
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT / "src")
    fixture = subprocess.run(
        [sys.executable, "-m", "mini_data_agent", "fixture", "--workspace", str(workspace)],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert fixture.returncode == 0, fixture.stderr
    fixture_payload = json.loads(fixture.stdout)
    assert fixture_payload["database"] == "fixture.duckdb"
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
            "paid_total",
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    payload = json.loads(completed.stdout)
    assert payload["status"] == "completed"
    assert payload["run_mode"] == "stub"
    assert "3500" in payload["claims"][0]["text"]
    assert "Traceback" not in completed.stderr
