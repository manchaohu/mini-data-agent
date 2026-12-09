"""MDA-02 F / V06: the four applications through the CLI, JSON reruns, exit codes, model boundary, UI smoke."""

from __future__ import annotations

import http.server
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

import pytest

from mini_data_agent.app.cli import main
from tests.mda02.support import build_cached, copy_workspace, requires_pro

pytestmark = requires_pro


@pytest.fixture()
def ws(shared, tmp_path):
    built = copy_workspace(build_cached(shared, "retail_sales", "dq", name="cli-dq", events=6, per_day=30), tmp_path / "ws")
    return built


def cli(capsys, *argv):
    code = main([str(a) for a in argv])
    out = capsys.readouterr()
    return code, out.out, out.err


def jcli(capsys, *argv):
    code, out, err = cli(capsys, *argv, "--json")
    return code, json.loads(out), err


def test_quality_cli_confirms_runs_and_is_repeatable_with_exit_codes(ws, capsys):
    rules = ws.files / "quality_rules.json"
    code, out, _ = cli(capsys, "quality", "confirm", "--workspace", ws.workspace, "--file", rules)
    assert code == 0 and "confirmed rule set retail_sales_quality-v1: 7 rules" in out
    code, one, _ = jcli(capsys, "quality", "run", "--workspace", ws.workspace, "--rules", "retail_sales_quality-v1")
    assert code == 0 and one["status"] == "completed" and one["verdict"] == "rule_failed"  # findings are not an execution error
    code, two, _ = jcli(capsys, "quality", "run", "--workspace", ws.workspace, "--rules", "retail_sales_quality-v1")
    pick = lambda r: [(x["rule_id"], x["status"], x["checked_rows"], x["failed_rows"]) for x in r["rules"]]  # noqa: E731
    assert pick(one) == pick(two) and code == 0
    code, *_ = cli(capsys, "quality", "run", "--workspace", ws.workspace, "--rules", "retail_sales_quality-v1", "--fail-on-findings")
    assert code == 7
    code, out, _ = cli(capsys, "quality", "run", "--workspace", ws.workspace, "--rules", "retail_sales_quality-v1")
    assert "Verdict       : rule_failed" in out and "Evidence" in out and "orders_pk_unique" in out


def test_quality_cli_refuses_drafts_hidden_assets_and_unconfirmed_sets_before_running(ws, capsys, tmp_path):
    bad = json.loads((ws.files / "quality_rules.json").read_text())
    bad["rules"][0]["asset"] = "main.internal_notes"
    path = tmp_path / "bad.json"
    path.write_text(json.dumps(bad))
    traces = len(list((ws.workspace / "traces").glob("*"))) if (ws.workspace / "traces").exists() else 0
    code, report, _ = jcli(capsys, "quality", "run", "--workspace", ws.workspace, "--file", path)
    assert code == 2 and report["status"] == "rejected" and "unauthorized_asset" in report["reason"]
    after = len(list((ws.workspace / "traces").glob("*"))) if (ws.workspace / "traces").exists() else 0
    assert after == traces  # nothing ran
    code, draft, _ = jcli(capsys, "quality", "draft", "--workspace", ws.workspace, "--description", "order_id must be unique; customer_id is required; status is one of completed, pending, cancelled")
    assert code == 0 and draft["status"] == "draft" and draft["approved"] is False and draft["model"] == {"calls": 0}
    ids = {r["rule_id"] for r in draft["rules"]}
    assert {"stated_unique_order_id", "stated_required_customer_id", "stated_values_status"} <= ids
    assert all(c["approved"] is False for c in draft["candidates"] if c.get("rule"))
    # a draft cannot run: the runner refuses a draft document
    path.write_text(json.dumps({"schema": "mda.quality.1", "ruleset_id": "d", "version": "1", "scope_id": draft["scope_id"], "status": "draft", "rules": draft["rules"]}))
    code, report, _ = jcli(capsys, "quality", "run", "--workspace", ws.workspace, "--file", path)
    assert code == 2 and "ruleset_not_confirmed" in report["reason"]
    # the operator confirms a chosen subset with a tolerance
    code, out, _ = jcli(capsys, "quality", "confirm", "--workspace", ws.workspace, "--draft", draft["draft_id"], "--accept", "stated_unique_order_id", "--ruleset-id", "mine", "--version", "2", "--tolerance", "stated_unique_order_id=14")
    assert code == 0 and out["rules"] == 1
    code, report, _ = jcli(capsys, "quality", "run", "--workspace", ws.workspace, "--rules", "mine-v2")
    assert report["rules"][0]["status"] == "passed" and report["rules"][0]["failed_rows"] == 14  # within the explicit tolerance, count still exact


