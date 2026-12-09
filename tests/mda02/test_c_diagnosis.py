"""MDA-02 C / V03: Data Diagnosis Agent. Planted faults, independent numbers, uncertainty, refusals."""

from __future__ import annotations

import copy
from datetime import date, timedelta

import pytest

from mini_data_agent.app.session import AppSession
from mini_data_agent.app.workspace import install_semantic
from mini_data_agent.pro import analysis_def, components, diagnosis, domains
from mini_data_agent.pro import model as pro_model
from mini_data_agent.pro.quality import load_scope
from mini_data_agent.pro.rules import RuleError
from tests.mda02.support import BUDGET, build, daily_series, requires_pro, welch_t

pytestmark = requires_pro

REF = analysis_def.parse_window("2026-03-01:2026-03-14")
TGT = analysis_def.parse_window("2026-03-15:2026-03-28")


@pytest.fixture(scope="module")
def volume(shared):
    return build(shared, "retail_sales", "volume_drop", name="r-volume")


@pytest.fixture(scope="module")
def price(shared):
    return build(shared, "retail_sales", "price_cut", name="r-price")


@pytest.fixture(scope="module")
def dupload(shared):
    return build(shared, "retail_sales", "dup_load", name="r-dup")


@pytest.fixture(scope="module")
def clean(shared):
    return build(shared, "retail_sales", "clean", name="r-clean")


def adef(built, domain="retail_sales", **override):
    document = {**domains.analysis_definition(domain), **override}
    return analysis_def.parse_analysis(document, load_scope(built.session()))


def diagnose(built, domain="retail_sales", **kw):
    return diagnosis.run_diagnosis(built.session(), adef(built, domain), kw.pop("ref", REF), kw.pop("tgt", TGT), persist=False, **kw)


def hyp(report):
    return {h["id"]: h for h in report["hypotheses"]}


def test_volume_drop_numbers_match_independent_computation(volume):
    report = diagnose(volume)
    orders = volume.csv("orders")
    where = {"status": "completed"}
    ref_total = sum(daily_series(orders, "order_date", "amount_cents", "2026-03-01", "2026-03-14", where).values())
    tgt_total = sum(daily_series(orders, "order_date", "amount_cents", "2026-03-15", "2026-03-28", where).values())
    facts = report["facts"]
    assert (facts["reference_total"], facts["target_total"], facts["change"]) == (ref_total, tgt_total, tgt_total - ref_total)
    assert facts["change_pct"] == round((tgt_total - ref_total) / ref_total * 100, 4)
    ref_rows = sum(1 for r in orders if r["status"] == "completed" and "2026-03-01" <= r["order_date"] <= "2026-03-14")
    assert facts["reference_rows"] == ref_rows
    # the daily Welch statistic equals a hand computation on the independently built daily series
    ref_daily = [float(v) for _d, v in sorted(daily_series(orders, "order_date", "amount_cents", "2026-03-01", "2026-03-14", where).items())]
    tgt_daily = [float(v) for _d, v in sorted(daily_series(orders, "order_date", "amount_cents", "2026-03-15", "2026-03-28", where).items())]
    stat = report["statistics"]["window_comparison"]
    assert stat["welch_t"]["statistic"] == pytest.approx(welch_t(ref_daily, tgt_daily), rel=1e-9)
    assert stat["n_reference"] == stat["n_target"] == 14 and stat["welch_t"]["p_value"] < 0.01 and stat["mann_whitney_u"]["p_value"] < 0.01
    ci = stat["bootstrap_ci_95_mean_difference"]
    assert ci[0] < stat["mean_difference"] < ci[1] and ci[1] < 0  # the interval excludes zero, below it
    assert report["parameters"]["bootstrap_seed"] and stat["bootstrap"]["resamples"] == 2000


