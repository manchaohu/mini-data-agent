"""MDA-01 B/D: shared application API, deterministic analysis, BI metrics (I04, I05)."""

from __future__ import annotations

import json
import os
import shutil
import stat
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import duckdb
import pytest

from mini_data_agent.app import AppError, bi
from mini_data_agent.app.analysis import explore
from mini_data_agent.app.evidence import load_run
from mini_data_agent.app.ledger import AttemptLedger
from mini_data_agent.app.runner import (
    API_KEY_ENV,
    BASE_URL_ENV,
    HybridRequest,
    child_environment,
    run_hybrid,
)
from mini_data_agent.app.session import AppSession
from mini_data_agent.app.workspace import check_workspace, install_semantic, summarize
from tests.mda01.support import (
    CLEAN_ORDERS,
    CLEAN_PAYMENTS,
    imported,
    orders_payments,
    prepared,
    query,
    semantic_document,
    tree_state,
)

DATA = Path(__file__).resolve().parents[2] / "src" / "mini_data_agent" / "app" / "demo_data"


def sql_value(sql: str, **tables: Path) -> int:
    """Independent numeric check: DuckDB straight over the original source files."""

    con = duckdb.connect()
    try:
        for name, path in tables.items():
            reader = "read_parquet" if str(path).endswith(".parquet") else "read_csv"
            con.execute(f"CREATE VIEW {name} AS SELECT * FROM {reader}('{path}')")
        return int(con.execute(sql).fetchone()[0])
    finally:
        con.close()


@pytest.fixture(autouse=True)
def umask_022():
    old = os.umask(0o022)
    yield
    os.umask(old)


# ------------------------------------------------------------ I04 numeric truth


def test_saas_metrics_match_independent_sql_on_source_files(tmp_path):
    files = prepared(tmp_path, "saas_billing")
    root = imported(tmp_path, "saas_billing")
    accounts, invoices = files / "accounts.csv", files / "invoices.csv"
    expected = {
        "active_commitment": sql_value("SELECT SUM(commit_cents) FROM a WHERE status='active'", a=accounts),
        "paid_invoice_total": sql_value("SELECT SUM(amount_cents) FROM i WHERE status='paid'", i=invoices),
        # pre-aggregate children per parent, then join: the fanout-safe independent form
        "commitment_gap": sql_value(
            "SELECT (SELECT SUM(commit_cents) FROM a WHERE status='active') - COALESCE((SELECT SUM(s) FROM "
            "(SELECT account_id, SUM(amount_cents) s FROM i WHERE status='paid' GROUP BY account_id) p "
            "JOIN a USING (account_id) WHERE a.status='active'), 0)",
            a=accounts,
            i=invoices,
        ),
    }
    assert expected == {"active_commitment": 490000, "paid_invoice_total": 280000, "commitment_gap": 220000}  # hand-checked
    session = AppSession.open(root)
    for metric_id, value in expected.items():
        obs = session.compute(metric_id, "1")
        assert obs.status == "completed" and obs.certified and obs.value == value, (metric_id, obs.status, obs.limitations)
        assert obs.mode.startswith("workflow") and "zero model calls" in obs.mode
        assert obs.evidence_ids and obs.evidence is not None and obs.evidence.all_verified
        assert {i.tool_name for i in obs.evidence.evidence} >= {"compute_metric"}
        assert all(i.snapshot_id == session.snapshot_id for i in obs.evidence.evidence)
        # workflow runs make zero model calls (from the recorded trace, not from the label)
        trace = obs.evidence.trace
        assert trace["execution_mode"] == "workflow" and trace["model_calls"] == 0 and trace["rounds"] == []
        assert trace["adapter_label"] is None and trace["model_id"] is None


def test_field_service_metrics_match_independent_sql_with_parquet_and_duckdb(tmp_path):
    files = prepared(tmp_path, "field_service")
    root = imported(tmp_path, "field_service")
    orders, parts = files / "work_orders.csv", files / "parts_used.parquet"
    gross = sql_value("SELECT SUM(labor_cents) FROM o WHERE status='completed'", o=orders)
    child = sql_value(
        "SELECT SUM(p.cost_cents) FROM p JOIN o ON o.order_id=p.order_id WHERE o.status='completed' AND p.state='installed'",
        o=orders,
        p=parts,
    )
    assert (gross, child) == (135000, 37000)
    session = AppSession.open(root)
    assert session.compute("completed_labor_total", "1").value == gross
    net = session.compute("labor_net_of_parts", "1")
    assert net.value == gross - child == 98000
    assert net.result["components"] == {"base": 135000, "child": 37000, "reported": 98000}