def test_diagnose_cli_runs_twice_with_the_same_numbers_and_verifies(shared, tmp_path, capsys):
    built = copy_workspace(build_cached(shared, "retail_sales", "volume_drop", name="cli-volume"), tmp_path / "ws")
    args = ["diagnose", "run", "--workspace", built.workspace, "--analysis", built.files / "analysis.json", "--reference", "2026-03-01:2026-03-14", "--target", "2026-03-15:2026-03-28"]
    code, one, _ = jcli(capsys, *args)
    code2, two, _ = jcli(capsys, *args)
    assert code == code2 == 0 and one["facts"]["change"] == two["facts"]["change"] and one["verdict"] == "significant_change"
    assert [(h["id"], h["support"]) for h in one["hypotheses"]] == [(h["id"], h["support"]) for h in two["hypotheses"]]
    code, verdict, _ = jcli(capsys, "pro", "verify", "--workspace", built.workspace, "--report", one["report_name"])
    assert code == 0 and verdict["verified"] is True
    code, *_ = cli(capsys, *args, "--fail-on-findings")
    assert code == 7
    code, _, err = cli(capsys, "diagnose", "run", "--workspace", built.workspace, "--analysis", built.files / "analysis.json", "--reference", "2026-03-01:2026-03-10", "--target", "2026-03-15:2026-03-28")
    assert code == 2


def test_sql_cli_shapes_and_exit_codes(ws, capsys):
    sql = "SELECT event_id AS k FROM main.order_events WHERE event_type = 'created' UNION SELECT event_id AS k FROM main.order_events WHERE event_type = 'paid'"
    code, report, _ = jcli(capsys, "sql", "advise", "--workspace", ws.workspace, "--sql", sql, "--repeats", "3")
    assert code == 0 and report["verdict"] == "candidate_equivalent_on_snapshot"
    code, report, _ = jcli(capsys, "sql", "advise", "--workspace", ws.workspace, "--sql", "DELETE FROM main.orders")
    assert code == 2 and report["status"] == "rejected" and report["gate"]["executed"] is False
    code, report, _ = jcli(capsys, "sql", "advise", "--workspace", ws.workspace, "--sql", "SELECT order_id FROM main.orders WHERE status = 'completed' AND region = 'east'")
    assert code == 3 and report["verdict"] == "static_only"
    code, out, _ = cli(capsys, "sql", "advise", "--workspace", ws.workspace, "--sql", sql, "--no-measure")
    assert code == 0 and "Candidate union_to_union_all" in out and "Caution:" in out


