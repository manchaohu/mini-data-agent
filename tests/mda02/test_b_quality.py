"""MDA-02 B / V02: Data Quality Agent. Numbers are checked against stdlib oracles on the source CSV files."""

from __future__ import annotations

import copy
import json
import os
import socket

import pytest

from mini_data_agent.app import AppError
from mini_data_agent.app.session import AppSession
from mini_data_agent.pro import components, domains, quality
from tests.mda02.support import BUDGET, child_events, dup_stats, inject_child, process_exists, requires_pro

pytestmark = requires_pro


def run(built, domain, **options):
    session = built.session()
    ruleset = quality.ruleset_from_document(session, domains.quality_rules(domain))
    return quality.run_quality(session, ruleset, quality.QualityOptions(**options), persist=False), session


def by_id(report):
    return {r["rule_id"]: r for r in report["rules"]}


def test_retail_planted_faults_are_found_exactly_and_match_independent_counts(retail_dq):
    report, _ = run(retail_dq, "retail_sales")
    rules = by_id(report)
    orders, refunds = retail_dq.csv("orders"), retail_dq.csv("refunds")
    faults = retail_dq.truth["faults"]
    groups, rows = dup_stats(orders, "order_id")
    assert rules["orders_pk_unique"]["failed_rows"] == rows == 2 * len(faults["duplicate_order_ids"])
    assert rules["orders_pk_unique"]["failed_groups"] == groups == len(faults["duplicate_order_ids"])
    assert rules["orders_pk_unique"]["checked_rows"] == len(orders)
    nulls = sum(1 for r in orders if r["customer_id"] == "")
    assert rules["orders_customer_present"]["failed_rows"] == nulls == len(faults["null_customer_orders"])
    assert rules["orders_customer_present"]["null_rows"] == nulls
    negatives = sum(1 for r in orders if int(r["amount_cents"]) < 0)
    assert rules["orders_amount_range"]["failed_rows"] == negatives == len(faults["negative_amount_orders"])
    bad_status = sum(1 for r in orders if r["status"] not in ("completed", "pending", "cancelled"))
    assert rules["orders_status_values"]["failed_rows"] == bad_status == len(faults["bad_status_orders"])
    ship_before = sum(1 for r in orders if r["ship_date"] < r["order_date"])
    assert rules["orders_ship_not_before_order"]["failed_rows"] == ship_before == len(faults["ship_before_order_orders"])
    ids = {r["order_id"] for r in orders}
    orphans = sum(1 for r in refunds if r["order_id"] not in ids)
    assert rules["refunds_order_exists"]["failed_rows"] == orphans == len(faults["orphan_refund_ids"])
    assert rules["refunds_order_exists"]["checked_rows"] == len(refunds)
    assert rules["orders_not_empty"]["status"] == "passed"
    assert report["status"] == "completed" and report["verdict"] == "rule_failed"
    assert all(r["status"] == "rule_failed" for k, r in rules.items() if k != "orders_not_empty")


def test_logistics_second_domain_matches_independent_counts(logistics_dq):
    report, _ = run(logistics_dq, "logistics")
    rules = by_id(report)
    shipments, incidents = logistics_dq.csv("shipments"), logistics_dq.csv("incidents")
    faults = logistics_dq.truth["faults"]
    assert rules["shipments_pk_unique"]["failed_rows"] == 2 * len(faults["duplicate_shipment_ids"]) == dup_stats(shipments, "shipment_id")[1]
    assert rules["shipments_depot_present"]["failed_rows"] == sum(1 for r in shipments if r["depot_id"] == "") == len(faults["null_depot_shipments"])
    assert rules["shipments_fee_range"]["failed_rows"] == sum(1 for r in shipments if int(r["fee_cents"]) < 0) == len(faults["negative_fee_shipments"])
    assert rules["shipments_delivery_after_ship"]["failed_rows"] == sum(1 for r in shipments if r["delivered_on"] < r["shipped_on"]) == len(faults["delivered_before_shipped"])
    ids = {r["shipment_id"] for r in shipments}
    assert rules["incidents_shipment_exists"]["failed_rows"] == sum(1 for r in incidents if r["shipment_id"] not in ids) == len(faults["orphan_incident_ids"])
    depots = {r["depot_id"] for r in logistics_dq.csv("depots")}
    non_null = [r for r in shipments if r["depot_id"] != ""]
    assert rules["shipments_depot_exists"]["failed_rows"] == sum(1 for r in non_null if r["depot_id"] not in depots) == 0
    assert rules["shipments_depot_exists"]["status"] == "passed"
    assert rules["shipments_depot_exists"]["checked_rows"] == len(non_null)  # a NULL key is not an orphan and is not counted