def test_fanout_counterexample_naive_join_is_wrong_and_certified_value_is_not(tmp_path):
    root = orders_payments(tmp_path, CLEAN_ORDERS, CLEAN_PAYMENTS)
    install_semantic(root, semantic_document())
    session = AppSession.open(root)
    naive = query(
        root / "fixture.duckdb",
        "SELECT SUM(o.amount_cents) FROM orders o JOIN payments p ON p.order_id=o.order_id WHERE o.status='completed' AND p.state='captured'",
    )[0][0]
    obs = session.compute("outstanding", "1")
    assert obs.certified and obs.value == 10000 - 6000 == 4000
    assert obs.result["components"]["base"] == 10000
    assert naive == 13000 != obs.result["components"]["base"], "order 1 has two payments; a naive join double counts it"


@pytest.mark.parametrize(
    "orders, payments, failing_rule",
    [
        (CLEAN_ORDERS, CLEAN_PAYMENTS + [[6, 99, "captured", 700]], "orphan_child"),
        (CLEAN_ORDERS + [[2, "completed", 3000]], CLEAN_PAYMENTS, "duplicate_base_key"),
        (CLEAN_ORDERS, CLEAN_PAYMENTS + [[6, 2, "captured", None]], "null_child_amount"),
        (CLEAN_ORDERS, [[1, 1, "captured", 2000], [1, 2, "captured", 1000]], "duplicate_child_key"),
    ],
)
def test_data_defects_withhold_the_value(tmp_path, orders, payments, failing_rule):
    root = orders_payments(tmp_path, orders, payments)
    install_semantic(root, semantic_document())
    obs = AppSession.open(root).compute("outstanding", "1")
    assert obs.status == "needs_verification" and not obs.certified and obs.value is None
    failed = [v["rule_id"] for v in (obs.result or {}).get("rule_verdicts", []) if v["status"] != "pass"]
    assert failing_rule in failed, (failed, obs.limitations)
    assert (obs.result or {}).get("components") == {"base": None, "child": None, "reported": None}


def test_missing_or_undefined_metric_publishes_nothing(tmp_path):
    root = orders_payments(tmp_path, CLEAN_ORDERS, CLEAN_PAYMENTS)
    no_semantic = AppSession.open(root).compute("outstanding", "1")
    assert no_semantic.status == "needs_verification" and no_semantic.value is None and not no_semantic.certified
    install_semantic(root, semantic_document())
    session = AppSession.open(root)
    unknown = session.compute("gross_margin", "1")
    assert unknown.status == "needs_verification" and unknown.value is None
    wrong_version = session.compute("outstanding", "9")
    assert wrong_version.value is None and not wrong_version.certified


def test_candidate_documents_are_not_approved_and_never_installed(tmp_path):
    root = orders_payments(tmp_path, CLEAN_ORDERS, CLEAN_PAYMENTS)
    before = tree_state(root)
    candidate = semantic_document(proposal_id="p-1")
    with pytest.raises(AppError) as err:
        install_semantic(root, candidate)
    assert err.value.code == "semantic_rejected" and "candidate_not_confirmed" in err.value.safe_message
    draft = semantic_document()
    draft["metrics"][0]["status"] = "candidate"
    with pytest.raises(AppError):
        install_semantic(root, draft)
    sql = semantic_document()
    sql["measures"][0]["sql"] = "SELECT 1"
    with pytest.raises(AppError):
        install_semantic(root, sql)
    unauthorized = semantic_document()
    unauthorized["entities"][0]["asset_id"] = "main.secret"
    with pytest.raises(AppError):
        install_semantic(root, unauthorized)
    assert tree_state(root) == before, "a rejected document must leave the workspace untouched"


def test_install_semantic_refuses_overwrite_and_writes_private_file(tmp_path):
    root = orders_payments(tmp_path, CLEAN_ORDERS, CLEAN_PAYMENTS)
    info = install_semantic(root, semantic_document())
    assert info["metrics"] == [{"metric_id": "completed_value", "version": "1", "operation": "sum"}, {"metric_id": "outstanding", "version": "1", "operation": "difference"}]
    assert stat.S_IMODE(os.lstat(root / "semantic.json").st_mode) == 0o600
    with pytest.raises(AppError) as err:
        install_semantic(root, semantic_document())
    assert err.value.code == "semantic_exists"
    install_semantic(root, semantic_document(), replace=True)
    assert stat.S_IMODE(os.lstat(root / "semantic.json").st_mode) == 0o600


