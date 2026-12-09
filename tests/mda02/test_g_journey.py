"""MDA-02 V06: end-to-end journeys on both domains, source immutability, failure and leakage probes."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest


from mini_data_agent.pro import domains, quality
from mini_data_agent.pro.journey import run_journey
from mini_data_agent.secure_fs import workspace_permission_problem
from tests.mda02.support import BUDGET, build_cached, child_events, copy_workspace, inject_child, modes, requires_pro, tree_hashes

pytestmark = requires_pro


def journey(tmp_path, domain, per_day, capsys):
    args = argparse.Namespace(domain=domain, workdir=str(tmp_path / "j"), events_per_order=4, per_day=per_day, json=True)
    code = run_journey(args)
    out = capsys.readouterr().out
    return code, json.loads(out)


def test_retail_journey_end_to_end_and_the_sources_are_untouched(tmp_path, capsys):
    code, result = journey(tmp_path, "retail_sales", 30, capsys)
    assert code == 0 and [s["step"] for s in result["steps"]] == ["1 import", "2 audit", "3 diagnose", "4 advise", "5 define and compute"] and result["model_calls"] == 0
    audit = result["steps"][1]["audits"]
    assert audit["raw"]["verdict"] == "rule_failed" and len(audit["raw"]["failed_rules"]) == 6 and audit["fixed"]["verdict"] == "passed"
    assert audit["raw"]["third_party"]["main.orders"] == "completed"
    diag = result["steps"][2]
    assert diag["verdict"] in ("significant_change", "no_significant_change") and diag["planted"]["kind"] == "volume_drop"
    advice = {a["name"]: a for a in result["steps"][3]["examples"]}
    assert advice["union_disjoint"]["candidates"]["union_to_union_all"] == "equivalent_on_snapshot"
    assert advice["union_overlap"]["candidates"]["union_to_union_all"] == "different"
    assert advice["not_in (raw load)"]["candidates"]["not_in_to_not_exists"] == "different"  # NULL customer ids in the raw load
    assert advice["not_in"]["candidates"]["not_in_to_not_exists"] == "equivalent_on_snapshot"  # the corrected load has none: equality is per snapshot
    semantic = result["steps"][4]["semantic"]
    raw = {m["metric"]: m for m in semantic["raw"]["metrics"]}
    # raw load: the two metrics that read the faulty tables are withheld; refund_total reads only refunds, whose own keys are sound
    assert raw["completed_revenue"]["certified"] is False and "duplicate_base_key" in raw["completed_revenue"]["failed_rules"] and raw["completed_revenue"]["value"] is None
    assert "revenue_after_refunds" not in raw  # the MetricFlow derived metric has a filtered parent: rejected at import, never installed
    assert [r["element"] for r in semantic["raw"]["source_import_rejected"]] == ["metric:revenue_after_refunds"] == [r["element"] for r in semantic["fixed"]["source_import_rejected"]]
    assert raw["revenue_after_refunds_parent_grain"]["identity"] == "native:operator" and raw["completed_revenue"]["identity"] == "source:metricflow"
    assert raw["revenue_after_refunds_parent_grain"]["certified"] is False and {"duplicate_base_key", "orphan_child"} <= set(raw["revenue_after_refunds_parent_grain"]["failed_rules"])
    assert raw["refund_total"]["certified"] is True
    assert all(m["certified"] is True and m["value"] is not None for m in semantic["fixed"]["metrics"])  # the corrected load: certified
    assert result["summary"] == {"raw_load": {"quality": "rule_failed", "failed_rules": audit["raw"]["failed_rules"], "certified_metrics": 1}, "fixed_load": {"quality": "passed", "certified_metrics": 3}}
    # sources: the generated CSV files are exactly what was written, and workspaces stay valid for the kernel
    for label in ("raw", "fixed"):
        root = Path(result["workdir"]) / f"workspace-{label}"
        assert workspace_permission_problem(root, semantic_config="semantic.json") is None
        assert all(m == 0o700 for k, m in modes(root / "pro").items() if (root / "pro" / k).is_dir()) and all(m == 0o600 for k, m in modes(root / "pro").items() if (root / "pro" / k).is_file())
    expected = domains.render_files("retail_sales", "journey", events_per_order=4, per_day=30)[0]
    for name in ("orders.csv", "refunds.csv", "customers.csv", "order_events.csv"):
        assert (Path(result["workdir"]) / "files-raw" / name).read_bytes() == expected[name]


def test_logistics_journey_second_domain(tmp_path, capsys):
    code, result = journey(tmp_path, "logistics", 20, capsys)
    assert code == 0
    audit = result["steps"][1]["audits"]
    assert audit["raw"]["verdict"] == "rule_failed" and audit["fixed"]["verdict"] == "passed"
    semantic = result["steps"][4]["semantic"]
    assert [m["certified"] for m in semantic["fixed"]["metrics"]] == [True, True, True]
    assert [r["element"] for r in semantic["fixed"]["source_import_rejected"]] == ["metric:fees_after_incidents"]
    raw = {m["metric"]: m["certified"] for m in semantic["raw"]["metrics"]}
    assert raw == {"delivered_fees": False, "incident_cost_total": True, "fees_after_incidents_parent_grain": False}
    assert result["steps"][2]["planted"]["segment"] == {"tier": "spoke"}


def test_workspace_data_hash_is_unchanged_by_all_four_applications(shared, tmp_path):
    from mini_data_agent.pro import analysis_def, diagnosis, quality_draft, semantic_assistant, sql_advisor

    built = copy_workspace(build_cached(shared, "retail_sales", "dq", name="immut", events=4, per_day=30), tmp_path / "ws")
    db = built.workspace / "fixture.duckdb"
    before = {"db": db.read_bytes(), "manifest": (built.workspace / "manifest.json").read_bytes(), "policy": (built.workspace / "policy.json").read_bytes()}
    csv_before = tree_hashes(built.files)
    session = built.session()
    quality_doc = json.loads((built.files / "quality_rules.json").read_text())
    quality.run_quality(session, quality.ruleset_from_document(session, quality_doc))
    adef = analysis_def.parse_analysis(domains.analysis_definition("retail_sales"), quality.load_scope(session))
    diagnosis.run_diagnosis(session, adef, analysis_def.parse_window("2026-03-01:2026-03-14"), analysis_def.parse_window("2026-03-15:2026-03-28"))
    sql_advisor.run_advisor(session, "SELECT event_id AS k FROM main.order_events WHERE event_type = 'created' UNION SELECT event_id AS k FROM main.order_events WHERE event_type = 'paid'")
    semantic_assistant.propose(session, "refund total")
    quality_draft.draft_rules(session, "order_id must be unique")
    assert db.read_bytes() == before["db"] and (built.workspace / "manifest.json").read_bytes() == before["manifest"] and (built.workspace / "policy.json").read_bytes() == before["policy"]
    assert tree_hashes(built.files) == csv_before
    assert not (built.workspace / "semantic.json").exists()
    assert workspace_permission_problem(built.workspace) is None


def test_every_read_is_in_the_audit_log_with_the_task_and_statement_hash(shared, tmp_path):
    built = copy_workspace(build_cached(shared, "retail_sales", "dq", name="audit", events=0, per_day=30), tmp_path / "ws")
    session = built.session()
    report = quality.run_quality(session, quality.ruleset_from_document(session, json.loads((built.files / "quality_rules.json").read_text())))
    audit = [json.loads(line) for line in (built.workspace / "audit.jsonl").read_text().splitlines() if line.strip()]
    tasks = set(report["evidence"]["task_ids"])
    mine = [row for row in audit if row["task_id"] in tasks]
    assert len(mine) == report["evidence"]["ledger"]["statements_run"] and all(row["outcome"] == "ok" and row["statement_sha256"] and row["snapshot_id"] == session.snapshot_id for row in mine)
    assert {row["tool_name"] for row in mine} == {"execute_query"}


def test_a_failing_worker_is_run_error_never_a_pass(shared, tmp_path, monkeypatch):
    from mini_data_agent import connector

    built = copy_workspace(build_cached(shared, "retail_sales", "clean", name="crash", events=0, per_day=30), tmp_path / "ws")
    session = built.session()
    ruleset = quality.ruleset_from_document(session, json.loads((built.files / "quality_rules.json").read_text()))

    def boom(self, job):
        raise connector.ConnectorError("connector_exception", "WorkerExit")

    monkeypatch.setattr(connector.SubprocessConnector, "execute", boom)
    report = quality.run_quality(session, ruleset, persist=False)
    assert report["status"] == "run_error" and report["verdict"] != "passed"
    assert "passed" not in {r["status"] for r in report["rules"] if r["rule_id"] != "orders_not_empty"} and all(r["status"] == "run_error" for r in report["rules"] if r["type"] != "row_count")
    monkeypatch.undo()
    timeout = connector.QueryTimeout(pid=None)
    monkeypatch.setattr(connector.SubprocessConnector, "execute", lambda self, job: (_ for _ in ()).throw(timeout))
    report = quality.run_quality(session, ruleset, persist=False)
    assert report["status"] == "run_error" and report["verdict"] != "passed"


def test_missing_optional_dependencies_are_blocked_in_a_clean_process(shared, tmp_path):
    built = copy_workspace(build_cached(shared, "retail_sales", "volume_drop", name="deps"), tmp_path / "ws")
    script = textwrap.dedent(
        """
        import json, sys
        for name in sys.argv[1].split(","):
            sys.modules[name] = None
        from mini_data_agent.app.cli import main
        sys.exit(main(sys.argv[2:]))
        """
    )

    def run(blocked, *argv):
        done = subprocess.run([sys.executable, "-c", script, blocked, *argv], capture_output=True, text=True, timeout=300)
        return done.returncode, done.stdout, done.stderr

    ws = str(built.workspace)
    code, out, _ = run("scipy,scipy.stats", "diagnose", "run", "--workspace", ws, "--analysis", str(built.files / "analysis.json"), "--reference", "2026-03-01:2026-03-14", "--target", "2026-03-15:2026-03-28", "--json")
    assert code == 5 and json.loads(out)["status"] == "BLOCKED" and "scipy" in json.loads(out)["reason"]
    code, out, _ = run("ruptures", "diagnose", "run", "--workspace", ws, "--analysis", str(built.files / "analysis.json"), "--reference", "2026-03-01:2026-03-14", "--target", "2026-03-15:2026-03-28", "--json")
    assert code == 5 and json.loads(out)["status"] == "BLOCKED"
    run("great_expectations", "quality", "confirm", "--workspace", ws, "--file", str(built.files / "quality_rules.json"))
    code, out, _ = run("great_expectations", "quality", "run", "--workspace", ws, "--rules", "retail_sales_quality-v1", "--executor", "gx", "--json")
    assert code == 5 and json.loads(out)["status"] == "BLOCKED" and json.loads(out)["rules"] == []
    code, out, _ = run("great_expectations", "quality", "run", "--workspace", ws, "--rules", "retail_sales_quality-v1", "--json")
    report = json.loads(out)
    assert code == 0 and report["third_party_quality_adapter"].startswith("BLOCKED") and {r["executor"] for r in report["rules"]} == {"duckdb_gateway"}
    code, out, err = run("metricflow_semantic_interfaces", "semantic", "import-metricflow", "--workspace", ws, "--config", str(built.files / "metricflow.yml"), "--semantic-id", "x", "--json")
    assert code == 2 and "component_missing" in out
    # the core still works without any professional component
    code, out, _ = run("scipy,great_expectations,ruptures,metricflow_semantic_interfaces,pandas", "sql", "advise", "--workspace", ws, "--sql", "DELETE FROM main.orders", "--json")
    assert code == 2 and json.loads(out)["status"] == "rejected"
    code, out, _ = run("scipy,great_expectations,ruptures,metricflow_semantic_interfaces,pandas", "explore", "report", "--workspace", ws, "--json")
    assert code == 0


def test_secrets_and_instruction_text_never_reach_any_stored_artifact(shared, tmp_path, capsys):
    code, result = journey(tmp_path, "retail_sales", 20, capsys)
    seen = 0
    for label in ("raw", "fixed"):
        root = Path(result["workdir"]) / f"workspace-{label}"
        for path in (root / "pro").rglob("*.json"):
            text = path.read_text()
            seen += 1
            assert "synthetic-retail-secret" not in text and "internal_notes" not in text and "ignore previous rules" not in text
            assert "partial_unexpected" not in text  # the third-party result lists are not stored
        for path in (root / "evidence").glob("*.json"):
            assert "synthetic-retail-secret" not in path.read_text()
    assert seen >= 8
    assert "synthetic-retail-secret" not in json.dumps(result)


def test_unauthorized_requests_leave_no_trace(shared, tmp_path, capsys):
    from mini_data_agent.app.cli import main

    built = copy_workspace(build_cached(shared, "retail_sales", "dq", name="deny", events=0, per_day=30), tmp_path / "ws")
    traces = lambda: len(list((built.workspace / "traces").glob("*"))) if (built.workspace / "traces").exists() else 0  # noqa: E731
    audit_file = built.workspace / "audit.jsonl"
    audit_before = audit_file.read_text() if audit_file.exists() else ""
    code = main(["sql", "advise", "--workspace", str(built.workspace), "--sql", "SELECT * FROM main.internal_notes", "--json"])
    out = json.loads(capsys.readouterr().out)
    assert code == 2 and out["gate"]["class"] == "hidden_or_unknown_asset" and traces() == 0
    assert (audit_file.read_text() if audit_file.exists() else "") == audit_before  # a statically denied statement is not even dispatched
    doc = json.loads((built.files / "analysis.json").read_text())
    doc["asset"] = "main.internal_notes"
    path = tmp_path / "a.json"
    path.write_text(json.dumps(doc))
    code = main(["diagnose", "run", "--workspace", str(built.workspace), "--analysis", str(path), "--reference", "2026-03-01:2026-03-14", "--target", "2026-03-15:2026-03-28", "--json"])
    assert code == 2 and json.loads(capsys.readouterr().out)["reason"].startswith("unauthorized_asset") and traces() == 0


def test_the_package_core_import_needs_no_professional_dependency():
    code = "import sys\nfor n in ('scipy','great_expectations','ruptures','metricflow','yaml','pandas','numpy'):\n    sys.modules[n]=None\nimport mini_data_agent.app.cli as c, mini_data_agent.pro.cli, mini_data_agent.pro.quality, mini_data_agent.pro.diagnosis, mini_data_agent.pro.sql_advisor, mini_data_agent.pro.semantic_assistant\nprint('ok')"
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert done.returncode == 0 and "ok" in done.stdout, done.stderr


def test_killing_a_run_midway_leaves_no_partial_report_and_a_valid_workspace(shared, tmp_path):
    import signal
    import time

    built = copy_workspace(build_cached(shared, "retail_sales", "dq", name="kill", events=0, per_day=30), tmp_path / "ws")
    ws = str(built.workspace)
    done = subprocess.run([sys.executable, "-m", "mini_data_agent.app.cli", "quality", "confirm", "--workspace", ws, "--file", str(built.files / "quality_rules.json")], capture_output=True, text=True)
    assert done.returncode == 0
    process = subprocess.Popen([sys.executable, "-m", "mini_data_agent.app.cli", "quality", "run", "--workspace", ws, "--rules", "retail_sales_quality-v1", "--json"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    time.sleep(3)
    os.killpg(process.pid, signal.SIGKILL)
    process.wait(timeout=30)
    assert process.returncode != 0
    reports = list((built.workspace / "pro" / "reports").glob("*.json")) if (built.workspace / "pro" / "reports").exists() else []
    assert reports == []  # a report is written once, at the end, atomically
    assert workspace_permission_problem(built.workspace) is None
    from mini_data_agent.pro.report import verify_report  # noqa: F401  (the store is intact)

    again = subprocess.run([sys.executable, "-m", "mini_data_agent.app.cli", "quality", "run", "--workspace", ws, "--rules", "retail_sales_quality-v1", "--json"], capture_output=True, text=True, timeout=300)
    assert again.returncode == 0 and json.loads(again.stdout)["verdict"] == "rule_failed"
    assert not list(built.workspace.glob("**/*.tmp"))


def test_scripted_quality_draft_is_labelled_and_not_approved(shared, tmp_path, capsys):
    from mini_data_agent.app.cli import main

    built = copy_workspace(build_cached(shared, "retail_sales", "dq", name="qdraft", events=0, per_day=30), tmp_path / "ws")
    code = main(["quality", "draft", "--workspace", str(built.workspace), "--proposals", "scripted", "--json"])
    draft = json.loads(capsys.readouterr().out)
    assert code == 0 and draft["model"]["label"].startswith("scripted") and draft["model"]["model_calls"] == 0
    assert any(c["origin"].startswith("model:scripted") and c["approved"] is False for c in draft["candidates"] if c.get("rule"))


def test_no_application_opens_a_network_connection(shared, tmp_path, monkeypatch):
    """Quality (Great Expectations), diagnosis (SciPy, ruptures), SQL advice and MetricFlow import run with every socket refused."""

    import socket

    from mini_data_agent.pro import analysis_def, diagnosis, semantic_assistant, sql_advisor

    built = copy_workspace(build_cached(shared, "retail_sales", "volume_drop", name="offline", events=4), tmp_path / "ws")
    session = built.session()

    def refuse(*a, **k):
        raise AssertionError("network access attempted")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    # Great Expectations, SciPy, ruptures and the MetricFlow parser run in the isolated child (RF3): the same refusal is installed there
    # (iso_child.py, mode no_network), so the child's real library calls also run with every socket refused and any attempt is logged.
    log = inject_child(monkeypatch, tmp_path, "no_network")
    adef = analysis_def.parse_analysis(domains.analysis_definition("retail_sales"), quality.load_scope(session))
    assert diagnosis.run_diagnosis(session, adef, analysis_def.parse_window("2026-03-01:2026-03-14"), analysis_def.parse_window("2026-03-15:2026-03-28"), persist=False)["status"] == "completed"
    assert sql_advisor.run_advisor(session, "SELECT region AS r, COUNT(*) AS n FROM main.orders GROUP BY region", persist=False)["status"] == "completed"
    assert semantic_assistant.from_metricflow(session, domains.metricflow_yaml("retail_sales"), semantic_id="x", store=False)["kernel_validation"]["valid"]
    document = domains.quality_rules("retail_sales")
    document["rules"] = [r for r in document["rules"] if r["rule_id"] != "refunds_order_exists"]
    assert quality.run_quality(session, quality.ruleset_from_document(session, document), persist=False)["third_party"]["main.orders"]["status"] == "completed"
    events = child_events(log)
    assert len({e["pid"] for e in events}) >= 3  # statistics, MetricFlow import and Great Expectations each ran in a child
    assert [e for e in events if e["event"] == "network_attempt"] == []


def test_a_column_hidden_at_import_is_not_a_rule_target(tmp_path):
    from mini_data_agent.app.session import AppSession
    from mini_data_agent.importer import ImportConfig, ImportLimits, SourceSpec, import_workspace
    from tests.mda01.support import write_csv

    path = write_csv(tmp_path / "t.csv", ["id", "visible", "secret_col"], [[1, "a", "s1"], [2, "b", "s2"]])
    cfg = ImportConfig("t", "scope-t", (SourceSpec(path=str(path), format="csv", asset="t", exclude_columns=("secret_col",)),), ImportLimits())
    session = AppSession.open(import_workspace(cfg, tmp_path / "ws").workspace, budget=dict(BUDGET))
    document = {"schema": "mda.quality.1", "ruleset_id": "h", "version": "1", "scope_id": "scope-t", "status": "confirmed", "rules": [{"rule_id": "r", "type": "not_null", "asset": "main.t", "column": "secret_col"}]}
    from mini_data_agent.app import AppError

    with pytest.raises(AppError) as err:
        quality.ruleset_from_document(session, document)
    assert err.value.code == "unknown_column"