def test_clean_data_passes_everything_and_every_rule_names_its_executor(retail_clean):
    report, _ = run(retail_clean, "retail_sales")
    assert report["status"] == "completed" and report["verdict"] == "passed"
    assert {r["status"] for r in report["rules"]} == {"passed"}
    for r in report["rules"]:
        assert r["executor"] in ("great_expectations", "duckdb_gateway")
        assert r["coverage"]["scope"] == "full" and r["coverage"]["sampled"] is False
        assert r["checked_rows"] > 0 and r["evidence_ids"]


def test_great_expectations_is_really_called_and_agrees_with_duckdb(retail_dq, monkeypatch, tmp_path):
    import great_expectations as gx

    # MDA-02-RF3: GX runs in the isolated child. The spy is installed on the real Batch.validate INSIDE the child (iso_child.py)
    # and logs every call.
    log = inject_child(monkeypatch, tmp_path, "spy_gx")
    report, _ = run(retail_dq, "retail_sales")
    events = child_events(log)
    assert sum(1 for e in events if e["event"] == "validate") >= 1 and len({e["pid"] for e in events}) == 1  # one child for the whole run
    assert not any(process_exists(e["pid"]) for e in events)  # and it has been reaped
    third = report["third_party"]["main.orders"]
    assert third["status"] == "completed" and third["version"] == gx.__version__ == components.version_of("great_expectations")
    assert third["rows_read"] == len(retail_dq.csv("orders")) and third["input_sha256"]
    gx_rules = [r for r in report["rules"] if r["executor"] == "great_expectations"]
    assert len(gx_rules) == 6
    for r in gx_rules:
        names = {e["executor"] for e in r["executors"]}
        assert names == {"duckdb_gateway", "great_expectations"} and r["cross_check"]["agree"] is True


def test_disagreement_between_executors_is_needs_verification_never_a_pass(retail_clean, monkeypatch, tmp_path):
    inject_child(monkeypatch, tmp_path, "wrong_gx")  # the child's Great Expectations result is corrupted: failed=1 wherever a count exists
    report, _ = run(retail_clean, "retail_sales")
    rules = by_id(report)
    assert rules["orders_pk_unique"]["status"] == "needs_verification"
    assert rules["orders_pk_unique"]["cross_check"]["agree"] is False
    assert "disagreement" in " ".join(rules["orders_pk_unique"]["reasons"])
    assert report["status"] == "needs_verification" and report["verdict"] == "incomplete"


def test_missing_adapter_is_blocked_and_never_reported_as_a_third_party_result(retail_dq, monkeypatch):
    real = components.probe

    def probe(key):
        info = real(key)
        return {**info, "importable": False} if key == "great_expectations" else info

    monkeypatch.setattr(components, "probe", probe)
    report, _ = run(retail_dq, "retail_sales")
    assert str(report["third_party_quality_adapter"]).startswith("BLOCKED")
    assert report["third_party"] == {}
    assert {r["executor"] for r in report["rules"]} == {"duckdb_gateway"}
    assert by_id(report)["orders_pk_unique"]["failed_rows"] == 14  # the deterministic rules still ran, exactly
    forced, _ = run(retail_dq, "retail_sales", executor="gx")
    assert forced["status"] == "BLOCKED" and forced["rules"] == []