def test_hidden_and_unknown_assets_are_rejected_by_the_gateway(tmp_path):
    root = imported(tmp_path, "saas_billing")
    session = AppSession.open(root)
    hidden = session.describe("main.billing_notes")
    assert hidden.status == "rejected" and hidden.result is None and not hidden.evidence_ids
    assert any("unknown_asset" in line for line in hidden.limitations)
    profile = session.profile("main.accounts", ["account_id", "nonexistent"])
    assert profile.status in {"rejected", "needs_verification", "run_error"} and not profile.certified
    with pytest.raises(AppError):
        session.describe("main.accounts; DROP TABLE accounts")


def test_over_budget_publishes_nothing(tmp_path):
    root = imported(tmp_path, "saas_billing")
    session = AppSession.open(root, budget={"max_tool_attempts": 1})
    obs = session.compute("commitment_gap", "1")
    assert obs.status == "budget_exhausted" and obs.value is None and not obs.certified


def test_cross_snapshot_evidence_is_rejected(tmp_path):
    a = imported(tmp_path, "saas_billing", name="ws_a")
    obs = AppSession.open(a).compute("paid_invoice_total", "1")
    assert obs.evidence and obs.evidence.all_verified
    b = orders_payments(tmp_path, CLEAN_ORDERS, CLEAN_PAYMENTS, name="ws_b")
    shutil.copytree(a / "evidence", b / "evidence")
    for p in [b / "evidence", *(b / "evidence").iterdir()]:
        os.chmod(p, 0o700 if p.is_dir() else 0o600)
    session_b = AppSession.open(b)
    mixed = load_run(b, task_id=None, trace_ref=None, evidence_ids=obs.evidence_ids, snapshot_id=session_b.snapshot_id)
    assert not mixed.all_verified and not mixed.evidence
    assert any("snapshot mismatch" in e for e in mixed.integrity_errors)


def test_tampered_evidence_is_detected(tmp_path):
    root = imported(tmp_path, "saas_billing")
    obs = AppSession.open(root).compute("paid_invoice_total", "1")
    target = root / "evidence" / f"{obs.evidence_ids[-1]}.payload.json"
    os.chmod(target, 0o600)
    target.write_text(target.read_text().replace("280000", "999999"))
    again = load_run(root, task_id=obs.task_id, trace_ref=obs.trace_ref, evidence_ids=obs.evidence_ids, snapshot_id=obs.snapshot_id)
    assert not again.all_verified


# ------------------------------------------------------------ deterministic analysis


def test_exploration_report_is_deterministic_and_flags_data_issues(tmp_path):
    root = imported(tmp_path, "saas_billing")
    one = explore(AppSession.open(root))
    two = explore(AppSession.open(root))
    def stable(report):
        data = report.as_dict()
        for asset in data["assets"]:
            asset.pop("evidence_ids")
        for rel in data["relationships"]:
            rel.pop("evidence_id")
        return data["assets"], data["relationships"]

    assert one.status == "completed" and stable(one) == stable(two)
    assert not any(o.certified for o in one.observations), "observations are never certified"
    assert [a.asset_id for a in one.assets] == ["main.accounts", "main.invoices"], "the hidden asset is not visible"
    rel = one.relationships[0]
    assert (rel.left, rel.right, rel.observed_cardinality, rel.unmatched_child_keys) == ("main.accounts", "main.invoices", "one_to_many", "none")
    assert rel.status == "observed_unconfirmed" and rel.evidence_id
    notes = next(c for a in one.assets for c in a.columns if c.name == "notes")
    assert any("instruction_like_text_observed" in f for f in notes.flags)
    assert "[REDACTED]" in str(notes.minimum) and "synthetic-saas-secret" not in json.dumps(one.as_dict())
    assert one.evidence_verified and len(one.evidence_ids) == 6  # list + 2 describe + 2 profile + 1 relationship


