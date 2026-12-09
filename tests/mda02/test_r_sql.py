"""MDA-02-R R01, R02, R06: SQL equivalence, unstable SQL, tie wording.

The reviewer's counterexamples run against a synthetic workspace built here (``variant.py``). Expected values come from
the generated rows, not from the advisor. Every counterexample has a normal control that must keep working.
"""

from __future__ import annotations

import pytest
import sqlglot

from mini_data_agent.app.deadline import Deadline
from mini_data_agent.pro import sql_advisor
from mini_data_agent.pro.query import GovernedQuery, Statement
from tests.mda02.support import requires_pro
from tests.mda02.variant import build_variant

pytestmark = requires_pro


@pytest.fixture(scope="module")
def v(shared):
    return build_variant(shared / "variant-sql")


def run(v, left, right, *, budget=None, measure=False, deadline=None):
    report = sql_advisor.run_advisor(v.session(**(budget or {})), left, extra_candidates=[{"sql": right, "origin": "reviewer"}], measure=measure, persist=False, deadline=deadline)
    supplied = next((c for c in report.get("candidates", []) if c["candidate_id"] == "supplied_1"), None)
    return report, supplied


def never_recommends_supplied(report):
    assert (report.get("recommendation") or {}).get("candidate_id") != "supplied_1"


ONE = "FROM main.orders WHERE order_id = 1"


# ------------------------------------------------------------------ R01


@pytest.mark.parametrize(
    "left,right,budget,fragment",
    [
        (f"SELECT 1 AS a, 2 AS A {ONE}", f"SELECT 1 AS a, 999 AS A {ONE}", None, "differ only by letter case"),
        (f"SELECT 1 AS a, 2 AS a {ONE}", f"SELECT 1 AS a, 999 AS a {ONE}", None, "repeat"),
        (f"SELECT 1 AS a, 2 AS b {ONE}", f"SELECT 1 AS a, 999 AS b {ONE}", {"max_rows": 1}, "truncated"),
    ],
)
def test_r01_ambiguous_or_truncated_schema_is_never_compared(v, left, right, budget, fragment):
    report, supplied = run(v, left, right, budget=budget)
    assert report["verdict"] == "cannot_compare" and report["status"] == "needs_verification"
    assert fragment in report["reason"]
    assert supplied["verdict"] == "not_compared"
    assert all(c["verdict"] == "not_compared" for c in report["candidates"])
    never_recommends_supplied(report)


def wide(last: int, n: int) -> str:
    cols = ",".join(f"1 c{i}" for i in range(n - 1))
    return f"SELECT {cols},{last} c{n - 1} FROM main.orders WHERE order_id=1"


def test_r01_480_column_describe_at_the_default_budget_is_refused_not_compared(v):
    left, right = wide(1, 480), wide(999, 480)
    assert len(right) < sql_advisor.MAX_SQL_CHARS
    session = v.session()
    assert session.config.budget.max_output_bytes == 16 * 1024  # the default byte ceiling the reviewer used
    report, supplied = run(v, left, right)
    assert report["verdict"] == "cannot_compare" and "truncated" in report["reason"] and "columns shown" in report["reason"]
    assert supplied["verdict"] == "not_compared"
    never_recommends_supplied(report)


def test_r01_control_a_moderate_width_difference_in_the_last_column_is_found(v):
    left, right = wide(1, 40), wide(999, 40)
    report, supplied = run(v, left, right)
    assert supplied["verdict"] == "different" and supplied["comparison"]["differing_groups"] == 2
    same, supplied_same = run(v, left, left.replace("c0,", "c0 ,"))  # only the spelling differs: equal, exactly
    assert supplied_same["verdict"] == "equivalent_on_snapshot" and supplied_same["comparison"]["agreement"] == "exact"


@pytest.mark.parametrize(
    "left,right",
    [
        (f"SELECT 1.0000001 AS d {ONE}", f"SELECT 1.0000002 AS d {ONE}"),  # DECIMAL: exact
        (f"SELECT CAST(9007199254740992 AS BIGINT) AS d {ONE}", f"SELECT CAST(9007199254740993 AS BIGINT) AS d {ONE}"),  # 2**53 and 2**53 + 1
        ("SELECT 0 AS _mda_l, 0 AS _mda_r, order_id AS k FROM main.orders", "SELECT 0 AS _mda_l, 0 AS _mda_r, order_id + 1 AS k FROM main.orders"),  # internal marker names as columns
    ],
)
def test_r01_different_results_are_never_equal(v, left, right):
    report, supplied = run(v, left, right)
    assert supplied["verdict"] == "different"
    assert supplied["comparison"]["mode"] == "exact" and supplied["comparison"]["differing_groups"] > 0
    never_recommends_supplied(report)
    # independent truth: the two statements really return different rows
    direct = GovernedQuery(v.session())
    a, b = direct.run([Statement(left), Statement(right)])
    assert a.complete and b.complete and sorted(map(str, a.rows)) != sorted(map(str, b.rows))