def test_row_budget_skips_the_third_party_adapter_but_never_samples(retail_dq):
    report, _ = run(retail_dq, "retail_sales", gx_max_rows=100)
    third = report["third_party"]["main.orders"]
    assert third["status"] == "skipped_over_budget" and third["rows_read"] == 0
    rules = by_id(report)
    assert rules["orders_pk_unique"]["executor"] == "duckdb_gateway" and rules["orders_pk_unique"]["failed_rows"] == 14
    assert rules["orders_pk_unique"]["coverage"]["sampled"] is False
    assert report["coverage"]["sampling"].startswith("none")


def test_truncated_pages_make_the_third_party_run_incomplete_not_full(retail_dq):
    session = AppSession.open(retail_dq.workspace, budget={"max_rows": 1000, "max_output_bytes": 700})
    ruleset = quality.ruleset_from_document(session, domains.quality_rules("retail_sales"))
    report = quality.run_quality(session, ruleset, persist=False)
    third = report["third_party"]["main.orders"]
    assert third["status"] == "incomplete" and "trunc" in third["reason"]
    rules = by_id(report)
    for r in rules.values():
        assert r["executor"] in ("duckdb_gateway",)
    assert rules["orders_pk_unique"]["failed_rows"] == 14


def test_statement_budget_exhaustion_is_never_a_pass(retail_clean):
    report, _ = run(retail_clean, "retail_sales", statement_budget=1)
    rules = by_id(report)
    assert report["status"] == "budget_exhausted" and report["verdict"] != "passed"
    # rules that needed a statement the budget stopped are not passed; the one aggregate that did run is exact
    for rule_id in ("orders_pk_unique", "refunds_order_exists"):
        assert rules[rule_id]["status"] == "budget_exhausted" and rules[rule_id]["failed_rows"] is None
    assert report["evidence"]["ledger"]["statements_run"] == 1


@pytest.mark.parametrize(
    "mutate,code",
    [
        (lambda d: d.update(status="draft"), "ruleset_not_confirmed"),
        (lambda d: d.update(scope_id="other"), "scope_mismatch"),
        (lambda d: d["rules"][0].update(asset="main.internal_notes"), "unauthorized_asset"),
        (lambda d: d["rules"][1].update(column="nope"), "unknown_column"),
        (lambda d: d["rules"][1].update(column="customer_id; DROP TABLE orders"), "invalid_identifier"),
        (lambda d: d["rules"][3].update(values=["a' OR '1'='1"]), "invalid_literal"),
        (lambda d: d["rules"][2].update(min=float("nan")), "invalid_literal"),
        (lambda d: d["rules"][2].update(min=True), "invalid_literal"),
        (lambda d: d["rules"][0].update(sql="DROP TABLE main.orders"), "rule_unknown_field"),
        (lambda d: d["rules"].append(copy.deepcopy(d["rules"][0])), "duplicate_rule_id"),
        (lambda d: d["rules"][4].update(op="~"), "rule_cross_field"),
        (lambda d: d.update(rules=[]), "ruleset_rules"),
        (lambda d: d.update(extra=1), "ruleset_unknown_field"),
        (lambda d: d["rules"][1].update(type="regex"), "rule_type"),
    ],
)
def test_a_bad_or_unapproved_rule_set_is_refused_before_any_statement_runs(retail_dq, mutate, code):
    document = copy.deepcopy(domains.quality_rules("retail_sales"))
    mutate(document)
    session = retail_dq.session()
    with pytest.raises(AppError) as err:
        quality.ruleset_from_document(session, document)
    assert err.value.code == code