def test_exploration_flags_orphans_and_duplicate_keys(tmp_path):
    root = orders_payments(tmp_path, CLEAN_ORDERS + [[2, "completed", 3000]], CLEAN_PAYMENTS + [[6, 99, "captured", 700]])
    report = explore(AppSession.open(root))
    orders = next(a for a in report.assets if a.asset_id == "main.orders")
    order_id = next(c for c in orders.columns if c.name == "order_id")
    assert "key_like_name_has_duplicate_values" in order_id.flags
    # order_id is not unique, so it is not offered as a parent key: no unconfirmed relationship is proposed from it
    assert not any(r.left == "main.orders" and r.left_column == "order_id" for r in report.relationships)


def test_exploration_orphans_flagged_on_unique_parent(tmp_path):
    root = orders_payments(tmp_path, CLEAN_ORDERS, CLEAN_PAYMENTS + [[6, 99, "captured", 700]])
    rel = explore(AppSession.open(root)).relationships[0]
    assert "orphan_child_keys" in rel.flags and rel.unmatched_child_keys != "none"


# ------------------------------------------------------------ permission gate (I06 app side)


def test_app_refuses_existing_insecure_workspace_and_changes_nothing(tmp_path):
    root = imported(tmp_path, "saas_billing")
    os.chmod(root / "policy.json", 0o644)
    before = tree_state(root)
    for opener in (lambda: AppSession.open(root), lambda: check_workspace(root), lambda: summarize(root), lambda: bi.policy_view(root)):
        with pytest.raises(AppError) as err:
            opener()
        assert err.value.code == "workspace_insecure"
    assert tree_state(root) == before, "the application never chmods or rewrites an existing workspace"
    req = HybridRequest(workspace=root, task_kind="candidate")
    with pytest.raises(AppError):
        run_hybrid(req)


def test_symlink_and_foreign_owner_are_refused(tmp_path, monkeypatch):
    root = imported(tmp_path, "saas_billing")
    link = root / "audit.jsonl"
    os.symlink(root / "policy.json", link)
    with pytest.raises(AppError) as err:
        check_workspace(root)
    assert err.value.code in {"symlink_escape", "workspace_invalid"}
    link.unlink()
    check_workspace(root)
    monkeypatch.setattr(os, "geteuid", lambda: 4242)
    with pytest.raises(AppError) as err:
        check_workspace(root)
    assert err.value.code == "workspace_not_owned"


def test_each_call_rechecks_the_boundary(tmp_path):
    root = imported(tmp_path, "saas_billing")
    session = AppSession.open(root)
    assert session.compute("paid_invoice_total", "1").certified
    os.chmod(root / "manifest.json", 0o664)
    obs = session.compute("paid_invoice_total", "1")
    assert obs.status == "run_error" and obs.value is None and not obs.evidence_ids
    assert any("binding_changed: workspace_insecure" in line for line in obs.limitations)


def test_source_files_are_untouched_by_every_app_path(tmp_path):
    files = prepared(tmp_path, "saas_billing")
    before = tree_state(files)
    root = imported(tmp_path, "saas_billing", name="ws2")
    session = AppSession.open(root)
    explore(session)
    session.compute("commitment_gap", "1")
    run_hybrid(HybridRequest(workspace=root, task_kind="candidate"))
    assert tree_state(files) == before


# ------------------------------------------------------------ I05 hybrid


def test_scripted_hybrid_is_labelled_simulated_and_needs_verification(tmp_path):
    root = imported(tmp_path, "saas_billing")
    run = run_hybrid(HybridRequest(workspace=root, task_kind="candidate"))
    assert run.status == "completed" and run.mode == "scripted"
    assert "not a model" in run.label and "simulated" in run.label
    assert run.needs_verification and "unconfirmed" in run.note
    assert run.proposals and all(p.approved is False for p in run.proposals)
    assert {p.kind for p in run.proposals} >= {"grain", "key", "relationship"}
    execution = run.result["execution"]
    assert execution["model_id"] is None or execution["adapter_label"] != "openai-compatible"
    assert run.evidence is not None and run.evidence.all_verified
    semantic_before = (root / "semantic.json").read_bytes()
    run_hybrid(HybridRequest(workspace=root, task_kind="profile"))
    assert (root / "semantic.json").read_bytes() == semantic_before, "candidates never write the semantic config"