def test_volume_drop_is_attributed_to_the_planted_segment_with_exact_decomposition(volume):
    report = diagnose(volume)
    h = hyp(report)
    assert report["status"] == "completed" and report["certified"] is False
    assert report["verdict"] == "significant_change"
    assert h["volume_change"]["support"] == "supported" and h["price_change"]["support"] != "supported"
    seg = h["segment_concentration:region=east"]
    assert seg["support"] == "supported" and abs(seg["share_of_change"]) >= 0.5
    orders = volume.csv("orders")
    east_change = sum(daily_series(orders, "order_date", "amount_cents", "2026-03-15", "2026-03-28", {"status": "completed", "region": "east"}).values()) - sum(daily_series(orders, "order_date", "amount_cents", "2026-03-01", "2026-03-14", {"status": "completed", "region": "east"}).values())
    assert seg["explained_change"] == east_change
    # exact arithmetic: volume + price effects add up to the change, residual is exactly zero
    d = report["decomposition"]
    assert d["identity_residual"] == 0 and round(d["volume_effect"] + d["price_effect"]) == d["delta"] == report["facts"]["change"]
    stable = report["statistics"]["change_points"]["stable"]
    planted = volume.truth["planted_change"]["window"][0]
    assert any(abs((date.fromisoformat(p["day"]) - date.fromisoformat(planted)).days) <= 1 for p in stable)
    assert report["residual"]["top_segment"] == {"dimension": "region", "member": "east"}
    assert "not proof of cause" in report["limitations"][0]


def test_price_cut_is_found_as_a_price_effect_not_a_volume_effect(price):
    report = diagnose(price)
    h = hyp(report)
    # the price effect dominates the exact decomposition; its daily test is borderline (p about 0.01), so the report must not overclaim
    assert h["price_change"]["support"] in ("supported", "inconclusive") and h["price_change"]["explained_change"] < 0 and h["price_change"]["share_of_change"] >= 0.5
    assert h["price_change"]["test"]["welch_t"]["p_value"] < 0.05
    seg = h["segment_concentration:category=software"]
    assert seg["support"] == "supported" and seg["explained_change"] < 0
    planted = price.truth["planted_change"]["segment"]
    assert planted == {"category": "software"}
    assert h["volume_change"]["support"] != "supported"
    assert h["volume_change"]["counter_evidence"], "the report must say why volume is not the explanation"
    assert report["verdict"] == "significant_change"


def test_duplicated_load_is_flagged_as_a_data_quality_problem_first(dupload):
    report = diagnose(dupload, ref=REF, tgt=TGT)
    h = hyp(report)
    assert h["dq_duplicate_rows"]["support"] == "supported" and report["verdict"] == "data_quality_suspected"
    orders = dupload.csv("orders")
    in_window = [r for r in orders if r["status"] == "completed" and "2026-03-15" <= r["order_date"] <= "2026-03-28"]
    ref_rows = [r for r in orders if r["status"] == "completed" and "2026-03-01" <= r["order_date"] <= "2026-03-14"]
    dup_t = len(in_window) - len({r["order_id"] for r in in_window})
    dup_r = len(ref_rows) - len({r["order_id"] for r in ref_rows})
    ev = h["dq_duplicate_rows"]["evidence"]
    assert (ev["duplicate_rows_target"], ev["duplicate_rows_reference"]) == (dup_t, dup_r) and dup_t > 0 and dup_r == 0
    assert h["dq_duplicate_rows"]["estimate_method"].startswith("duplicate share")
    assert "Data-quality problems" in report["headline"]
    window = [d for d in dupload.truth["faults"]["duplicated_load_days"]]
    assert window == ["2026-03-20", "2026-03-21"]
    assert report["residual"]["after_data_quality_estimates"] != report["residual"]["change"]


def test_no_planted_change_reports_no_significant_change(clean):
    report = diagnose(clean)
    assert report["status"] == "completed" and report["verdict"] == "no_significant_change"
    assert not [h for h in report["hypotheses"] if h["support"] == "supported"]
    assert "No statistically significant change" in report["headline"]