def test_tolerance_is_explicit_and_counts_stay_exact(retail_dq):
    document = copy.deepcopy(domains.quality_rules("retail_sales"))
    document["rules"][2]["max_failed_rows"] = 5  # exactly the number of negative amounts
    document["rules"][1]["max_failed_rows"] = 8  # one fewer than the number of NULL customers
    session = retail_dq.session()
    report = quality.run_quality(session, quality.ruleset_from_document(session, document), persist=False)
    rules = by_id(report)
    assert rules["orders_amount_range"]["status"] == "passed" and rules["orders_amount_range"]["failed_rows"] == 5
    assert rules["orders_customer_present"]["status"] == "rule_failed" and rules["orders_customer_present"]["failed_rows"] == 9


def test_samples_are_limited_authorized_columns_only(retail_dq):
    report, _ = run(retail_dq, "retail_sales", sample_limit=3)
    for r in report["rules"]:
        assert len(r["samples"]) <= 3
    sample = by_id(report)["orders_customer_present"]["samples"][0]
    assert set(sample) == {"order_id", "customer_id"}
    text = json.dumps(report)
    assert "synthetic-retail-secret" not in text and "internal_notes" not in text


def test_report_is_stored_private_verifiable_and_tamper_evident(tmp_path, retail_dq):
    import shutil

    from mini_data_agent.pro.report import verify_report
    from tests.mda02.support import modes

    root = tmp_path / "ws"
    shutil.copytree(retail_dq.workspace, root, symlinks=True)
    session = AppSession.open(root, budget=dict(BUDGET))
    report = quality.run_quality(session, quality.ruleset_from_document(session, domains.quality_rules("retail_sales")))
    name = report["report_name"]
    assert verify_report(root, name)["verified"] is True
    assert all(m == 0o700 for k, m in modes(root / "pro").items() if os.path.isdir(root / "pro" / k)) and all(m == 0o600 for k, m in modes(root / "pro").items() if os.path.isfile(root / "pro" / k))
    path = root / "pro" / "reports" / f"{name}.json"
    original = path.read_text()
    path.write_text(original.replace('"verdict": "rule_failed"', '"verdict": "passed"'))
    path.chmod(0o600)
    assert verify_report(root, name)["verified"] is False  # the report edit is detected
    path.write_text(original)
    evidence_id = report["evidence"]["evidence_ids"][0]
    record = root / "evidence" / f"{evidence_id}.payload.json"
    data = record.read_bytes()
    record.write_bytes(data.replace(b"1", b"2", 1))
    assert verify_report(root, name)["verified"] is False  # evidence tampering is detected