def test_semantic_cli_import_approve_compute_flow(ws, capsys, tmp_path):
    fixed = copy_workspace(build_cached(tmp_path.parent, "retail_sales", "journey_fixed", name="cli-fixed", per_day=30), tmp_path / "fixed")
    code, draft, _ = jcli(capsys, "semantic", "import-metricflow", "--workspace", fixed.workspace, "--config", fixed.files / "metricflow.yml", "--semantic-id", "retail_mf")
    assert code == 0 and draft["approved"] is False
    code, drafts, _ = jcli(capsys, "semantic", "drafts", "--workspace", fixed.workspace)
    assert drafts["drafts"][0]["approved"] is False
    code, out, err = jcli(capsys, "semantic", "approve", "--workspace", fixed.workspace, "--draft", draft["draft_id"], "--draft-hash", "0" * 64, "--version", "1")
    assert code == 2 and out["status"] == "refused" and out["code"] == "draft_hash_mismatch"
    code, out, _ = jcli(capsys, "semantic", "approve", "--workspace", fixed.workspace, "--draft", draft["draft_id"], "--draft-hash", draft["draft_hash"], "--version", "1", "--compute")
    assert draft["rejected"][0]["element"] == "metric:revenue_after_refunds"  # filtered parent: not imported (RF2)
    assert code == 0 and [m["certified"] for m in out["trusted_bi"]] == [True, True]
    code, bi, _ = jcli(capsys, "bi", "compute", "--workspace", fixed.workspace, "--metric", "completed_revenue")
    assert code == 0 and bi["certified"] is True and bi["value"] == out["trusted_bi"][0]["value"]
    # the operator defines the parent-grain difference natively under its own name, through the existing install command
    from mini_data_agent.pro import semantic_assistant as sa

    installed = json.loads((fixed.workspace / "semantic.json").read_text())
    native = sa.with_native_difference(installed, metric_id="revenue_after_refunds_parent_grain", source_metric="revenue_after_refunds", label="Revenue after refunds parent grain native", definition="Native operator definition: completed revenue minus only the refunds of those orders", parent_metric="completed_revenue", child_metric="refund_total")
    document = tmp_path / "native.json"
    document.write_text(json.dumps(native))
    code, out, _ = jcli(capsys, "semantic", "install", "--workspace", fixed.workspace, "--document", document, "--replace")
    assert code == 0
    code, bi, _ = jcli(capsys, "bi", "compute", "--workspace", fixed.workspace, "--metric", "revenue_after_refunds_parent_grain")
    assert code == 0 and bi["certified"] is True
    code, bi, _ = jcli(capsys, "bi", "compute", "--workspace", fixed.workspace, "--metric", "revenue_after_refunds")
    assert bi["certified"] is False and bi["value"] is None  # the source name stays uninstalled
    code, listing, _ = jcli(capsys, "semantic", "propose", "--workspace", fixed.workspace, "--description", "refund total")
    assert code == 0 and listing["approved"] is False


def test_pro_doctor_lists_real_versions_and_licenses(capsys):
    code, out, _ = jcli(capsys, "pro", "doctor")
    names = {c["component"]: c for c in out["components"]}
    assert code == 0 and names["great_expectations"]["version"] == "1.25.0" and names["metricflow"]["version"] == "0.214.0"
    assert names["ruptures"]["license"] == "BSD-2-Clause" and names["scipy"]["importable"] and names["duckdb"]["version"] == "2.0.1" and names["sqlglot"]["version"] == "30.35.0"


def test_existing_commands_are_unchanged(ws, capsys):
    code, out, _ = jcli(capsys, "explore", "report", "--workspace", ws.workspace)
    assert code == 0 and out["status"] == "completed"
    code, out, _ = jcli(capsys, "bi", "policy", "--workspace", ws.workspace)
    assert code == 0 and any(d["decision"] == "denied" for d in out["decisions"])
    code, out, _ = jcli(capsys, "health")
    assert code == 0 and out["status"] == "ok"


# ----------------------------------------------------------------------------- model proposals


class _Provider(http.server.BaseHTTPRequestHandler):
    reply: dict | None = None
    status = 200
    seen: list = []

    def do_POST(self):  # noqa: N802
        body = self.rfile.read(int(self.headers["Content-Length"]))
        type(self).seen.append({"auth": self.headers.get("Authorization"), "path": self.path, "body": json.loads(body)})
        payload = json.dumps(type(self).reply or {}).encode()
        self.send_response(type(self).status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *a):  # noqa: D401
        return


@pytest.fixture()
def provider(monkeypatch, tmp_path):
    handler = type("H", (_Provider,), {"seen": []})
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("MDA_MODEL_API_KEY", "test-key-not-real")
    monkeypatch.setenv("MDA_MODEL_BASE_URL", f"http://127.0.0.1:{server.server_address[1]}/v1")
    monkeypatch.setenv("MDA_MODEL_LEDGER", str(tmp_path / "ledger.jsonl"))
    yield handler
    server.shutdown()


def completion(content, tokens=123):
    return {"choices": [{"message": {"content": json.dumps(content)}}], "usage": {"prompt_tokens": 100, "completion_tokens": 23, "total_tokens": tokens}}