def test_not_enough_data_gives_facts_but_no_inference(shared):
    sparse = build(shared, "retail_sales", "sparse", name="r-sparse")
    report = diagnose(sparse)
    assert report["status"] == "needs_verification" and report["verdict"] == "insufficient_data"
    assert "statistics" not in report and report["hypotheses"] == []
    assert report["facts"]["reference_days_with_data"] == 0


def _csv_workspace(tmp_path, rows):
    from mini_data_agent.importer import ImportConfig, ImportLimits, SourceSpec, import_workspace
    from tests.mda01.support import write_csv

    path = write_csv(tmp_path / "events.csv", ["event_id", "day", "amount", "kind"], rows)
    cfg = ImportConfig("t", "scope-t", (SourceSpec(path=str(path), format="csv", asset="events", column_types=(("event_id", "BIGINT"), ("day", "DATE"), ("amount", "BIGINT"), ("kind", "VARCHAR"))),), ImportLimits())
    return import_workspace(cfg, tmp_path / "ws").workspace


def _doc(**override):
    document = {"schema": "mda.analysis.1", "analysis_id": "t", "scope_id": "scope-t", "status": "confirmed", "label": "amount", "asset": "main.events", "time_column": "day", "measure": {"agg": "sum", "column": "amount"}, "key_column": "event_id", "dimensions": ["kind"]}
    document.update(override)
    return document


def test_zero_reference_total_has_no_percentage_and_says_so(tmp_path):
    start = date(2026, 3, 15)
    rows = [[i, (start + timedelta(days=i % 14)).isoformat(), 100 + i, "a"] for i in range(1, 29)]
    session = AppSession.open(_csv_workspace(tmp_path, rows), budget=dict(BUDGET))
    report = diagnosis.run_diagnosis(session, analysis_def.parse_analysis(_doc(), load_scope(session)), REF, TGT, persist=False)
    assert report["status"] == "needs_verification" and report["facts"]["reference_days_with_data"] == 0
    assert report["facts"]["change_pct"] is None and "zero denominator" in report["facts"]["change_pct_note"]


def test_missing_days_are_listed_and_tested_not_filled_with_zeros(tmp_path):
    rows, n = [], 0
    for window_start, absent in ((date(2026, 3, 1), set()), (date(2026, 3, 15), {3, 4, 5})):
        for offset in range(14):
            if offset in absent:
                continue
            for _ in range(3):
                n += 1
                rows.append([n, (window_start + timedelta(days=offset)).isoformat(), 100, "a"])
    session = AppSession.open(_csv_workspace(tmp_path, rows), budget=dict(BUDGET))
    report = diagnosis.run_diagnosis(session, analysis_def.parse_analysis(_doc(), load_scope(session)), REF, TGT, persist=False)
    assert report["facts"]["missing_days_target"] == ["2026-03-18", "2026-03-19", "2026-03-20"] and report["facts"]["target_days_with_data"] == 11
    assert hyp(report)["dq_missing_days"]["support"] == "supported" and hyp(report)["dq_missing_days"]["explained_change_estimate"] == -900
    assert report["facts"]["change"] == 33 * 100 - 42 * 100


def test_second_domain_logistics_finds_its_own_planted_segment(shared):
    built = build(shared, "logistics", "volume_drop", name="l-volume")
    report = diagnose(built, "logistics")
    h = hyp(report)
    assert report["verdict"] == "significant_change" and h["volume_change"]["support"] == "supported"
    seg = [v for k, v in h.items() if k.startswith("segment_concentration")][0]
    assert "depot_tier = spoke" in seg["statement"] and seg["support"] == "supported"
    shipments = built.csv("shipments")
    ref = sum(daily_series(shipments, "shipped_on", "fee_cents", "2026-03-01", "2026-03-14", {"status": "delivered"}).values())
    tgt = sum(daily_series(shipments, "shipped_on", "fee_cents", "2026-03-15", "2026-03-28", {"status": "delivered"}).values())
    assert report["facts"]["change"] == tgt - ref