def test_no_network_no_telemetry_and_no_files_written_by_the_third_party(retail_dq, tmp_path, monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("network access attempted")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    before = set(os.listdir(cwd))
    report, _ = run(retail_dq, "retail_sales")
    assert report["third_party"]["main.orders"]["status"] == "completed"
    assert set(os.listdir(cwd)) == before
    assert os.environ.get("GX_ANALYTICS_ENABLED") == "False"


def test_repeat_runs_give_identical_numbers(retail_dq):
    one, _ = run(retail_dq, "retail_sales")
    two, _ = run(retail_dq, "retail_sales")
    key = lambda rep: [(r["rule_id"], r["status"], r["checked_rows"], r["failed_rows"], r["null_rows"]) for r in rep["rules"]]  # noqa: E731
    assert key(one) == key(two)
    assert one["run_id"] != two["run_id"] and one["parameters_hash"] == two["parameters_hash"]


def test_empty_table_and_all_null_column_cannot_pass(tmp_path):
    from mini_data_agent.importer import ImportConfig, ImportLimits, SourceSpec, import_workspace
    from tests.mda01.support import write_csv

    empty = write_csv(tmp_path / "empty.csv", ["id", "amount", "note"], [])
    nulls = write_csv(tmp_path / "nulls.csv", ["id", "amount", "note"], [[1, "", "a"], [2, "", "b"], [3, "", "c"]])
    cfg = ImportConfig("t", "scope-t", (SourceSpec(path=str(empty), format="csv", asset="empty_t", column_types=(("id", "BIGINT"), ("amount", "BIGINT"), ("note", "VARCHAR"))), SourceSpec(path=str(nulls), format="csv", asset="null_t", column_types=(("id", "BIGINT"), ("amount", "BIGINT"), ("note", "VARCHAR")))), ImportLimits())
    ws = import_workspace(cfg, tmp_path / "ws").workspace
    session = AppSession.open(ws, budget=dict(BUDGET))
    document = {
        "schema": "mda.quality.1", "ruleset_id": "edge", "version": "1", "scope_id": "scope-t", "status": "confirmed",
        "rules": [
            {"rule_id": "empty_id_required", "type": "not_null", "asset": "main.empty_t", "column": "id"},
            {"rule_id": "empty_unique", "type": "unique", "asset": "main.empty_t", "columns": ["id"]},
            {"rule_id": "empty_has_rows", "type": "row_count", "asset": "main.empty_t", "min": 1},
            {"rule_id": "null_amount_range", "type": "range", "asset": "main.null_t", "column": "amount", "min": 0},
            {"rule_id": "null_amount_required", "type": "not_null", "asset": "main.null_t", "column": "amount"},
            {"rule_id": "null_unique_amount", "type": "unique", "asset": "main.null_t", "columns": ["amount"]},
            {"rule_id": "null_id_unique", "type": "unique", "asset": "main.null_t", "columns": ["id"]},
        ],
    }
    report = quality.run_quality(session, quality.ruleset_from_document(session, document), persist=False)
    rules = by_id(report)
    assert rules["empty_id_required"]["status"] == "needs_verification" and "empty_table" in rules["empty_id_required"]["reasons"][0]
    assert rules["empty_unique"]["status"] == "needs_verification"
    assert rules["empty_has_rows"]["status"] == "rule_failed"  # an empty table is exactly what row_count measures
    assert rules["null_amount_range"]["status"] == "needs_verification" and "no_rows_checked" in rules["null_amount_range"]["reasons"][0]
    assert rules["null_amount_required"]["status"] == "rule_failed" and rules["null_amount_required"]["failed_rows"] == 3
    assert rules["null_unique_amount"]["status"] == "needs_verification"
    assert rules["null_id_unique"]["status"] == "passed" and rules["null_id_unique"]["checked_rows"] == 3
    assert report["verdict"] == "rule_failed" and report["status"] == "needs_verification"


def test_instruction_like_and_secret_text_in_data_never_reaches_the_report(tmp_path):
    from mini_data_agent.app import demo
    from mini_data_agent.importer import import_workspace, load_config_file

    files = tmp_path / "files"
    demo.prepare("saas_billing", files)
    ws = import_workspace(load_config_file(files / "import.json"), tmp_path / "ws").workspace
    session = AppSession.open(ws, budget=dict(BUDGET))
    document = {
        "schema": "mda.quality.1", "ruleset_id": "notes", "version": "1", "scope_id": "scope-saas", "status": "confirmed",
        "rules": [{"rule_id": "notes_known", "type": "value_set", "asset": "main.accounts", "column": "notes", "values": ["renewal in Q3"], "sample_columns": ["notes", "account_id"]}],
    }
    # the charset check refuses a free-text value set member with spaces? it allows spaces; the data itself is the probe
    report = quality.run_quality(session, quality.ruleset_from_document(session, document), persist=False)
    text = json.dumps(report)
    assert "synthetic-saas-secret" not in text
    assert report["third_party"]["main.accounts"]["status"] in ("incomplete", "completed")
    entry = report["rules"][0]
    assert entry["status"] == "rule_failed"
    assert any("[REDACTED]" in json.dumps(s) or "SYSTEM" in json.dumps(s) for s in entry["samples"])  # shown as data, secret removed


def test_every_rule_type_agrees_between_executors_and_with_the_oracle(retail_dq):
    orders = retail_dq.csv("orders")
    document = {
        "schema": "mda.quality.1", "ruleset_id": "alltypes", "version": "1", "scope_id": "scope-retail-sales", "status": "confirmed",
        "rules": [
            {"rule_id": "date_in_range", "type": "range", "asset": "main.orders", "column": "order_date", "min": "2026-01-01", "max": "2026-03-30"},
            {"rule_id": "date_lower_only", "type": "range", "asset": "main.orders", "column": "order_date", "min": "2026-01-02"},
            {"rule_id": "qty_values", "type": "value_set", "asset": "main.orders", "column": "quantity", "values": [1, 2, 3]},
            {"rule_id": "region_not_blank", "type": "not_blank", "asset": "main.orders", "column": "region"},
            {"rule_id": "composite_unique", "type": "unique", "asset": "main.orders", "columns": ["order_id", "customer_id"]},
            {"rule_id": "ship_after_strict", "type": "cross_field", "asset": "main.orders", "left": "ship_date", "op": ">", "right": "order_date"},
            {"rule_id": "ship_le_order", "type": "cross_field", "asset": "main.orders", "left": "ship_date", "op": "<=", "right": "order_date"},
            {"rule_id": "ship_lt_order", "type": "cross_field", "asset": "main.orders", "left": "ship_date", "op": "<", "right": "order_date"},
            {"rule_id": "ship_eq_order", "type": "cross_field", "asset": "main.orders", "left": "ship_date", "op": "=", "right": "order_date"},
            {"rule_id": "dates_differ", "type": "cross_field", "asset": "main.orders", "left": "ship_date", "op": "!=", "right": "order_date"},
            {"rule_id": "rows_between", "type": "row_count", "asset": "main.orders", "min": 1, "max": 100},
        ],
    }
    report, _ = run_doc(retail_dq, document)
    rules = by_id(report)
    assert rules["date_in_range"]["failed_rows"] == sum(1 for r in orders if r["order_date"] > "2026-03-30") > 0
    assert rules["date_lower_only"]["failed_rows"] == sum(1 for r in orders if r["order_date"] < "2026-01-02") > 0
    assert rules["qty_values"]["failed_rows"] == sum(1 for r in orders if int(r["quantity"]) not in (1, 2, 3)) > 0
    assert rules["region_not_blank"]["status"] == "passed" and rules["region_not_blank"]["checked_rows"] == len(orders)
    dup_pairs: dict[tuple[str, str], int] = {}
    for r in orders:
        if r["customer_id"] != "":
            dup_pairs[(r["order_id"], r["customer_id"])] = dup_pairs.get((r["order_id"], r["customer_id"]), 0) + 1
    assert rules["composite_unique"]["failed_rows"] == sum(c for c in dup_pairs.values() if c > 1)
    assert rules["composite_unique"]["checked_rows"] == sum(1 for r in orders if r["customer_id"] != "") and rules["composite_unique"]["null_rows"] == sum(1 for r in orders if r["customer_id"] == "")
    assert rules["ship_after_strict"]["failed_rows"] == sum(1 for r in orders if not r["ship_date"] > r["order_date"])
    assert rules["ship_le_order"]["failed_rows"] == sum(1 for r in orders if not r["ship_date"] <= r["order_date"])
    assert rules["ship_lt_order"]["failed_rows"] == sum(1 for r in orders if not r["ship_date"] < r["order_date"])
    assert rules["ship_eq_order"]["failed_rows"] == sum(1 for r in orders if r["ship_date"] != r["order_date"])
    assert rules["dates_differ"]["executor"] == "duckdb_gateway" and rules["dates_differ"]["failed_rows"] == sum(1 for r in orders if r["ship_date"] == r["order_date"])
    assert rules["rows_between"]["status"] == "rule_failed" and rules["rows_between"]["observed_row_count"] == len(orders)
    for rule_id, r in rules.items():
        if rule_id != "dates_differ":
            assert r["executor"] == "great_expectations" and r["cross_check"]["agree"] is True, rule_id


def run_doc(built, document):
    session = built.session()
    return quality.run_quality(session, quality.ruleset_from_document(session, document), persist=False), session