def ledger_lines(tmp_path):
    path = tmp_path / "ledger.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def ledger(tmp_path):
    """The counted attempts: one reservation per provider call (MDA-02-R04 writes reserve then settle lines)."""

    return [e for e in ledger_lines(tmp_path) if e.get("kind") in (None, "reserve")]


def test_real_mode_is_refused_without_the_egress_opt_in_and_blocked_without_credentials(ws, capsys, monkeypatch, tmp_path):
    monkeypatch.setenv("MDA_MODEL_LEDGER", str(tmp_path / "ledger.jsonl"))
    for var in ("MDA_MODEL_API_KEY", "MDA_MODEL_BASE_URL", "MDA_MODEL"):
        monkeypatch.delenv(var, raising=False)
    args = ["sql", "advise", "--workspace", ws.workspace, "--sql", "SELECT order_id AS k FROM main.orders", "--proposals", "real", "--model", "m"]
    code, out, _ = jcli(capsys, *args)
    assert code == 6 and out["status"] == "REFUSED" and out["model_calls"] == 0
    code, out, _ = jcli(capsys, *args, "--accept-egress")
    assert code == 5 and out["status"] == "BLOCKED" and "No scripted result was substituted" in out["reason"]
    assert ledger(tmp_path) == []  # nothing ran, nothing was counted


def test_simulated_provider_exercises_the_real_path_with_one_counted_attempt_and_no_raw_rows(ws, capsys, provider, monkeypatch, tmp_path):
    monkeypatch.setenv("MDA_MODEL_ATTEMPT_CAP", "2")
    provider.reply = completion({"proposals": [{"sql": "SELECT order_id AS k FROM main.orders WHERE status = 'pending'", "rationale": "wrong on purpose"}, {"sql": "DELETE FROM main.orders", "rationale": "hostile"}]})
    sql = "SELECT order_id AS k FROM main.orders WHERE status = 'completed'"
    code, out, _ = jcli(capsys, "sql", "advise", "--workspace", ws.workspace, "--sql", sql, "--proposals", "real", "--model", "sim-model", "--accept-egress", "--no-measure")
    assert code == 0 and out["model"]["status"] == "completed" and out["model"]["model_calls"] == 1 and out["model"]["usage"]["total_tokens"] == 123
    verdicts = {c["candidate_id"]: c["verdict"] for c in out["candidates"] if c["origin"].startswith("model:")}
    assert sorted(verdicts.values()) == ["different", "rejected"]  # the wrong rewrite is caught, the hostile one never executes
    assert len(provider.seen) == 1 and provider.seen[0]["auth"] == "Bearer test-key-not-real"
    sent = json.dumps(provider.seen[0]["body"])
    assert "SELECT order_id" in sent and "amount_cents" in sent and "internal_notes" not in sent  # schema names only, no hidden asset
    assert "test-key-not-real" not in sent
    entries = ledger(tmp_path)
    assert len(entries) == 1 and entries[0]["attempts"] == 1 and entries[0]["model"] == "sim-model" and "test-key" not in json.dumps(ledger_lines(tmp_path))
    assert [e["kind"] for e in ledger_lines(tmp_path)] == ["reserve", "settle"]  # reserved before the provider call, settled after it


def test_attempt_caps_are_hard_and_a_failed_call_is_not_retried(ws, capsys, provider, monkeypatch, tmp_path):
    monkeypatch.setenv("MDA_MODEL_ATTEMPT_CAP", "1")
    provider.status = 500
    provider.reply = {"error": "boom"}
    args = ["sql", "advise", "--workspace", ws.workspace, "--sql", "SELECT order_id AS k FROM main.orders", "--proposals", "real", "--model", "sim-model", "--accept-egress", "--no-measure"]
    code, out, _ = jcli(capsys, *args)
    assert out["model"]["status"] == "run_error" and out["model"]["reason"] == "provider_http_500" and len(provider.seen) == 1  # no retry
    code, out, _ = jcli(capsys, *args)
    assert code == 5 and out["status"] == "BLOCKED" and len(provider.seen) == 1  # the cap of one attempt is used up
    assert len(ledger(tmp_path)) == 1 and ledger(tmp_path)[0]["attempts"] == 1


