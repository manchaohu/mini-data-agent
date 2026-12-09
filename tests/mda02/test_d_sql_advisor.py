"""MDA-02 D / V04: SQL Advisor. Gate, snapshot equivalence, plans and timings, wrong rewrites, refusals."""

from __future__ import annotations

import pytest

from mini_data_agent.pro import model as pro_model
from mini_data_agent.pro import sql_advisor
from tests.mda02.support import build, requires_pro, sha256

pytestmark = requires_pro


@pytest.fixture(scope="module")
def dq(shared):
    return build(shared, "retail_sales", "dq", name="adv-dq", events=10, per_day=30)


@pytest.fixture(scope="module")
def clean(shared):
    return build(shared, "retail_sales", "clean", name="adv-clean", events=0, per_day=30)


def advise(built, sql, **kw):
    return sql_advisor.run_advisor(built.session(), sql, persist=False, **kw)


def cand(report, cid):
    return next(c for c in report["candidates"] if c["candidate_id"] == cid)


UNION_DISJOINT = "SELECT event_id AS k FROM main.order_events WHERE event_type = 'created' UNION SELECT event_id AS k FROM main.order_events WHERE event_type = 'paid'"
UNION_OVERLAP = "SELECT order_id AS k FROM main.order_events WHERE event_type = 'created' UNION SELECT order_id AS k FROM main.order_events WHERE event_type = 'paid'"


def test_valid_rewrite_is_equal_on_the_snapshot_with_plans_and_raw_timings(dq):
    report = advise(dq, UNION_DISJOINT, repeats=3)
    events = dq.csv("order_events")
    expected = sum(1 for r in events if r["event_type"] in ("created", "paid"))
    c = cand(report, "union_to_union_all")
    assert c["verdict"] == "equivalent_on_snapshot" and c["comparison"]["differing_groups"] == 0
    assert c["comparison"]["left_rows"] == c["comparison"]["right_rows"] == expected  # event ids are unique, so UNION == UNION ALL here
    assert "UNION ALL" in c["sql"] and "snapshot only" not in c["reason"]
    # plans and measurements
    assert "UNION" in report["original"]["plan"]["explain"].upper() or "Hash" in report["original"]["plan"]["explain"]
    assert c["plan"]["explain"] and c["plan"]["explain_status"] == "ok"
    assert len(report["original"]["timing_ms"]["runs"]) == 3 == len(c["timing_ms"]["runs"])
    assert all(isinstance(x, float) and x > 0 for x in report["original"]["timing_ms"]["runs"] + c["timing_ms"]["runs"])
    assert report["original"]["timing_ms"]["warmup"] > 0 and c["timing_ms"]["warmup"] > 0
    perf = c["performance"]
    assert perf["verdict"] in ("candidate_faster", "candidate_slower", "not_demonstrated") and "all candidate runs" in perf["rule"]
    assert isinstance(perf["same_physical_plan_shape"], bool)
    assert report["recommendation"]["action"] in ("consider", "optional") and report["status"] == "completed"
    assert "not a proof for other data" in report["limitations"][0]


def test_a_rewrite_that_is_not_equal_is_caught_with_samples_and_never_recommended(dq):
    report = advise(dq, UNION_OVERLAP, measure=False)
    c = cand(report, "union_to_union_all")
    events = dq.csv("order_events")
    created = {r["order_id"] for r in events if r["event_type"] == "created"}
    paid = {r["order_id"] for r in events if r["event_type"] == "paid"}
    rows_created = sum(1 for r in events if r["event_type"] == "created")
    rows_paid = sum(1 for r in events if r["event_type"] == "paid")
    assert c["verdict"] == "different"
    assert c["comparison"]["left_rows"] == len(created | paid) and c["comparison"]["right_rows"] == rows_created + rows_paid
    assert c["comparison"]["differing_groups"] == len(created & paid) and c["comparison"]["difference_samples"]
    assert report["recommendation"]["action"] == "keep_original" or cand(report, "sqlglot_optimizer")["verdict"] == "equivalent_on_snapshot"
    assert "performance" not in c


def test_not_in_versus_not_exists_depends_on_nulls_and_is_labelled_risky(dq, clean):
    sql = "SELECT customer_id AS k FROM main.customers WHERE customer_id NOT IN (SELECT customer_id FROM main.orders)"
    with_nulls = advise(dq, sql, measure=False)
    c = cand(with_nulls, "not_in_to_not_exists")
    orders, customers = dq.csv("orders"), dq.csv("customers")
    has_orders = {r["customer_id"] for r in orders if r["customer_id"] != ""}
    without = [r for r in customers if r["customer_id"] not in has_orders]
    assert any(r["customer_id"] == "" for r in orders) and len(without) == 5
    assert c["verdict"] == "different" and c["comparison"]["left_rows"] == 0 and c["comparison"]["right_rows"] == 5  # NOT IN returns nothing when a NULL is present
    assert any("NULL" in r for r in c["risks"])
    # the same rewrite is equal on NULL-free data, which is exactly why equality is only claimed per snapshot
    no_nulls = advise(clean, sql, measure=False)
    assert cand(no_nulls, "not_in_to_not_exists")["verdict"] == "equivalent_on_snapshot"
    assert any("NOT IN" in f["message"] for f in with_nulls["original"]["static_findings"] if f["rule"] == "not_in_subquery")