def test_unusable_requests_are_rejected_before_any_statement(volume):
    session = volume.session()
    base = adef(volume)
    for ref, tgt, code in (
        ("2026-03-01:2026-03-10", "2026-03-15:2026-03-28", "window_length_mismatch"),
        ("2026-03-01:2026-03-14", "2026-03-10:2026-03-23", "window_overlap"),
        ("2025-06-01:2025-08-31", "2026-03-01:2026-05-31", "window_too_long"),
        ("2025-08-01:2025-08-30", "2026-03-01:2026-03-30", "window_span_too_long"),
    ):
        report = diagnosis.run_diagnosis(session, base, analysis_def.parse_window(ref), analysis_def.parse_window(tgt), persist=False)
        assert report["status"] == "rejected" and code in report["reason"] and "evidence" not in report
    with pytest.raises(RuleError):
        analysis_def.parse_window("2026-03-15:2026-03-01")
    scope = load_scope(session)
    document = domains.analysis_definition("retail_sales")
    for mutate, code in (
        (lambda d: d.update(asset="main.internal_notes"), "unauthorized_asset"),
        (lambda d: d.update(time_column="amount_cents"), "incompatible_type"),
        (lambda d: d["filter"].update(value="x' OR '1'='1"), "invalid_literal"),
        (lambda d: d.update(dimensions=["region", "category", "status", "region", "x"]), "analysis_dimensions"),
        (lambda d: d.update(status="draft"), "analysis_not_confirmed"),
        (lambda d: d.update(sql="select 1"), "analysis_unknown_field"),
        (lambda d: d["measure"].update(column="nope"), "unknown_column"),
    ):
        broken = copy.deepcopy(document)
        mutate(broken)
        with pytest.raises(RuleError) as err:
            analysis_def.parse_analysis(broken, scope)
        assert err.value.code == code


def test_a_result_cut_by_the_gateway_ceiling_is_never_analyzed(volume):
    session = AppSession.open(volume.workspace, budget={"max_rows": 1000, "max_output_bytes": 900})
    report = diagnosis.run_diagnosis(session, adef(volume), REF, TGT, persist=False)
    assert report["status"] in ("needs_verification", "run_error") and report["verdict"] == "not_completed"
    assert "ceiling" in report["reason"] and "hypotheses" in report and report["hypotheses"] == []


def test_missing_statistics_library_is_blocked_not_replaced(volume, monkeypatch):
    real = components.require

    def require(key):
        if key == "ruptures":
            raise components.ComponentMissing("ruptures", 'pip install "mini-data-agent[professional]"')
        return real(key)

    monkeypatch.setattr(components, "require", require)
    report = diagnose(volume)
    assert report["status"] == "BLOCKED" and "ruptures" in report["reason"] and "facts" not in report


def test_metric_reconciliation_against_the_certified_value(shared):
    from mini_data_agent.app import bi
    from mini_data_agent.pro.cli import read_json_file
    from mini_data_agent.semantic_model import load_confirmed_file

    good = build(shared, "retail_sales", "journey_fixed", name="r-fixed-bi", per_day=40)
    install_semantic(good.workspace, read_json_file(str(good.files / "semantic.json")))
    session = good.session()
    scope = load_scope(session)
    model = load_confirmed_file(good.workspace / "semantic.json", scope)
    definition = analysis_def.from_metric(scope, model, "completed_revenue", "1", time_column="order_date", dimensions=["region"])
    certified = bi.compute_metric(session, "completed_revenue", "1")
    assert certified.certified
    report = diagnosis.run_diagnosis(session, definition, REF, TGT, metric_value={"status": certified.status, "certified": certified.certified, "value": certified.value}, persist=False)
    recon = report["metric_reconciliation"]
    orders = good.csv("orders")
    assert recon["reconciled"] is True and str(recon["certified_value"]) == str(sum(int(r["amount_cents"]) for r in orders if r["status"] == "completed"))
    assert report["certified"] is False  # a diagnosis is never a certified result, even when its total reconciles