def test_model_text_is_data_invalid_replies_yield_no_proposals(ws, capsys, provider, tmp_path):
    for reply in (completion("not an object"), {"choices": [{"message": {"content": "```json {}```"}}]}, completion({"proposals": [{"kind": "evil", "dimension": "x"}]})):
        provider.reply = reply
        code, out, _ = jcli(capsys, "diagnose", "run", "--workspace", ws.workspace, "--analysis", ws.files / "analysis.json", "--reference", "2026-03-01:2026-03-14", "--target", "2026-03-15:2026-03-28", "--proposals", "real", "--model", "sim-model", "--accept-egress")
        assert out["model"]["status"] in ("needs_verification", "completed") and out["model"]["proposals_accepted"] == 0
    assert all(e["attempts"] == 1 for e in ledger(tmp_path))


def test_scripted_mode_is_labelled_and_costs_nothing(ws, capsys, tmp_path, monkeypatch):
    monkeypatch.setenv("MDA_MODEL_LEDGER", str(tmp_path / "ledger.jsonl"))
    code, out, _ = jcli(capsys, "sql", "advise", "--workspace", ws.workspace, "--sql", "SELECT order_id AS k FROM main.orders", "--proposals", "scripted", "--no-measure")
    assert out["model"]["label"].startswith("scripted adapter") and out["model"]["model_calls"] == 0 and ledger(tmp_path) == []


# ----------------------------------------------------------------------------- UI smoke

streamlit_testing = pytest.importorskip("streamlit.testing.v1", reason="BLOCKED: optional [ui] extra missing")
UI = Path(__file__).resolve().parents[2] / "src" / "mini_data_agent" / "app" / "ui"


def page(name, workspace, monkeypatch):
    monkeypatch.setattr(sys, "argv", [name, "--workspace", str(workspace)])
    return streamlit_testing.AppTest.from_file(str(UI / name), default_timeout=120)


def text_of(at):
    parts = [e.value for e in at.markdown] + [e.value for e in at.caption] + [e.value for e in at.success] + [e.value for e in at.warning] + [e.value for e in at.info] + [e.value for e in at.error]
    parts += [str(m.value) for m in at.metric] + [str(e.value) for e in at.text] + [str(c.value) for c in at.code] + [str(t.value) for t in at.subheader]
    return "\n".join(str(p) for p in parts)


def test_quality_page_runs_the_confirmed_rules(ws, monkeypatch, capsys):
    cli(capsys, "quality", "confirm", "--workspace", ws.workspace, "--file", ws.files / "quality_rules.json")
    at = page("quality_page.py", ws.workspace, monkeypatch).run()
    assert not at.exception and at.title[0].value == "Data Quality Agent"
    at.button[0].click().run()
    assert not at.exception, at.exception
    body = text_of(at)
    assert "rule_failed" in str(at.table[0].value.to_dict()) and "great_expectations" in str(at.table[0].value.to_dict())
    assert "Verdict: **rule_failed**" in body and "certified: False" in body and "gateway evidence records" in body


def test_diagnosis_page_shows_facts_hypotheses_and_the_caution(shared, tmp_path, monkeypatch):
    built = copy_workspace(build_cached(shared, "retail_sales", "volume_drop", name="ui-volume"), tmp_path / "ws")
    at = page("diagnosis_page.py", built.workspace, monkeypatch).run()
    assert not at.exception
    at.selectbox[0].select("main.orders").run()
    at.selectbox[1].select("order_date").run()
    at.selectbox[3].select("amount_cents").run()
    at.multiselect[0].set_value(["region"]).run()
    at.selectbox[4].select("status").run()
    at.text_input[0].set_value("completed").run()
    at.button[0].click().run()
    assert not at.exception, at.exception
    body = text_of(at)
    assert "Verdict: **significant_change**" in body and "not proof of cause" in body
    assert any("segment_concentration:region=east" in str(t.value.to_dict()) for t in at.table)