def test_r01_marker_names_are_chosen_so_that_they_cannot_collide(v):
    columns = [{"name": "_mda_l", "type": "INTEGER"}, {"name": "_MDA_R", "type": "INTEGER"}, {"name": "left_count", "type": "INTEGER"}]
    text = sql_advisor.comparison_sql("SELECT 1", "SELECT 2", columns, differing_limit=3)
    assert '"_mda_l1"' in text and '"_mda_r1"' in text and '"left_count1"' in text and '"right_count"' in text
    names = {c["name"].lower() for c in columns}
    assert not names & {m.lower() for m in sql_advisor._markers(columns).values()}


def test_r01_float_tolerance_only_for_declared_approximate_types_and_it_is_reported(v):
    base = f"SELECT CAST(0.1 AS DOUBLE) AS d {ONE}"
    report, near = run(v, base, f"SELECT CAST(0.1000000001 AS DOUBLE) AS d {ONE}")
    assert near["verdict"] == "equivalent_on_snapshot"
    assert near["comparison"]["mode"] == "tolerance" and near["comparison"]["approximate_columns"] == ["d"] and near["comparison"]["agreement"] == "tolerance"
    assert "only within ROUND(x, 6)" in near["reason"]
    report, exact = run(v, base, "SELECT CAST(0.1 AS DOUBLE) AS d FROM main.orders WHERE order_id = 1 ORDER BY d")
    assert exact["verdict"] == "equivalent_on_snapshot" and exact["comparison"]["agreement"] == "exact" and exact["comparison"]["mode"] == "tolerance"
    report, far = run(v, base, f"SELECT CAST(0.2 AS DOUBLE) AS d {ONE}")
    assert far["verdict"] == "different"
    report, int_pair = run(v, f"SELECT 1 AS d {ONE}", f"SELECT 2 AS d {ONE}")
    assert int_pair["verdict"] == "different" and int_pair["comparison"]["mode"] == "exact" and int_pair["comparison"]["approximate_columns"] == []


def test_r01_independent_row_counts_agree_with_the_data_and_with_the_multiset_comparison(v):
    left = "SELECT order_id AS k FROM main.orders WHERE region = 'north' UNION SELECT order_id AS k FROM main.orders WHERE region = 'south'"
    right = left.replace("UNION", "UNION ALL")
    report, supplied = run(v, left, right, measure=True)
    assert len(v.orders) == 56 and report["original"]["row_count"]["value"] == 56
    chosen = next(c for c in report["candidates"] if c["candidate_id"] == "union_to_union_all")
    assert chosen["verdict"] == "equivalent_on_snapshot"
    comparison = chosen["comparison"]
    assert comparison["independent_row_counts"]["original"] == comparison["independent_row_counts"]["candidate"] == 56
    assert comparison["left_rows"] == comparison["right_rows"] == 56 and comparison["agreement"] == "exact"
    assert chosen["timing_ms"]["runs"] and len(chosen["timing_ms"]["runs"]) == 3 and chosen["plan"]["explain"]  # plans and timings stay


def test_r01_a_comparison_that_disagrees_with_the_independent_count_is_not_trusted(v, monkeypatch):
    real = sql_advisor.count_sql
    monkeypatch.setattr(sql_advisor, "count_sql", lambda text: f"SELECT COUNT(*) + 1 AS n FROM ({text}) AS t" if "UNION ALL" in text else real(text))
    left = "SELECT order_id AS k FROM main.orders WHERE region = 'north' UNION SELECT order_id AS k FROM main.orders WHERE region = 'south'"
    report, _ = run(v, left, left.replace("UNION", "UNION ALL"))
    chosen = next(c for c in report["candidates"] if c["candidate_id"] == "union_to_union_all")
    assert chosen["verdict"] == "run_error" and "not trusted" in chosen["reason"]
    assert (report.get("recommendation") or {}).get("candidate_id") != "union_to_union_all"


