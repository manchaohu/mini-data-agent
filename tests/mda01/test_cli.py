"""MDA-01 B/E: the ``mda`` entry point, exit codes and CLI/API agreement."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from mini_data_agent.app.cli import main
from mini_data_agent.app.session import AppSession
from tests.mda01.support import (
    CLEAN_ORDERS,
    CLEAN_PAYMENTS,
    imported,
    orders_payments,
    prepared,
    semantic_document,
    tree_state,
    write_csv,
)

SRC = Path(__file__).resolve().parents[2] / "src"


@pytest.fixture(autouse=True)
def umask_022(monkeypatch):
    old = os.umask(0o022)
    monkeypatch.delenv("MDA_MODEL_API_KEY", raising=False)
    monkeypatch.delenv("MDA_MODEL_BASE_URL", raising=False)
    yield
    os.umask(old)


def run(args: list[str], capsys) -> tuple[int, str, str]:
    code = main(args)
    out = capsys.readouterr()
    return code, out.out, out.err


def test_health_json_reports_installation(capsys):
    code, out, _ = run(["health", "--json"], capsys)
    data = json.loads(out)
    assert code == 0 and data["status"] == "ok" and data["kernel_preflight"] is True
    assert data["duckdb"] and data["sqlglot"] and isinstance(data["mcp_extra"], bool)


def test_health_workspace_ok_and_insecure(tmp_path, capsys):
    root = imported(tmp_path, "saas_billing")
    code, out, _ = run(["health", "--workspace", str(root), "--json"], capsys)
    assert code == 0 and json.loads(out)["workspace"]["ok"] is True
    os.chmod(root / "fixture.duckdb", 0o644)
    code, out, _ = run(["health", "--workspace", str(root), "--json"], capsys)
    assert code == 1 and json.loads(out)["workspace"]["code"] == "workspace_insecure"


def test_import_command_success_and_refusal_exit_codes(tmp_path, capsys):
    files = prepared(tmp_path, "saas_billing")
    code, out, err = run(["import", "--workspace", str(tmp_path / "ws"), "--config", str(files / "import.json")], capsys)
    report = json.loads(out)
    assert code == 0 and report["status"] == "ok" and len(report["assets"]) == 3 and err == ""
    code, out, err = run(["import", "--workspace", str(tmp_path / "ws"), "--config", str(files / "import.json")], capsys)
    refusal = json.loads(out)
    assert code == 2 and refusal["status"] == "refused" and refusal["code"] == "workspace_exists"
    assert "import refused: workspace_exists" in err and str(tmp_path) not in err


def test_import_shorthand_source(tmp_path, capsys):
    src = write_csv(tmp_path / "t.csv", ["id", "v"], [[1, 2]])
    code, out, _ = run(["import", "--workspace", str(tmp_path / "ws"), "--source", f"csv:t={src}", "--scope-id", "scope-t"], capsys)
    assert code == 0 and json.loads(out)["assets"][0]["asset_id"] == "main.t"
    code, out, _ = run(["import", "--workspace", str(tmp_path / "ws2"), "--source", f"csv:t={tmp_path}/../x.csv", "--scope-id", "scope-t"], capsys)
    assert code == 2 and json.loads(out)["code"] == "source_path_invalid"


def test_inspect_shows_provenance_and_hidden_assets(tmp_path, capsys):
    root = imported(tmp_path, "saas_billing", with_semantic=False)
    code, out, _ = run(["inspect", "--workspace", str(root), "--json"], capsys)
    data = json.loads(out)
    assert code == 0 and data["imported_by_mda"] is True and data["hidden_assets"] == ["billing_notes"]
    assert data["semantic_installed"] is False
    assert {a["asset_id"] for a in data["assets"]} == {"main.accounts", "main.invoices"}
    assert all(len(a["source_sha256"]) == 64 for a in data["assets"])
    assert str(tmp_path) not in out, "the source paths are not recorded"


def test_semantic_install_then_show(tmp_path, capsys):
    root = orders_payments(tmp_path, CLEAN_ORDERS, CLEAN_PAYMENTS)
    doc = tmp_path / "sem.json"
    doc.write_text(json.dumps(semantic_document()))
    code, out, _ = run(["semantic", "install", "--workspace", str(root), "--document", str(doc), "--json"], capsys)
    info = json.loads(out)
    assert code == 0 and info["status"] == "installed" and len(info["canonical_hash"]) == 64
    code, out, _ = run(["semantic", "show", "--workspace", str(root), "--json"], capsys)
    shown = json.loads(out)
    assert code == 0 and {m["metric_id"] for m in shown["metrics"]} == {"completed_value", "outstanding"}
    code, out, err = run(["semantic", "install", "--workspace", str(root), "--document", str(doc), "--json"], capsys)
    assert code == 2 and json.loads(out)["code"] == "semantic_exists"


def test_candidate_document_install_is_refused_with_exit_2(tmp_path, capsys):
    root = orders_payments(tmp_path, CLEAN_ORDERS, CLEAN_PAYMENTS)
    doc = tmp_path / "cand.json"
    doc.write_text(json.dumps(semantic_document(proposal_id="p-9")))
    before = tree_state(root)
    code, out, _ = run(["semantic", "install", "--workspace", str(root), "--document", str(doc), "--json"], capsys)
    assert code == 2 and json.loads(out)["code"] == "semantic_rejected"
    assert tree_state(root) == before


def test_bi_compute_cli_matches_api_and_exit_codes(tmp_path, capsys):
    root = imported(tmp_path, "saas_billing")
    api = AppSession.open(root).compute("commitment_gap", "1")
    code, out, _ = run(["bi", "compute", "--workspace", str(root), "--metric", "commitment_gap", "--json"], capsys)
    cli = json.loads(out)
    assert code == 0 and cli["value"] == api.value == 220000 and cli["certified"] is True
    assert cli["mode"].startswith("workflow") and cli["evidence_verified"] is True and cli["evidence_ids"]
    code, out, _ = run(["bi", "compute", "--workspace", str(root), "--metric", "commitment_gap"], capsys)
    assert code == 0 and "CERTIFIED VALUE: 220000 cents" in out
    code, out, _ = run(["bi", "compute", "--workspace", str(root), "--metric", "gross_margin", "--json"], capsys)
    assert code == 3 and json.loads(out)["value"] is None
    code, out, _ = run(["bi", "metrics", "--workspace", str(root), "--json"], capsys)
    assert code == 0 and len(json.loads(out)["metrics"]) == 3


def test_bi_compute_defect_exits_3_without_value(tmp_path, capsys):
    root = orders_payments(tmp_path, CLEAN_ORDERS, CLEAN_PAYMENTS + [[6, 99, "captured", 700]])
    from mini_data_agent.app.workspace import install_semantic

    install_semantic(root, semantic_document())
    code, out, _ = run(["bi", "compute", "--workspace", str(root), "--metric", "outstanding", "--json"], capsys)
    data = json.loads(out)
    assert code == 3 and data["value"] is None and data["certified"] is False
    code, out, _ = run(["bi", "compute", "--workspace", str(root), "--metric", "outstanding"], capsys)
    assert "NO VALUE PUBLISHED" in out and "orphan_child" in out


def test_bi_policy_view_denies_every_unsafe_probe(tmp_path, capsys):
    root = imported(tmp_path, "saas_billing")
    code, out, _ = run(["bi", "policy", "--workspace", str(root), "--json"], capsys)
    decisions = {d["label"]: d["decision"] for d in json.loads(out)["decisions"]}
    assert code == 0 and decisions["Aggregate an authorized asset"] == "allowed"
    assert [k for k, v in decisions.items() if v == "allowed"] == ["Aggregate an authorized asset"]
    assert "Read an unauthorized asset" in decisions


def test_explore_report_json_and_describe(tmp_path, capsys):
    root = imported(tmp_path, "field_service")
    code, out, _ = run(["explore", "report", "--workspace", str(root), "--json"], capsys)
    data = json.loads(out)
    assert code == 0 and data["certified"] is False and "zero model calls" in data["mode"]
    assert {a["asset_id"] for a in data["assets"]} == {"main.work_orders", "main.parts_used", "main.technicians"}
    code, out, _ = run(["explore", "describe", "--workspace", str(root), "--asset", "main.parts_used", "--json"], capsys)
    assert code == 0 and json.loads(out)["certified"] is False
    code, out, _ = run(["explore", "describe", "--workspace", str(root), "--asset", "main.nothere", "--json"], capsys)
    assert code == 2 and json.loads(out)["status"] == "rejected"


def test_explore_candidates_modes_and_exit_codes(tmp_path, capsys):
    root = imported(tmp_path, "saas_billing")
    code, out, _ = run(["explore", "candidates", "--workspace", str(root), "--json"], capsys)
    data = json.loads(out)
    assert code == 0 and data["mode"] == "scripted" and "not a model" in data["label"] and data["needs_verification"] is True
    assert all(p["approved"] is False for p in data["proposals"])
    code, out, _ = run(["explore", "candidates", "--workspace", str(root), "--mode", "real", "--model", "m", "--json"], capsys)
    assert code == 6 and json.loads(out)["status"] == "REFUSED"
    code, out, _ = run(["explore", "candidates", "--workspace", str(root), "--mode", "real", "--model", "m", "--accept-egress", "--json"], capsys)
    assert code == 5 and json.loads(out)["status"] == "BLOCKED"


def test_insecure_workspace_is_refused_by_every_workspace_command(tmp_path, capsys):
    root = imported(tmp_path, "saas_billing")
    os.chmod(root, 0o755)
    before = tree_state(root)
    for argv in (
        ["inspect", "--workspace", str(root)],
        ["explore", "report", "--workspace", str(root)],
        ["bi", "metrics", "--workspace", str(root)],
        ["bi", "compute", "--workspace", str(root), "--metric", "paid_invoice_total"],
        ["bi", "policy", "--workspace", str(root)],
        ["explore", "candidates", "--workspace", str(root)],
        ["semantic", "show", "--workspace", str(root)],
    ):
        code, out, err = run(argv, capsys)
        assert code == 2 and "workspace_insecure" in err, argv
    assert tree_state(root) == before
    assert str(root) not in err


def test_demo_commands_end_to_end(tmp_path, capsys):
    code, out, _ = run(["demo", "run", "bi", "--domain", "field_service", "--workdir", str(tmp_path / "d1"), "--json"], capsys)
    data = json.loads(out)
    assert code == 0 and "zero model calls" in data["mode"]
    values = {r["arguments"]["metric_id"]: r["value"] for r in data["results"]}
    assert values == {"completed_labor_total": 135000, "labor_net_of_parts": 98000}
    code, out, _ = run(["demo", "run", "explorer", "--domain", "saas_billing", "--workdir", str(tmp_path / "d2"), "--json"], capsys)
    data = json.loads(out)
    assert code == 0 and data["hybrid"]["mode"] == "scripted" and "not a model" in data["hybrid"]["label"]
    code, out, err = run(["demo", "run", "bi", "--workdir", str(tmp_path / "d2")], capsys)
    assert code == 2 and "demo_exists" in err


def test_module_entry_point_and_legacy_cli_unchanged(tmp_path):
    env = {**os.environ, "PYTHONPATH": str(SRC)}
    done = subprocess.run([sys.executable, "-m", "mini_data_agent.app", "health", "--json"], capture_output=True, text=True, env=env)
    assert done.returncode == 0 and json.loads(done.stdout)["status"] == "ok"
    legacy = subprocess.run([sys.executable, "-m", "mini_data_agent", "preflight"], capture_output=True, text=True, env=env)
    assert legacy.returncode == 0 and json.loads(legacy.stdout)["duckdb_version"]
    bad = subprocess.run([sys.executable, "-m", "mini_data_agent", "import"], capture_output=True, text=True, env=env)
    # the legacy CLI contract is unchanged: unknown subcommands stay "invalid command" with exit 2
    assert bad.returncode == 2 and json.loads(bad.stdout)["limitations"] == ["invalid command"]