def test_scripted_proposals_only_add_a_labelled_focus_and_no_model_call(volume):
    proposals = pro_model.request("diagnosis_focus", {}, pro_model.validate_focus({"segment_concentration"}, {"region", "category"}), mode="scripted", scripted=[{"kind": "segment_concentration", "dimension": "category", "rationale": "x"}, {"kind": "drop table", "dimension": "region"}])
    assert proposals.model_calls == 0 and len(proposals.items) == 1 and proposals.dropped == 1 and proposals.label.startswith("scripted")
    report = diagnose(volume, proposals=proposals.items, proposal_label=proposals.label)
    assert report["model_proposals"]["label"].startswith("scripted") and report["model"]["calls"] == 0
    assert any(h["id"].startswith("segment_concentration:category") for h in report["hypotheses"])


def test_count_measure_and_timestamp_time_column(tmp_path):
    """A row-count measure over a TIMESTAMP column: the time column is cast to a calendar day (grain made explicit)."""

    from mini_data_agent.importer import ImportConfig, ImportLimits, SourceSpec, import_workspace
    from tests.mda01.support import write_csv

    rows, n = [], 0
    for window_start, per_day in ((date(2026, 3, 1), 4), (date(2026, 3, 15), 7)):
        for offset in range(14):
            for k in range(per_day):
                n += 1
                rows.append([n, f"{(window_start + timedelta(days=offset)).isoformat()} {8 + k:02d}:30:00", "x"])
    path = write_csv(tmp_path / "ev.csv", ["event_id", "at", "kind"], rows)
    cfg = ImportConfig("t", "scope-t", (SourceSpec(path=str(path), format="csv", asset="ev", column_types=(("event_id", "BIGINT"), ("at", "TIMESTAMP"), ("kind", "VARCHAR"))),), ImportLimits())
    ws = import_workspace(cfg, tmp_path / "ws").workspace
    session = AppSession.open(ws, budget=dict(BUDGET))
    document = {"schema": "mda.analysis.1", "analysis_id": "c", "scope_id": "scope-t", "status": "confirmed", "label": "events", "asset": "main.ev", "time_column": "at", "measure": {"agg": "count"}, "key_column": "event_id", "dimensions": ["kind"]}
    report = diagnosis.run_diagnosis(session, analysis_def.parse_analysis(document, load_scope(session)), REF, TGT, persist=False)
    assert report["status"] == "completed" and report["facts"]["reference_total"] == 56 and report["facts"]["target_total"] == 98 and report["facts"]["change"] == 42
    assert report["verdict"] == "significant_change"  # every target day has 7 events, every reference day 4
    assert hyp(report)["volume_change"]["support"] == "supported" and hyp(report)["dq_duplicate_rows"]["support"] == "not_supported"


def test_zero_variance_windows_do_not_break_the_text_or_the_verdict(tmp_path):
    """Every day identical inside each window: Welch's t is undefined; the rank test decides and the text view still renders."""

    from mini_data_agent.pro.cli import diagnosis_text

    rows, n = [], 0
    for window_start, per_day in ((date(2026, 3, 1), 4), (date(2026, 3, 15), 7)):
        for offset in range(14):
            for _ in range(per_day):
                n += 1
                rows.append([n, (window_start + timedelta(days=offset)).isoformat(), 10, "a"])
    session = AppSession.open(_csv_workspace(tmp_path, rows), budget=dict(BUDGET))
    report = diagnosis.run_diagnosis(session, analysis_def.parse_analysis(_doc(), load_scope(session)), REF, TGT, persist=False)
    stat = report["statistics"]["window_comparison"]
    assert stat["welch_t"]["p_value"] in (None, 0.0) and stat["mann_whitney_u"]["p_value"] < 0.01  # SciPy returns inf/0 or NaN for zero variance
    assert ("welch_note" in stat) == (stat["welch_t"]["p_value"] is None)
    assert report["verdict"] == "significant_change" and "Window test" in diagnosis_text(report)