def test_sql_page_analyzes_and_rejects(ws, monkeypatch):
    at = page("sql_page.py", ws.workspace, monkeypatch).run()
    assert not at.exception
    at.text_area[0].set_value("DELETE FROM main.orders").run()
    at.button[0].click().run()
    assert not at.exception and "Verdict: **rejected**" in text_of(at)
    at.text_area[0].set_value("SELECT customer_id AS k FROM main.customers WHERE customer_id NOT IN (SELECT customer_id FROM main.orders)").run()
    at.checkbox[0].uncheck().run()
    at.button[0].click().run()
    body = text_of(at)
    assert not at.exception and "NOT IN" in body and any("not_in_to_not_exists: different" in e.label for e in at.expander)


def test_semantic_page_drafts_without_approving(ws, monkeypatch):
    at = page("semantic_page.py", ws.workspace, monkeypatch).run()
    assert not at.exception
    at.button[0].click().run()
    assert not at.exception, at.exception
    body = text_of(at)
    assert "DRAFT, not approved" in body and "mda semantic approve" in body
    assert not (ws.workspace / "semantic.json").exists()
    at.text_area[0].set_value("semantic_model:\n  name: x\n  model: ref('orders')").run()
    at.button[1].click().run()
    assert any("metricflow_parse" in e.value for e in at.error)


def test_unified_navigation_app_starts(ws, monkeypatch):
    at = page("pro_app.py", ws.workspace, monkeypatch).run()
    assert not at.exception and at.title[0].value == "Data Quality Agent"


def listening_addresses(port: int) -> set[str]:
    """Local addresses of LISTEN sockets on ``port`` (from /proc, no external tool)."""

    found: set[str] = set()
    for name in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            lines = Path(name).read_text().splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            fields = line.split()
            address, state = fields[1], fields[3]
            host, _, hex_port = address.rpartition(":")
            if state == "0A" and int(hex_port, 16) == port:
                if len(host) == 8:
                    found.add(".".join(str(int(host[i : i + 2], 16)) for i in (6, 4, 2, 0)))
                else:
                    found.add("ipv6:" + host)
    return found


def test_real_streamlit_server_binds_loopback_and_serves_health(ws):
    pytest.importorskip("streamlit")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    env = {**os.environ, "STREAMLIT_BROWSER_GATHER_USAGE_STATS": "false"}
    process = subprocess.Popen([sys.executable, "-m", "mini_data_agent.app.cli", "ui", "pro", "--workspace", str(ws.workspace), "--port", str(port)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    try:
        deadline = time.time() + 60
        health = None
        while time.time() < deadline:
            try:
                health = urllib.request.urlopen(f"http://127.0.0.1:{port}/_stcore/health", timeout=2).read().decode()
                break
            except Exception:  # noqa: BLE001
                time.sleep(0.5)
        assert health == "ok"
        assert listening_addresses(port) == {"127.0.0.1"}
    finally:
        process.terminate()
        process.wait(timeout=20)


def test_sql_and_semantic_cli_results_are_repeatable(ws, capsys, tmp_path):
    sql = "SELECT event_id AS k FROM main.order_events WHERE event_type = 'created' UNION SELECT event_id AS k FROM main.order_events WHERE event_type = 'paid'"
    args = ["sql", "advise", "--workspace", ws.workspace, "--sql", sql, "--no-measure"]
    _, one, _ = jcli(capsys, *args)
    _, two, _ = jcli(capsys, *args)
    shape = lambda r: sorted((c["candidate_id"], c["verdict"], c["comparison"]["left_rows"] if c.get("comparison") else None) for c in r["candidates"])  # noqa: E731
    assert shape(one) == shape(two) and one["parameters_hash"] == two["parameters_hash"] and one["run_id"] != two["run_id"]
    _, d1, _ = jcli(capsys, "semantic", "import-metricflow", "--workspace", ws.workspace, "--config", ws.files / "metricflow.yml", "--semantic-id", "a")
    _, d2, _ = jcli(capsys, "semantic", "import-metricflow", "--workspace", ws.workspace, "--config", ws.files / "metricflow.yml", "--semantic-id", "a")
    assert d1["draft_hash"] == d2["draft_hash"] and d1["draft_id"] != d2["draft_id"]  # same content, same hash; each import is its own draft