def test_r01_null_multiset_and_duplicates_are_compared_by_content_and_by_count(v):
    report, supplied = run(v, "SELECT flag AS k FROM main.checks", "SELECT DISTINCT flag AS k FROM main.checks")
    distinct_values = {row[2] for row in v.checks}
    assert supplied["verdict"] == "different"
    assert supplied["comparison"]["independent_row_counts"] == {"original": len(v.checks), "candidate": len(distinct_values), "candidate_evidence_id": supplied["comparison"]["independent_row_counts"]["candidate_evidence_id"]}
    assert supplied["comparison"]["left_rows"] == 1257 and supplied["comparison"]["right_rows"] == 2


# ------------------------------------------------------------------ R02 and R06


@pytest.mark.parametrize(
    "left,right",
    [
        ("SELECT order_id AS k FROM (SELECT order_id FROM main.orders LIMIT 1) AS x", "SELECT order_id AS k FROM main.orders WHERE order_id = 1"),
        ("SELECT order_id AS k FROM (SELECT order_id FROM main.orders OFFSET 1) AS x", "SELECT order_id AS k FROM main.orders WHERE order_id > 1"),
        ("WITH c AS (SELECT order_id FROM main.orders LIMIT 3) SELECT order_id AS k FROM c", "SELECT order_id AS k FROM main.orders WHERE order_id <= 3"),
        ("SELECT order_id AS k FROM (SELECT order_id FROM main.orders ORDER BY status LIMIT 1) AS x", "SELECT order_id AS k FROM main.orders WHERE order_id = 1"),  # ORDER BY does not order every row
        ("(SELECT order_id AS k FROM main.orders LIMIT 2) UNION ALL SELECT order_id AS k FROM main.orders WHERE order_id = 40", "SELECT order_id AS k FROM main.orders WHERE order_id IN (SELECT 1 UNION ALL SELECT 2 UNION ALL SELECT 40)"),
    ],
)
def test_r02_unstable_selection_in_any_layer_of_the_original_is_not_compared_or_recommended(v, left, right):
    report, supplied = run(v, left, right)
    assert report["verdict"] == "not_repeatable" and report["status"] == "needs_verification"
    assert report["original"]["determinism"]["repeatable"] is False and report["original"]["determinism"]["reasons"]
    assert all(c["verdict"] == "not_compared" for c in report["candidates"])
    assert report["recommendation"]["action"] == "keep_original" and "candidate_id" not in report["recommendation"]
    assert report["evidence"]["ledger"]["statements_run"] == 0  # nothing was executed to produce a false equal


def test_r02_a_candidate_with_an_unstable_layer_is_rejected_even_when_the_original_is_fine(v):
    original = "SELECT order_id AS k FROM main.orders WHERE order_id <= 3"
    report, supplied = run(v, original, "SELECT order_id AS k FROM (SELECT order_id FROM main.orders LIMIT 3) AS x")
    assert supplied["verdict"] == "rejected" and "not repeatable" in supplied["reason"]
    never_recommends_supplied(report)


def test_r02_control_a_nested_limit_over_a_total_order_is_deterministic_and_compares(v):
    left = "SELECT order_id AS k FROM (SELECT order_id FROM main.orders ORDER BY order_id LIMIT 5) AS x"
    right = "SELECT order_id AS k FROM main.orders WHERE order_id <= 5"
    report, supplied = run(v, left, right)
    assert report["original"]["determinism"]["repeatable"] is True
    assert supplied["verdict"] == "equivalent_on_snapshot" and supplied["comparison"]["left_rows"] == 5


def test_r02_control_an_aggregate_with_limit_one_is_deterministic():
    tree = sqlglot.parse_one("SELECT COUNT(*) AS n FROM main.orders LIMIT 1", read="duckdb")
    assert sql_advisor.determinism(tree)["repeatable"] is True