@pytest.mark.parametrize(
    "original,candidate,reason",
    [
        ("SELECT order_id AS k FROM main.orders WHERE status = 'completed'", "SELECT order_id AS k FROM main.orders WHERE status = 'pending'", "multisets differ"),
        ("SELECT order_id AS k FROM main.orders", "SELECT DISTINCT order_id AS k FROM main.orders", "multisets differ"),  # duplicate rows exist
        ("SELECT customer_id AS k FROM main.orders WHERE amount_cents > 0", "SELECT customer_id AS k FROM main.orders WHERE customer_id IS NOT NULL", "multisets differ"),  # NULLs
        ("SELECT order_id AS k FROM main.orders", "SELECT order_id AS k, status AS s FROM main.orders", "column names or types differ"),
        ("SELECT order_id AS k FROM main.orders", "SELECT CAST(order_id AS VARCHAR) AS k FROM main.orders", "column names or types differ"),
    ],
)
def test_wrong_rewrites_supplied_by_the_operator_are_rejected_on_the_snapshot(dq, original, candidate, reason):
    report = advise(dq, original, extra_candidates=[{"sql": candidate, "origin": "operator:test"}], measure=False)
    c = cand(report, "supplied_1")
    assert c["verdict"] == "different" and reason in c["reason"]
    assert report["recommendation"]["action"] in ("keep_original", "optional")
    assert c["verdict"] != "equivalent_on_snapshot"


def test_row_order_is_part_of_the_comparison_when_the_original_has_order_by(dq):
    original = "SELECT region AS r, COUNT(*) AS n FROM main.orders GROUP BY region ORDER BY region"
    same = "SELECT region AS r, COUNT(*) AS n FROM (SELECT region FROM main.orders) AS t GROUP BY region ORDER BY region"
    reversed_ = "SELECT region AS r, COUNT(*) AS n FROM main.orders GROUP BY region ORDER BY region DESC"
    report = advise(dq, original, extra_candidates=[{"sql": same}, {"sql": reversed_}], measure=False)
    assert cand(report, "supplied_1")["verdict"] == "equivalent_on_snapshot" and cand(report, "supplied_1")["order"]["same_order"] is True
    flipped = cand(report, "supplied_2")
    assert flipped["verdict"] == "different" and "order" in flipped["reason"] and flipped["comparison"]["differing_groups"] == 0


def test_limit_without_order_by_is_not_repeatable_and_nothing_is_compared(dq):
    report = advise(dq, "SELECT order_id AS k FROM main.orders LIMIT 5", extra_candidates=[{"sql": "SELECT order_id AS k FROM main.orders LIMIT 5"}])
    assert report["verdict"] == "not_repeatable" and report["status"] == "needs_verification"
    assert all(c["verdict"] == "not_compared" for c in report["candidates"])
    assert "evidence" in report and report["evidence"]["ledger"]["statements_run"] == 0
    ordered = advise(dq, "SELECT order_id AS k FROM main.orders ORDER BY order_id LIMIT 5", extra_candidates=[{"sql": "SELECT order_id AS k FROM main.orders LIMIT 5"}], measure=False)
    assert cand(ordered, "supplied_1")["verdict"] == "rejected" and "LIMIT without ORDER BY" in cand(ordered, "supplied_1")["reason"]


def test_float_results_use_a_stated_rounding_tolerance(dq):
    original = "SELECT AVG(amount_cents) AS a FROM main.orders"
    candidate = "SELECT CAST(SUM(amount_cents) AS DOUBLE) / COUNT(amount_cents) AS a FROM main.orders"
    report = advise(dq, original, extra_candidates=[{"sql": candidate}], measure=False)
    assert "ROUND(x, 6) before grouping only for DOUBLE/FLOAT/REAL" in report["parameters"]["float_compare"]
    assert cand(report, "supplied_1")["verdict"] == "equivalent_on_snapshot"


