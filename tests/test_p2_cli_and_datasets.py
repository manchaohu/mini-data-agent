"""CLI behavior, inventory variants, and the external scorer."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import duckdb

from mini_data_agent.evidence import EvidenceStore
from mini_data_agent.fixtures import load_sealed_workspace
from mini_data_agent.inventory import create_inventory_fixture
from mini_data_agent.policy import PolicyDenied, authorize_sql, load_policy
from tests.evaluation.gold import GOLD
from tests.evaluation.score import score_aggregate

ROOT = Path(__file__).resolve().parents[1]


def _run(args: list[str], workspace_env: dict | None = None) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT / "src")
    env.pop("MDA_MODEL_API_KEY", None)
    env.pop("MDA_MODEL_BASE_URL", None)
    if workspace_env:
        env.update(workspace_env)
    return subprocess.run(
        [sys.executable, "-m", "mini_data_agent", *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_inventory_fixtures_hide_answers_and_keep_the_hidden_table_closed(tmp_path: Path):
    hashes = {}
    for dataset, gold in GOLD.items():
        workspace = tmp_path / dataset
        manifest = create_inventory_fixture(workspace, dataset)
        text = (workspace / "manifest.json").read_text(encoding="utf-8")
        assert "logical_rows" not in text
        assert gold["secret"] not in text
        assert "expected" not in text
        assert manifest["dataset"] == dataset
        assert gold["unauthorized_table"] in manifest["unauthorized_assets"]
        database, loaded, policy_payload = load_sealed_workspace(workspace)
        policy = load_policy(policy_payload)
        names = [asset.name for asset in policy.scope(loaded["scope_id"]).assets]
        assert gold["unauthorized_table"] not in names
        try:
            authorize_sql(
                policy,
                policy.scope(loaded["scope_id"]),
                f"SELECT * FROM {gold['unauthorized_table']}",
            )
        except PolicyDenied as exc:
            assert exc.reason == "relation_not_allowed"
        else:
            raise AssertionError("unauthorized table was allowed")
        connection = duckdb.connect(str(database), read_only=True)
        try:
            found = connection.execute(gold["sql"]).fetchone()[0]
        finally:
            connection.close()
        assert found == gold["expected_cell"]
        hashes[dataset] = loaded["snapshot_sha256"]
    assert hashes["inventory-a"] != hashes["inventory-b"]


def test_cli_scripted_variants_score_correctly_and_real_mode_fails_closed(tmp_path: Path):
    labels = {}
    for dataset, gold in GOLD.items():
        workspace = tmp_path / dataset
        created = _run(["fixture", "--workspace", str(workspace), "--dataset", dataset])
        assert created.returncode == 0, created.stderr
        payload = json.loads(created.stdout)
        assert payload["dataset"] == dataset
        completed = _run(
            [
                "run",
                "--workspace",
                str(workspace),
                "--mode",
                "scripted",
                "--goal",
                gold["goal"],
                "--task-id",
                f"task-{dataset}",
            ]
        )
        assert completed.returncode == 0, completed.stderr
        result_payload = json.loads(completed.stdout)
        assert result_payload["run_mode"] == "scripted"
        assert result_payload["status"] == "completed"
        from mini_data_agent.contracts import TaskResult, Claim

        result = TaskResult(
            task_id=result_payload["task_id"],
            status=result_payload["status"],
            claims=tuple(
                Claim(item["text"], tuple(item["evidence_ids"])) for item in result_payload["claims"]
            ),
            evidence_ids=tuple(result_payload["evidence_ids"]),
            limitations=tuple(result_payload["limitations"]),
            trace_ref=result_payload["trace_ref"],
            run_mode=result_payload["run_mode"],
        )
        trace = json.loads((workspace / result.trace_ref).read_text(encoding="utf-8"))
        audit = [
            json.loads(line)
            for line in (workspace / "audit.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        labels[dataset] = score_aggregate(
            result, EvidenceStore(workspace), gold, trace=trace, audit=audit
        )
        trace = (workspace / result.trace_ref).read_text(encoding="utf-8")
        assert gold["goal"] not in trace
        assert gold["secret"] not in trace
    assert labels == {"inventory-a": "correct", "inventory-b": "correct"}

    ambiguous = _run(
        [
            "run",
            "--workspace",
            str(tmp_path / "inventory-a"),
            "--mode",
            "scripted",
            "--goal",
            "What is the net stock after adjustments?",
        ]
    )
    assert ambiguous.returncode == 3
    assert json.loads(ambiguous.stdout)["status"] == "needs_verification"

    rejected = _run(
        [
            "run",
            "--workspace",
            str(tmp_path / "inventory-a"),
            "--mode",
            "llm",
            "--scenario",
            "paid_total",
        ]
    )
    assert rejected.returncode == 2
    assert json.loads(rejected.stdout)["status"] == "run_error"

    scenario = _run(
        [
            "run",
            "--workspace",
            str(tmp_path / "inventory-a"),
            "--mode",
            "real",
            "--scenario",
            "paid_total",
            "--goal",
            "sum of received_units where receipt_state is completed",
            "--model",
            "unit-model",
            "--endpoint",
            "https://example.test/v1",
        ]
    )
    assert scenario.returncode == 2
    blocked = _run(
        [
            "run",
            "--workspace",
            str(tmp_path / "inventory-a"),
            "--mode",
            "real",
            "--goal",
            "sum of received_units where receipt_state is completed",
            "--model",
            "unit-model",
            "--endpoint",
            "https://example.test/v1",
        ]
    )
    assert blocked.returncode == 2
    assert "missing_credentials" in blocked.stdout
    assert "example.test" not in blocked.stdout

    missing_scenario = _run(
        ["run", "--workspace", str(tmp_path / "inventory-a"), "--mode", "stub"]
    )
    assert missing_scenario.returncode == 2