@pytest.mark.parametrize(
    "text,code",
    [
        ("SELECT RANDOM() AS k FROM main.orders", "nondeterministic_expression"),
        ("SELECT now() AS k FROM main.orders", "nondeterministic_expression"),
        ("SELECT current_date AS k FROM main.orders", "nondeterministic_expression"),
        ("SELECT uuid() AS k FROM main.orders", "nondeterministic_expression"),
        ("SELECT order_id AS k FROM main.orders USING SAMPLE 10 PERCENT", "nondeterministic_expression"),
        ("SELECT row_number() OVER () AS k FROM main.orders", "nondeterministic_expression"),
        ("SELECT string_agg(status, ',') AS k FROM main.orders", "nondeterministic_expression"),
        ("SELECT order_id AS k FROM main.orders FETCH FIRST 3 ROWS ONLY", "limit_without_order_by"),
        ("SELECT order_id AS k FROM main.orders UNION SELECT 2 LIMIT 3", "limit_without_order_by"),
    ],
)
def test_r02_every_nondeterministic_form_is_flagged(text, code):
    det = sql_advisor.determinism(sqlglot.parse_one(text, read="duckdb"))
    assert det["repeatable"] is False and code in {r["code"] for r in det["reasons"]}


def test_r02_random_through_the_advisor_is_refused_by_the_gate_and_gets_static_findings_only(v):
    report, supplied = run(v, "SELECT RANDOM() AS k FROM main.orders", "SELECT 1 AS k FROM main.orders")
    assert report["verdict"] == "static_only" and report["candidates"] == []
    assert report["original"]["determinism"]["repeatable"] is False
    assert any(f["rule"] == "nondeterministic_expression" for f in report["original"]["static_findings"])


TIED = "SELECT order_id AS k FROM main.orders ORDER BY status LIMIT 1"
TIED_CANDIDATE = "SELECT order_id AS k FROM main.orders WHERE order_id = 1 ORDER BY status LIMIT 1"


def test_rf1_a_top_level_tied_cut_is_not_compared_certified_or_recommended(v):
    """MDA-02-RF1: ORDER BY status LIMIT 1 over tied rows. Every status is 'completed', so which row is cut is undefined."""

    report, supplied = run(v, TIED, TIED_CANDIDATE)
    det = report["original"]["determinism"]
    assert det["repeatable"] is False and [r["code"] for r in det["reasons"]] == ["unprovable_selection_order"]
    assert report["verdict"] == "not_repeatable" and report["status"] == "needs_verification"
    assert report["candidate_verdicts"] == {"sqlglot_optimizer": "not_compared", "supplied_1": "not_compared"}
    assert report["recommendation"]["action"] == "keep_original" and "candidate_id" not in report["recommendation"]
    assert report["evidence"]["ledger"]["statements_run"] == 0
    # R06 wording stays: the risk text says the cut can differ between executions on this same snapshot
    risk = " ".join(supplied["risks"])
    assert "even on this same snapshot" in risk and "other data" not in risk
    # independent truth: two admissible tied selections differ on this very snapshot
    direct = GovernedQuery(v.session())
    first, second = direct.run([Statement(TIED), Statement("SELECT order_id AS k FROM (SELECT order_id, status FROM main.orders ORDER BY order_id DESC) AS t ORDER BY status LIMIT 1")])
    assert first.complete and second.complete and first.rows != second.rows


@pytest.mark.parametrize(
    "left,right",
    [
        ("SELECT order_id AS k FROM main.orders ORDER BY status OFFSET 1", "SELECT order_id AS k FROM main.orders WHERE order_id > 1 ORDER BY status"),
        ("SELECT order_id AS k FROM main.orders ORDER BY status LIMIT 1 OFFSET 1", "SELECT order_id AS k FROM main.orders WHERE order_id = 2"),
        ("SELECT order_id AS k, status AS s FROM main.orders ORDER BY s LIMIT 3", "SELECT order_id AS k, status AS s FROM main.orders WHERE order_id <= 3"),  # ordered by one of two columns
    ],
)
def test_rf1_every_not_provably_total_top_level_cut_is_refused(v, left, right):
    report, supplied = run(v, left, right)
    assert report["verdict"] == "not_repeatable" and supplied["verdict"] == "not_compared"
    assert report["recommendation"]["action"] == "keep_original"
    assert report["evidence"]["ledger"]["statements_run"] == 0


def test_rf1_a_candidate_that_alone_has_a_tied_cut_is_rejected_and_never_recommended(v):
    report, supplied = run(v, "SELECT order_id AS k FROM main.orders WHERE order_id = 1", TIED)
    assert supplied["verdict"] == "rejected" and "not repeatable" in supplied["reason"] and "even on this same snapshot" in supplied["reason"]
    never_recommends_supplied(report)