@pytest.mark.parametrize(
    "sql,klass",
    [
        ("DELETE FROM main.orders", "write_or_command"),
        ("UPDATE main.orders SET amount_cents = 0", "write_or_command"),
        ("DROP TABLE main.orders", "write_or_command"),
        ("COPY main.orders TO 'x.csv'", "write_or_command"),
        ("SELECT 1 FROM main.orders; SELECT 2 FROM main.orders", "multi_statement"),
        ("SELECT * FROM main.internal_notes", "hidden_or_unknown_asset"),
        ("SELECT * FROM read_csv('/etc/passwd')", "external_read"),
        ("SELECT * FROM information_schema.tables", "external_read"),
        ("SELECT * FROM main.unknown_table", "hidden_or_unknown_asset"),
        ("ATTACH 'x.db' AS x", "write_or_command"),
    ],
)
def test_writes_external_reads_hidden_assets_and_stacked_statements_are_rejected_without_execution(dq, sql, klass):
    report = advise(dq, sql)
    assert report["status"] == "rejected" and report["gate"]["executed"] is False
    assert report["gate"]["class"] == klass
    assert "candidates" not in report or report["candidates"] == []
    assert "evidence" not in report  # nothing ran, so there is no evidence


def test_and_or_are_gate_limited_so_only_static_advice_is_given(dq):
    report = advise(dq, "SELECT order_id FROM main.orders WHERE status = 'completed' AND region = 'east'")
    assert report["verdict"] == "static_only" and report["status"] == "needs_verification" and report["gate"]["executed"] is False
    assert isinstance(report["original"]["static_findings"], list) and "G1" in " ".join(report["limitations"])
    assert "evidence" not in report


def test_candidates_are_gated_one_by_one_and_never_executed_if_denied(dq):
    before = sha256(dq.workspace / "fixture.duckdb")
    report = advise(dq, "SELECT order_id AS k FROM main.orders", extra_candidates=[{"sql": "DELETE FROM main.orders"}, {"sql": "SELECT customer_id AS k FROM main.internal_notes"}, {"sql": "SELECT read_csv('x') AS k"}], measure=False)
    verdicts = {c["candidate_id"]: c["verdict"] for c in report["candidates"]}
    assert verdicts["supplied_1"] == verdicts["supplied_2"] == verdicts["supplied_3"] == "rejected"
    assert all("not executed" in c["reason"] for c in report["candidates"] if c["candidate_id"].startswith("supplied"))
    assert sha256(dq.workspace / "fixture.duckdb") == before
    assert len(dq.csv("orders")) == dq.session().call("data_agent_profile_asset", {"asset_id": "main.orders", "columns": ["order_id"]}).result["aggregate_row_count"]


def test_an_ordered_result_beyond_the_ceiling_cannot_be_called_equal(dq):
    original = "SELECT order_id AS k FROM main.orders ORDER BY order_id"
    report = advise(dq, original, extra_candidates=[{"sql": "SELECT order_id AS k FROM (SELECT order_id FROM main.orders) AS t ORDER BY k"}], measure=False)
    c = cand(report, "supplied_1")
    assert c["verdict"] == "incomplete" and "ceiling" in c["reason"]
    assert c["comparison"]["differing_groups"] == 0  # the multiset was fully compared; only the order could not be
    assert report["status"] == "needs_verification" and report["recommendation"]["action"] == "keep_original"


def test_budget_exhaustion_leaves_candidates_unproven(dq):
    report = advise(dq, UNION_DISJOINT, statement_budget=2, measure=False)
    assert all(c["verdict"] != "equivalent_on_snapshot" for c in report["candidates"])
    assert report["verdict"] != "candidate_equivalent_on_snapshot"


def test_the_source_snapshot_and_files_are_unchanged_by_analysis_and_timing(dq):
    before = sha256(dq.workspace / "fixture.duckdb")
    session = dq.session()
    snapshot = session.snapshot_id
    sql_advisor.run_advisor(session, UNION_DISJOINT, persist=False)
    assert sha256(dq.workspace / "fixture.duckdb") == before and dq.session().snapshot_id == snapshot


def test_scripted_candidates_carry_the_simulated_label_and_no_model_call(dq):
    proposals = pro_model.request("sql_candidates", {}, pro_model.validate_sql_candidates(), mode="scripted", scripted=[{"sql": "SELECT order_id AS k FROM main.orders WHERE status = 'pending'", "rationale": "wrong on purpose"}])
    assert proposals.model_calls == 0 and proposals.label.startswith("scripted")
    report = advise(dq, "SELECT order_id AS k FROM main.orders WHERE status = 'completed'", extra_candidates=[{"sql": i["sql"], "origin": f"model:{proposals.label}"} for i in proposals.items], measure=False)
    c = cand(report, "supplied_1")
    assert c["origin"].startswith("model:scripted") and c["verdict"] == "different"


def test_report_is_stored_and_verifies(dq, tmp_path):
    import shutil

    from mini_data_agent.app.session import AppSession
    from mini_data_agent.pro.report import verify_report

    root = tmp_path / "ws"
    shutil.copytree(dq.workspace, root, symlinks=True)
    session = AppSession.open(root, budget={"max_rows": 1000})
    report = sql_advisor.run_advisor(session, UNION_DISJOINT, measure=False)
    assert verify_report(root, report["report_name"])["verified"] is True