def test_real_run_without_opt_in_or_credentials_never_starts_the_kernel(tmp_path, monkeypatch):
    root = imported(tmp_path, "saas_billing")
    monkeypatch.delenv(API_KEY_ENV, raising=False)
    monkeypatch.delenv(BASE_URL_ENV, raising=False)
    import subprocess

    def boom(*a, **k):
        raise AssertionError("the kernel must not start")

    monkeypatch.setattr(subprocess, "run", boom)
    refused = run_hybrid(HybridRequest(workspace=root, task_kind="candidate", real=True, model="m"))
    assert refused.status == "REFUSED" and not refused.ran and "opt-in" in refused.reason
    blocked = run_hybrid(HybridRequest(workspace=root, task_kind="candidate", real=True, model="m", accept_egress=True))
    assert blocked.status == "BLOCKED" and not blocked.ran and "No scripted result was substituted" in blocked.reason
    assert blocked.label.startswith("hybrid / real model")


def test_attempt_cap_blocks_before_the_kernel_starts(tmp_path, monkeypatch):
    root = imported(tmp_path, "saas_billing")
    monkeypatch.setenv(API_KEY_ENV, "k")
    monkeypatch.setenv(BASE_URL_ENV, "https://example.invalid")
    ledger = AttemptLedger(tmp_path / "ledger.jsonl", per_model_cap=3, total_cap=40)
    ledger.record(model="m", attempts=2, status="needs_verification", run_status="needs_verification", tokens=None, duration_s=1.0, task="candidate")
    assert ledger.remaining("m") == 1
    import subprocess

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(AssertionError("kernel must not start")))
    run = run_hybrid(HybridRequest(workspace=root, task_kind="candidate", real=True, model="m", accept_egress=True), ledger=ledger)
    assert run.status == "BLOCKED" and "attempt cap" in run.reason
    # the blocked run recorded nothing new; the ledger file written by record() above is private
    assert stat.S_IMODE(os.lstat(tmp_path / "ledger.jsonl").st_mode) == 0o600


def test_child_environment_drops_foreign_secrets(monkeypatch):
    monkeypatch.setenv("HCC_LLM_API_KEY", "other-provider-key")
    monkeypatch.setenv("MY_SERVICE_TOKEN", "t")
    monkeypatch.setenv(API_KEY_ENV, "operator-key")
    monkeypatch.setenv(BASE_URL_ENV, "https://example.invalid")
    scripted = child_environment(False)
    real = child_environment(True)
    for env in (scripted, real):
        assert "HCC_LLM_API_KEY" not in env and "MY_SERVICE_TOKEN" not in env
    assert API_KEY_ENV not in scripted and BASE_URL_ENV not in scripted
    assert real[API_KEY_ENV] == "operator-key" and real[BASE_URL_ENV] == "https://example.invalid"


class _Provider(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)
        self.server.seen.append((self.headers.get("Authorization"), body))
        reply = {
            "id": "x",
            "model": "stub-model",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {"id": "call_1", "type": "function", "function": {"name": "submit_action", "arguments": json.dumps({"action": "abstain", "reason": "stub provider abstains"})}}
                        ],
                    },
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        }
        raw = json.dumps(reply).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args):
        return


def test_real_path_with_local_stub_provider_is_labelled_real_and_counted(tmp_path, monkeypatch):
    root = imported(tmp_path, "saas_billing")
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Provider)
    server.seen = []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        monkeypatch.setenv(API_KEY_ENV, "test-key-123")
        monkeypatch.setenv(BASE_URL_ENV, f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setenv("HCC_LLM_API_KEY", "must-not-leak")
        ledger = AttemptLedger(tmp_path / "ledger.jsonl", per_model_cap=20, total_cap=40)
        run = run_hybrid(HybridRequest(workspace=root, task_kind="candidate", real=True, model="stub-model", accept_egress=True), ledger=ledger)
    finally:
        server.shutdown()
    assert run.mode == "real" and run.label == "hybrid / real model stub-model"
    assert run.status in {"needs_verification", "completed", "run_error"}
    assert run.needs_verification
    assert len(server.seen) >= 1 and server.seen[0][0] == "Bearer test-key-123"
    body = b"".join(item[1] for item in server.seen)
    assert b"must-not-leak" not in body and b"test-key-123" not in body
    used, by_model = ledger.used()
    assert by_model == {"stub-model": run.model_calls} and used == run.model_calls >= 1
    assert "test-key-123" not in (tmp_path / "ledger.jsonl").read_text()