@pytest.mark.parametrize(
    "left,right",
    [
        ("SELECT order_id AS k FROM main.orders ORDER BY order_id LIMIT 1", "SELECT order_id AS k FROM main.orders WHERE order_id = 1 ORDER BY order_id"),
        ("SELECT order_id AS k, status AS s FROM main.orders ORDER BY k, s LIMIT 3", "SELECT order_id AS k, status AS s FROM main.orders WHERE order_id <= 3 ORDER BY k, s"),
        ("SELECT order_id AS k FROM main.orders ORDER BY 1 LIMIT 2 OFFSET 1", "SELECT order_id AS k FROM main.orders WHERE order_id IN (SELECT 2 UNION ALL SELECT 3) ORDER BY 1"),
        ("SELECT COUNT(*) AS n FROM main.orders LIMIT 1", "SELECT COUNT(order_id) AS n FROM main.orders"),
    ],
)
def test_rf1_controls_total_order_single_row_aggregate_and_ordinary_rewrites_still_compare(v, left, right):
    report, supplied = run(v, left, right)
    assert report["original"]["determinism"]["repeatable"] is True
    assert supplied["verdict"] == "equivalent_on_snapshot" and report["status"] == "completed"


def test_r06_a_different_row_order_among_tied_rows_is_not_called_different(v):
    original = "SELECT order_id AS k, status AS s FROM main.orders ORDER BY s"  # every status is 'completed': the order is undefined
    report, supplied = run(v, original, "SELECT order_id AS k, status AS s FROM main.orders ORDER BY s, k DESC")
    assert supplied["verdict"] in ("incomplete", "equivalent_on_snapshot")
    assert supplied["verdict"] != "different"
    if supplied["verdict"] == "incomplete":
        assert "not defined" in supplied["reason"] and supplied["order"]["ties_possible"] is True
        never_recommends_supplied(report)


def test_r06_control_a_total_order_that_differs_is_different(v):
    report, supplied = run(v, "SELECT order_id AS k FROM main.orders ORDER BY k", "SELECT order_id AS k FROM main.orders ORDER BY k DESC")
    assert report["original"]["determinism"]["order_ties_possible"] is False
    assert supplied["verdict"] == "different" and "different order" in supplied["reason"]


# ------------------------------------------------------------------ R05 (advisor)


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_r05_advisor_stops_starting_work_after_the_shared_deadline_and_never_claims_a_result(v, monkeypatch):
    clock = FakeClock()
    deadline = Deadline(12.0, clock=clock)
    real = GovernedQuery._run_batch
    batches = []

    def slow(self, statements):
        out = real(self, statements)
        batches.append(len(statements))
        if len(batches) == 3:  # the third batch (candidate 1 describe) "takes" 11 s of the 12 s operation
            clock.now += 11.0
        return out

    monkeypatch.setattr(GovernedQuery, "_run_batch", slow)
    left = "SELECT order_id AS k FROM main.orders WHERE region = 'north' UNION SELECT order_id AS k FROM main.orders WHERE region = 'south'"
    report = sql_advisor.run_advisor(v.session(), left, measure=True, persist=False, deadline=deadline)
    assert report["status"] == "budget_exhausted" and report["verdict"] == "partial_deadline"
    assert report["recommendation"]["action"] == "keep_original"
    assert report["deadline"]["expired"] is True and report["deadline"]["expired_at"]
    assert not [c for c in report["candidates"] if c["verdict"] == "equivalent_on_snapshot"]
    assert len(batches) == 3  # nothing started after the deadline
    # normal control: the same run without the stall completes and finds the rewrite
    monkeypatch.undo()
    ok = sql_advisor.run_advisor(v.session(), left, measure=False, persist=False)
    assert ok["status"] == "completed" and ok["verdict"] == "candidate_equivalent_on_snapshot" and ok["deadline"]["expired"] is False


def test_the_report_names_the_verdict_of_every_candidate_next_to_the_overall_verdict(v):
    report, supplied = run(v, "SELECT 1.0000001 AS d FROM main.orders WHERE order_id = 1", "SELECT 1.0000002 AS d FROM main.orders WHERE order_id = 1")
    assert report["verdict"] == "candidate_equivalent_on_snapshot"  # the optimizer's own normalization of the original is equal
    assert report["candidate_verdicts"]["supplied_1"] == "different" and report["candidate_verdicts"]["sqlglot_optimizer"] == "equivalent_on_snapshot"
