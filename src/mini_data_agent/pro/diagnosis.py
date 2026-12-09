"""Data Diagnosis Agent (MDA-02 C).

Question answered: why did this measure move between a reference window and a target
window? Everything numeric comes from governed aggregates (daily series, per-dimension
window totals, data-quality probes). The statistics are SciPy and ruptures calls on those
small series. Hypotheses come from a fixed catalog, each with a deterministic test:

* data quality: duplicated rows, missing values, missing days, negative values;
* business change: volume, price (value per volume unit), mix, concentration in one segment.

A model may only propose which catalog entries and segments to look at; it never changes
a number or a verdict. The report separates facts, statistical associations, hypotheses
with supporting and counter evidence, and the part of the change that stays unexplained.
An association in observational data is never presented as proven cause.
"""

from __future__ import annotations

from datetime import date, timedelta
from fractions import Fraction
from typing import Any

from mini_data_agent.app.deadline import Deadline, DeadlineExpired
from mini_data_agent.app.isolated import IsolatedError, IsolatedWorker
from mini_data_agent.app.session import AppSession
from mini_data_agent.pro import (
    STATUS_BUDGET,
    STATUS_COMPLETED,
    STATUS_NEEDS_VERIFICATION,
    STATUS_REJECTED,
    STATUS_RUN_ERROR,
    components,
    diag_stats,
)
from mini_data_agent.pro.analysis_def import AnalysisDef, Window, check_windows
from mini_data_agent.pro.query import GovernedQuery, Outcome, Statement
from mini_data_agent.pro.report import adapter_versions, attach_query_trail, finalize, new_report, new_run_id
from mini_data_agent.pro.rules import RuleError, literal, q, table

MAX_MEMBERS = 40
SEGMENT_MEMBERS = 8
CONTEXT_DAYS = 14
SUPPORT_SHARE = 0.5

CAUSAL_NOTE = (
    "Statistical association in observed data only. A supported hypothesis means the data is consistent with it "
    "and the stated test rejects 'no change'; it is not proof of cause. Confounding, selection effects and "
    "reporting changes are not excluded."
)


def _date_expr(column: str) -> str:
    return f"CAST({q(column)} AS DATE)"


def _lit_date(day: date) -> str:
    return f"CAST('{day.isoformat()}' AS DATE)"


def _between(column: str, start: date, end: date) -> str:
    return f"{_date_expr(column)} BETWEEN {_lit_date(start)} AND {_lit_date(end)}"


def _source(adef: AnalysisDef) -> str:
    base = table(adef.asset)
    if adef.filter_column:
        kind = adef.kind_of(adef.filter_column)
        return f"(SELECT * FROM {base} WHERE {q(adef.filter_column)} = {literal(adef.filter_value, kind)}) AS f"
    return base


def _windowed(adef: AnalysisDef, low: date, high: date) -> str:
    return f"(SELECT * FROM {_source(adef)} WHERE {_between(adef.time_column, low, high)}) AS w"


def _measure_expr(adef: AnalysisDef) -> str:
    return f"SUM({q(adef.measure_column)})" if adef.measure_agg == "sum" else "COUNT(*)"


def _volume_expr(adef: AnalysisDef) -> str:
    return f"SUM({q(adef.volume_column)})" if adef.volume_column else "COUNT(*)"


def _case_sum(adef: AnalysisDef, window: Window, expr: str) -> str:
    return f"SUM(CASE WHEN {_between(adef.time_column, window.start, window.end)} THEN {expr} ELSE 0 END)"


def build_statements(adef: AnalysisDef, ref: Window, tgt: Window, low: date, high: date) -> dict[str, Statement]:
    tc = adef.time_column
    src = _source(adef)
    win = _windowed(adef, low, high)
    value_col = q(adef.measure_column) if adef.measure_agg == "sum" else "1"
    vol_col = q(adef.volume_column) if adef.volume_column else "1"
    out: dict[str, Statement] = {}
    out["coverage"] = Statement(
        f"SELECT COUNT(*) AS n_rows, COUNT({q(tc)}) AS n_time, MIN({_date_expr(tc)}) AS t_min, MAX({_date_expr(tc)}) AS t_max, "
        f"{_measure_expr(adef)} AS total FROM {src}",
        label="coverage",
    )
    series_cols = f"{_date_expr(tc)} AS d, {_measure_expr(adef)} AS v, COUNT(*) AS n, COUNT({value_col if adef.measure_agg == 'sum' else '*'}) AS nn"
    if adef.volume_column:
        series_cols += f", SUM({q(adef.volume_column)}) AS vol"
    out["series"] = Statement(
        f"SELECT {series_cols} FROM {win} GROUP BY {_date_expr(tc)} ORDER BY {_date_expr(tc)}", label="daily_series"
    )
    measure_case_ref = _case_sum(adef, ref, value_col)
    measure_case_tgt = _case_sum(adef, tgt, value_col)
    for dim in adef.dimensions:
        cols = [
            f"{q(dim)} AS member",
            f"{measure_case_ref} AS ref_v",
            f"{measure_case_tgt} AS tgt_v",
            f"{_case_sum(adef, ref, '1')} AS ref_n",
            f"{_case_sum(adef, tgt, '1')} AS tgt_n",
        ]
        if adef.volume_column:
            cols += [f"{_case_sum(adef, ref, vol_col)} AS ref_vol", f"{_case_sum(adef, tgt, vol_col)} AS tgt_vol"]
        out[f"dim:{dim}"] = Statement(f"SELECT {', '.join(cols)} FROM {win} GROUP BY {q(dim)} ORDER BY {q(dim)}", label=f"dimension:{dim}")
    probes = []
    for name, window in (("ref", ref), ("tgt", tgt)):
        cond = _between(tc, window.start, window.end)
        probes.append(f"SUM(CASE WHEN {cond} THEN 1 ELSE 0 END) AS {name}_rows")
        if adef.key_column:
            probes.append(f"COUNT(DISTINCT CASE WHEN {cond} THEN {q(adef.key_column)} END) AS {name}_keys")
            probes.append(f"SUM(CASE WHEN {cond} THEN CASE WHEN {q(adef.key_column)} IS NULL THEN 1 ELSE 0 END ELSE 0 END) AS {name}_null_keys")
        if adef.measure_agg == "sum":
            probes.append(f"SUM(CASE WHEN {cond} THEN CASE WHEN {q(adef.measure_column)} IS NULL THEN 1 ELSE 0 END ELSE 0 END) AS {name}_null_measure")
            probes.append(f"SUM(CASE WHEN {cond} THEN CASE WHEN {q(adef.measure_column)} < 0 THEN 1 ELSE 0 END ELSE 0 END) AS {name}_negative")
    out["probe"] = Statement(f"SELECT {', '.join(probes)} FROM {src}", label="data_quality_probe")
    return out


def segment_statement(adef: AnalysisDef, dim: str, ref: Window, tgt: Window) -> Statement:
    tc = adef.time_column
    value_col = f"{_measure_expr(adef)} AS v"
    inner = f"(SELECT * FROM {_source(adef)} WHERE {_between(tc, min(ref.start, tgt.start), max(ref.end, tgt.end))}) AS w"
    return Statement(
        f"SELECT {_date_expr(tc)} AS d, {q(dim)} AS member, {value_col}, COUNT(*) AS n FROM {inner} GROUP BY {_date_expr(tc)}, {q(dim)} ORDER BY {_date_expr(tc)}, {q(dim)}",
        label=f"segment_series:{dim}",
    )


# ----------------------------------------------------------------- arithmetic


def _frac(value: Any) -> Fraction:
    if value is None:
        return Fraction(0)
    if isinstance(value, float):
        return Fraction(value).limit_denominator(10**9)
    return Fraction(str(value)) if isinstance(value, str) else Fraction(int(value))


def _num(value: Fraction | None) -> float | int | None:
    if value is None:
        return None
    if value.denominator == 1:
        return int(value)
    return round(float(value), 4)


def pvm(rows: list[dict[str, Fraction]]) -> dict[str, Any]:
    """Price-volume decomposition by member. Exact (Fractions); the effects add up to the change."""

    r0 = sum((m["r0"] for m in rows), Fraction(0))
    r1 = sum((m["r1"] for m in rows), Fraction(0))
    v0 = sum((m["v0"] for m in rows), Fraction(0))
    v1 = sum((m["v1"] for m in rows), Fraction(0))
    members = []
    volume_total = Fraction(0)
    price_total = Fraction(0)
    new_lost_total = Fraction(0)
    for m in rows:
        entry: dict[str, Any] = {"member": m["member"]}
        if m["v0"] > 0 and m["v1"] > 0:
            p0, p1 = m["r0"] / m["v0"], m["r1"] / m["v1"]
            volume_effect = (m["v1"] - m["v0"]) * p0
            price_effect = (p1 - p0) * m["v1"]
            entry.update(kind="continuing", volume_effect=volume_effect, price_effect=price_effect, new_or_lost=Fraction(0))
        elif m["v0"] == 0 and m["v1"] > 0:
            entry.update(kind="new_in_target", volume_effect=Fraction(0), price_effect=Fraction(0), new_or_lost=m["r1"] - m["r0"])
        elif m["v1"] == 0 and m["v0"] > 0:
            entry.update(kind="absent_in_target", volume_effect=Fraction(0), price_effect=Fraction(0), new_or_lost=m["r1"] - m["r0"])
        else:
            entry.update(kind="no_volume", volume_effect=Fraction(0), price_effect=Fraction(0), new_or_lost=m["r1"] - m["r0"])
        volume_total += entry["volume_effect"]
        price_total += entry["price_effect"]
        new_lost_total += entry["new_or_lost"]
        members.append(entry)
    delta = r1 - r0
    pure_volume = None
    mix = None
    if v0 > 0:
        pure_volume = (v1 - v0) * (r0 / v0)
        mix = volume_total - pure_volume
    return {
        "delta": delta,
        "volume_effect": volume_total,
        "price_effect": price_total,
        "new_or_lost": new_lost_total,
        "pure_volume_effect": pure_volume,
        "mix_effect": mix,
        "identity_residual": delta - volume_total - price_total - new_lost_total,
        "members": members,
        "r0": r0,
        "r1": r1,
        "v0": v0,
        "v1": v1,
    }


def _public_pvm(result: dict[str, Any]) -> dict[str, Any]:
    out = {key: _num(value) if isinstance(value, Fraction) else value for key, value in result.items() if key != "members"}
    out["members"] = [{k: (_num(v) if isinstance(v, Fraction) else v) for k, v in item.items()} for item in result["members"]]
    return out


def _support(p_value: float | None, direction_ok: bool, share: float | None, *, share_min: float = SUPPORT_SHARE) -> str:
    if p_value is None:
        return "inconclusive"
    if p_value >= diag_stats.ALPHA_WEAK:
        return "not_supported"
    if p_value < diag_stats.ALPHA_STRONG and direction_ok and share is not None and abs(share) >= share_min:
        return "supported"
    return "inconclusive"


def _daily(values: dict[str, Any], days: list[date], field: str) -> list[float]:
    out: list[float] = []
    for day in days:
        row = values.get(day.isoformat())
        if row is None:
            continue
        value = row.get(field)
        if value is None:
            continue
        out.append(float(value))
    return out


def _days(window: Window) -> list[date]:
    return [window.start + timedelta(days=i) for i in range(window.days)]


# ----------------------------------------------------------------- the run


def run_diagnosis(
    session: AppSession,
    adef: AnalysisDef,
    reference: Window,
    target: Window,
    *,
    proposals: list[dict[str, Any]] | None = None,
    proposal_label: str | None = None,
    metric_value: dict[str, Any] | None = None,
    persist: bool = True,
    statement_budget: int = 60,
    deadline: Deadline | None = None,
) -> dict[str, Any]:
    deadline = deadline or Deadline.for_session(session)
    state: dict[str, Any] = {}
    # SciPy and ruptures cannot be interrupted in-process: they run in one isolated child per run, killed at the deadline.
    with IsolatedWorker(deadline, "statistics") as worker:
        state["worker"] = worker
        return _run_guarded(session, adef, reference, target, proposals, proposal_label, metric_value, persist, statement_budget, deadline, state)


def _run_guarded(session, adef, reference, target, proposals, proposal_label, metric_value, persist, statement_budget, deadline, state) -> dict[str, Any]:
    try:
        return _run_diagnosis(session, adef, reference, target, proposals, proposal_label, metric_value, persist, statement_budget, deadline, state)
    except IsolatedError as exc:
        # The third-party statistics could not run (worker cap, crashed or malformed child): nothing is concluded and nothing is guessed.
        report = state["report"]
        for key in ("statistics", "hypotheses", "residual", "decomposition", "dimensions", "series", "model_proposals", "headline"):
            report.pop(key, None)
        report.update(status=STATUS_RUN_ERROR, verdict="not_completed", partial=True, hypotheses=[], reason=f"the isolated statistics could not run ({exc.code}); no conclusion is drawn")
        query = state.get("query")
        if query is not None:
            attach_query_trail(report, query)
        report["deadline"] = deadline.as_dict()
        return finalize(session, report, persist=persist)
    except DeadlineExpired as stop:
        report = state["report"]
        # Partial: facts that were already read stay (they are exact aggregates); no inference, hypothesis or residual is kept.
        for key in ("statistics", "hypotheses", "residual", "decomposition", "dimensions", "series", "model_proposals", "headline"):
            report.pop(key, None)
        report.update(status=STATUS_BUDGET, verdict="not_completed", partial=True, hypotheses=[], reason=f"the operation deadline was reached at {stop.stage}; no conclusion is drawn from a partial analysis")
        query = state.get("query")
        if query is not None:
            attach_query_trail(report, query)
        report["deadline"] = deadline.as_dict()
        return finalize(session, report, persist=persist)


def _run_diagnosis(session, adef, reference, target, proposals, proposal_label, metric_value, persist, statement_budget, deadline, state) -> dict[str, Any]:
    run_id = new_run_id()
    report = state["report"] = new_report("data_diagnosis_agent", session, run_id=run_id, title=f"Diagnosis of {adef.label}: {target.start} to {target.end} against {reference.start} to {reference.end}")
    report["analysis"] = {**adef.as_dict(), "reference_window": reference.as_dict(), "target_window": target.as_dict()}
    report["parameters"] = {
        "context_days": CONTEXT_DAYS,
        "min_days_for_inference": diag_stats.MIN_DAYS,
        "alpha_strong": diag_stats.ALPHA_STRONG,
        "alpha_weak": diag_stats.ALPHA_WEAK,
        "robust_z_threshold": diag_stats.Z_THRESHOLD,
        "support_share": SUPPORT_SHARE,
        "bootstrap_seed": diag_stats.BOOTSTRAP_SEED,
    }
    report["adapters"] = adapter_versions("duckdb", "scipy", "ruptures")
    report["limitations"] = [CAUSAL_NOTE]
    report["hypotheses"] = []
    try:
        components.require("scipy")
        components.require("ruptures")
    except components.ComponentMissing as exc:
        report.update(status="BLOCKED", verdict="blocked", reason=f"{exc.component} is not installed ({exc.hint}); no analysis ran and nothing was substituted")
        return finalize(session, report, persist=persist)
    try:
        low, high = check_windows(reference, target, CONTEXT_DAYS)
    except RuleError as exc:
        report.update(status=STATUS_REJECTED, verdict="rejected", reason=f"{exc.code}: {exc.message}")
        return finalize(session, report, persist=persist)
    report["parameters"]["series_span"] = {"start": low.isoformat(), "end": high.isoformat()}
    query = state["query"] = GovernedQuery(session, statement_budget=statement_budget, deadline=deadline)
    stats = _Isolated(state["worker"])
    statements = build_statements(adef, reference, target, low, high)
    names = list(statements)
    outcomes = dict(zip(names, query.run([statements[n] for n in names])))
    failed = [(n, o) for n, o in outcomes.items() if not o.complete or (n != "series" and len(o.rows) < 1 and n in ("coverage", "probe"))]
    if failed:
        return _abort(session, report, query, failed, persist)

    cover = outcomes["coverage"].records()[0]
    report["facts"] = {"table_rows_after_filter": cover["n_rows"], "rows_with_time": cover["n_time"], "data_first_day": cover["t_min"], "data_last_day": cover["t_max"]}
    if cover["n_rows"] in (0, None):
        report.update(status=STATUS_NEEDS_VERIFICATION, verdict="insufficient_data", reason="the filtered table is empty; nothing can be diagnosed")
        attach_query_trail(report, query)
        return finalize(session, report, persist=persist)
    series = {str(r["d"]): r for r in outcomes["series"].records()}
    ref_days, tgt_days = _days(reference), _days(target)
    value_field = "v"
    ref_present = [d for d in ref_days if d.isoformat() in series]
    tgt_present = [d for d in tgt_days if d.isoformat() in series]
    missing_ref = [d.isoformat() for d in ref_days if d.isoformat() not in series]
    missing_tgt = [d.isoformat() for d in tgt_days if d.isoformat() not in series]
    ref_total = sum((_frac(series[d.isoformat()]["v"]) for d in ref_present), Fraction(0))
    tgt_total = sum((_frac(series[d.isoformat()]["v"]) for d in tgt_present), Fraction(0))
    ref_rows = sum(int(series[d.isoformat()]["n"]) for d in ref_present)
    tgt_rows = sum(int(series[d.isoformat()]["n"]) for d in tgt_present)
    delta = tgt_total - ref_total
    facts = report["facts"]
    facts.update(
        reference_total=_num(ref_total),
        target_total=_num(tgt_total),
        change=_num(delta),
        change_pct=_num(delta / ref_total * 100) if ref_total != 0 else None,
        reference_rows=ref_rows,
        target_rows=tgt_rows,
        reference_days_with_data=len(ref_present),
        target_days_with_data=len(tgt_present),
        missing_days_reference=missing_ref,
        missing_days_target=missing_tgt,
        measure=adef.label,
    )
    if ref_total == 0:
        facts["change_pct_note"] = "reference total is zero: a percentage change is undefined (zero denominator)"
    insufficient = len(ref_present) < diag_stats.MIN_DAYS or len(tgt_present) < diag_stats.MIN_DAYS
    if insufficient:
        report.update(
            status=STATUS_NEEDS_VERIFICATION,
            verdict="insufficient_data",
            reason=f"fewer than {diag_stats.MIN_DAYS} days with data in a window (reference {len(ref_present)}, target {len(tgt_present)}); facts are shown, no inference is made",
        )
        report["residual"] = {"unexplained_change": _num(delta), "note": "nothing could be attributed"}
        attach_query_trail(report, query)
        report["metric_reconciliation"] = _reconcile(adef, cover, metric_value)
        return finalize(session, report, persist=persist)

    # ---- statistics on the daily series
    deadline.check("statistics")
    ref_daily = _daily(series, ref_days, value_field)
    tgt_daily = _daily(series, tgt_days, value_field)
    compare = stats.window_compare(ref_daily, tgt_daily)
    series_days = sorted(series)
    series_values = [float(series[d]["v"] or 0) for d in series_days]
    report["series"] = [{"day": d, "value": series[d]["v"], "rows": series[d]["n"]} for d in series_days]
    anomalies = stats.robust_anomalies(
        [d.isoformat() for d in tgt_present], [float(series[d.isoformat()]["v"] or 0) for d in tgt_present], ref_daily
    )
    changes = stats.change_points(series_days, series_values)
    report["statistics"] = {"window_comparison": compare, "target_anomalies": anomalies, "change_points": changes}
    overall_p = _max_p(compare)
    significant = bool(overall_p is not None and overall_p < diag_stats.ALPHA_STRONG)

    # ---- dimensions and decomposition
    volume_note = "volume = " + (f"sum of {adef.volume_column}" if adef.volume_column else "row count (price = value per row)")
    dims_report: list[dict[str, Any]] = []
    pvm_by_dim: dict[str, dict[str, Any]] = {}
    for dim in adef.dimensions:
        outcome = outcomes[f"dim:{dim}"]
        members = outcome.records()
        if len(members) > MAX_MEMBERS:
            dims_report.append({"dimension": dim, "skipped": f"more than {MAX_MEMBERS} members; not analyzed"})
            continue
        rows = []
        for m in members:
            ref_vol = _frac(m["ref_vol"]) if adef.volume_column else _frac(m["ref_n"])
            tgt_vol = _frac(m["tgt_vol"]) if adef.volume_column else _frac(m["tgt_n"])
            rows.append({"member": m["member"], "r0": _frac(m["ref_v"]), "r1": _frac(m["tgt_v"]), "v0": ref_vol, "v1": tgt_vol})
        total_r0 = sum((r["r0"] for r in rows), Fraction(0))
        total_r1 = sum((r["r1"] for r in rows), Fraction(0))
        consistent = total_r0 == ref_total and total_r1 == tgt_total
        decomposition = pvm(rows)
        pvm_by_dim[dim] = decomposition
        contributions = []
        for r in sorted(rows, key=lambda item: -abs(item["r1"] - item["r0"])):
            change = r["r1"] - r["r0"]
            contributions.append(
                {
                    "member": r["member"],
                    "reference": _num(r["r0"]),
                    "target": _num(r["r1"]),
                    "change": _num(change),
                    "share_of_change": _num(change / delta) if delta != 0 else None,
                    "reference_volume": _num(r["v0"]),
                    "target_volume": _num(r["v1"]),
                }
            )
        dims_report.append({"dimension": dim, "consistent_with_series_totals": consistent, "contributions": contributions, "decomposition": _public_pvm(decomposition)})
        if not consistent:
            report["limitations"].append(f"dimension {dim}: member totals differ from the daily series totals; read it as unverified")
    report["dimensions"] = dims_report

    # overall price-volume identity on the series
    v0 = Fraction(0)
    v1 = Fraction(0)
    for d in ref_present:
        v0 += _frac(series[d.isoformat()]["vol"]) if adef.volume_column else _frac(series[d.isoformat()]["n"])
    for d in tgt_present:
        v1 += _frac(series[d.isoformat()]["vol"]) if adef.volume_column else _frac(series[d.isoformat()]["n"])
    overall = pvm([{"member": "all", "r0": ref_total, "r1": tgt_total, "v0": v0, "v1": v1}])
    report["decomposition"] = {"basis": volume_note, "identity": "change = volume effect + price effect (+ new/lost); exact arithmetic", **_public_pvm(overall)}

    # ---- probes
    probe = outcomes["probe"].records()[0]

    # ---- hypotheses
    hypotheses: list[dict[str, Any]] = []
    sign = 1 if delta > 0 else -1 if delta < 0 else 0

    def share_of(value: Fraction | None) -> float | None:
        return float(value / delta) if value is not None and delta != 0 else None

    # data quality
    if adef.key_column:
        ref_dup = int(probe["ref_rows"]) - int(probe["ref_keys"]) - int(probe["ref_null_keys"])
        tgt_dup = int(probe["tgt_rows"]) - int(probe["tgt_keys"]) - int(probe["tgt_null_keys"])
        test = stats.rate_change(max(ref_dup, 0), int(probe["ref_rows"]), max(tgt_dup, 0), int(probe["tgt_rows"]))
        excess = Fraction(max(tgt_dup, 0), int(probe["tgt_rows"])) * tgt_total - Fraction(max(ref_dup, 0), int(probe["ref_rows"])) * ref_total if int(probe["tgt_rows"]) and int(probe["ref_rows"]) else None
        direction = sign == 0 or (excess is not None and (excess > 0) == (delta > 0))
        support = "not_supported" if not test.get("applicable") else _support(test.get("p_value"), direction, share_of(excess), share_min=0.2)
        if test.get("applicable") and tgt_dup > ref_dup and test["p_value"] < diag_stats.ALPHA_STRONG:
            support = "supported"
        hypotheses.append(
            {
                "id": "dq_duplicate_rows",
                "kind": "data_quality",
                "statement": f"Rows are duplicated on {adef.key_column} in the target window, which inflates the total.",
                "test": test,
                "evidence": {"duplicate_rows_reference": ref_dup, "duplicate_rows_target": tgt_dup, "rows_reference": int(probe["ref_rows"]), "rows_target": int(probe["tgt_rows"])},
                "explained_change_estimate": _num(excess) if excess is not None else None,
                "estimate_method": "duplicate share x window total, target minus reference (assumes duplicate rows carry the average value)",
                "support": support,
                "counter_evidence": [] if support == "supported" else ([f"duplicate rate did not rise significantly (reference {ref_dup}, target {tgt_dup})"] if test.get("applicable") else ["not testable"]),
            }
        )
    else:
        hypotheses.append({"id": "dq_duplicate_rows", "kind": "data_quality", "statement": "Duplicated rows.", "support": "not_testable", "counter_evidence": ["the analysis defines no key_column"]})
    if adef.measure_agg == "sum":
        test = stats.rate_change(int(probe["ref_null_measure"]), int(probe["ref_rows"]), int(probe["tgt_null_measure"]), int(probe["tgt_rows"]))
        hypotheses.append(
            {
                "id": "dq_missing_values",
                "kind": "data_quality",
                "statement": f"{adef.measure_column} is missing more often in the target window, which lowers the total.",
                "test": test,
                "evidence": {"null_reference": int(probe["ref_null_measure"]), "null_target": int(probe["tgt_null_measure"])},
                "support": "supported" if test.get("applicable") and test["rate_target"] > test["rate_reference"] and test["p_value"] < diag_stats.ALPHA_STRONG else "not_supported",
                "counter_evidence": [],
            }
        )
        test = stats.rate_change(int(probe["ref_negative"]), int(probe["ref_rows"]), int(probe["tgt_negative"]), int(probe["tgt_rows"]))
        hypotheses.append(
            {
                "id": "dq_negative_values",
                "kind": "data_quality",
                "statement": f"Negative {adef.measure_column} values appear more often in the target window.",
                "test": test,
                "evidence": {"negative_reference": int(probe["ref_negative"]), "negative_target": int(probe["tgt_negative"])},
                "support": "supported" if test.get("applicable") and test["rate_target"] > test["rate_reference"] and test["p_value"] < diag_stats.ALPHA_STRONG else "not_supported",
                "counter_evidence": [],
            }
        )
    gap_est = None
    if ref_present and tgt_total is not None:
        per_day = ref_total / len(ref_present)
        gap_est = -per_day * len(missing_tgt) + per_day * len(missing_ref)
    hypotheses.append(
        {
            "id": "dq_missing_days",
            "kind": "data_quality",
            "statement": "Days without any row in the target window lower the total.",
            "evidence": {"missing_days_reference": missing_ref, "missing_days_target": missing_tgt},
            "explained_change_estimate": _num(gap_est) if gap_est is not None else None,
            "estimate_method": "missing days x reference daily average",
            "support": "supported" if len(missing_tgt) > len(missing_ref) else "not_supported",
            "counter_evidence": [] if len(missing_tgt) > len(missing_ref) else ["no more days are missing in the target window than in the reference window"],
        }
    )
    # business: volume and price
    volume_days_ref = [float(series[d.isoformat()]["vol"] if adef.volume_column else series[d.isoformat()]["n"]) for d in ref_present]
    volume_days_tgt = [float(series[d.isoformat()]["vol"] if adef.volume_column else series[d.isoformat()]["n"]) for d in tgt_present]
    vol_test = stats.window_compare(volume_days_ref, volume_days_tgt)
    vol_p = _max_p(vol_test)
    vol_effect = overall["volume_effect"]
    hypotheses.append(
        {
            "id": "volume_change",
            "kind": "business",
            "statement": "The number of units (rows) changed and moves the total.",
            "test": vol_test,
            "explained_change": _num(vol_effect),
            "share_of_change": share_of(vol_effect),
            "support": _support(vol_p, (vol_effect > 0) == (delta > 0) if delta != 0 else True, share_of(vol_effect)),
            "counter_evidence": [] if vol_p is not None and vol_p < diag_stats.ALPHA_WEAK else ["daily volume did not change significantly between the windows"],
        }
    )
    if overall["v0"] > 0 and overall["v1"] > 0:
        price_ref = [float(series[d.isoformat()]["v"] or 0) / vv for d, vv in zip(ref_present, volume_days_ref) if vv]
        price_tgt = [float(series[d.isoformat()]["v"] or 0) / vv for d, vv in zip(tgt_present, volume_days_tgt) if vv]
        price_test = stats.window_compare(price_ref, price_tgt)
        price_p = _max_p(price_test)
        price_effect = overall["price_effect"]
        hypotheses.append(
            {
                "id": "price_change",
                "kind": "business",
                "statement": "The value per unit changed and moves the total.",
                "test": price_test,
                "explained_change": _num(price_effect),
                "share_of_change": share_of(price_effect),
                "support": _support(price_p, (price_effect > 0) == (delta > 0) if delta != 0 else True, share_of(price_effect)),
                "counter_evidence": [] if price_p is not None and price_p < diag_stats.ALPHA_WEAK else ["daily value per unit did not change significantly"],
            }
        )
    else:
        hypotheses.append({"id": "price_change", "kind": "business", "statement": "The value per unit changed.", "support": "not_testable", "counter_evidence": ["zero volume in a window: value per unit is undefined"]})

    # concentration and mix on the dimensions
    top_dim, top_member, top_share = None, None, 0.0
    for item in dims_report:
        if "contributions" not in item or not item["contributions"]:
            continue
        lead = item["contributions"][0]
        share = abs(float(lead["share_of_change"])) if lead.get("share_of_change") is not None else 0.0
        if top_dim is None or share > top_share:
            top_dim, top_member, top_share = item["dimension"], lead, share
    segment_series: dict[str, Any] = {}
    if top_dim is not None and delta != 0:
        extra_dims = {(p["dimension"]) for p in (proposals or []) if p.get("dimension") in adef.dimensions}
        want = [top_dim] + [d for d in sorted(extra_dims) if d != top_dim]
        for dim in want[:2]:
            members = next((d for d in dims_report if d["dimension"] == dim and "contributions" in d), None)
            if members is None or len(members["contributions"]) > SEGMENT_MEMBERS:
                continue
            seg = query.run_one(segment_statement(adef, dim, reference, target))
            if seg.complete:
                segment_series[dim] = seg.records()
        for dim, seg_rows in segment_series.items():
            by_member: dict[str, dict[str, dict[str, Any]]] = {}
            for r in seg_rows:
                by_member.setdefault(str(r["member"]), {})[str(r["d"])] = r
            contributions = next(d for d in dims_report if d["dimension"] == dim)["contributions"]
            lead = contributions[0]
            lead_key = str(lead["member"])
            rest_ref = _rest_series(by_member, lead_key, ref_days)
            rest_tgt = _rest_series(by_member, lead_key, tgt_days)
            seg_ref = _member_series(by_member.get(lead_key, {}), ref_days)
            seg_tgt = _member_series(by_member.get(lead_key, {}), tgt_days)
            seg_test = stats.window_compare(seg_ref, seg_tgt)
            rest_test = stats.window_compare(rest_ref, rest_tgt)
            lead_share = lead.get("share_of_change")
            seg_p, rest_p = _max_p(seg_test), _max_p(rest_test)
            support = "inconclusive"
            counter: list[str] = []
            if lead_share is not None and seg_p is not None and rest_p is not None:
                if abs(lead_share) >= SUPPORT_SHARE and seg_p < diag_stats.ALPHA_STRONG and rest_p >= diag_stats.ALPHA_WEAK:
                    support = "supported"
                elif seg_p >= diag_stats.ALPHA_WEAK:
                    support = "not_supported"
                if rest_p < diag_stats.ALPHA_WEAK:
                    counter.append(f"the remaining members also changed significantly (p={rest_p:.4f}); the change is not confined to {lead['member']}")
                if abs(lead_share) < SUPPORT_SHARE:
                    counter.append(f"{lead['member']} accounts for {abs(lead_share):.0%} of the change, below the {SUPPORT_SHARE:.0%} threshold")
            hypotheses.append(
                {
                    "id": f"segment_concentration:{dim}={lead['member']}",
                    "kind": "business",
                    "statement": f"The change is concentrated in {dim} = {lead['member']}.",
                    "test": {"segment": seg_test, "rest": rest_test},
                    "explained_change": lead["change"],
                    "share_of_change": lead_share,
                    "support": support,
                    "counter_evidence": counter,
                    "proposed_by": proposal_label if any(p.get("dimension") == dim for p in (proposals or [])) else "deterministic ranking",
                }
            )
    for dim, decomposition in pvm_by_dim.items():
        item = next(d for d in dims_report if d["dimension"] == dim)
        members = item["contributions"]
        if decomposition["mix_effect"] is None or len(members) < 2:
            continue
        counts = [[int(c["reference_volume"] or 0), int(c["target_volume"] or 0)] for c in members if (c["reference_volume"] or c["target_volume"])]
        mix_p = None
        if len(counts) >= 2 and all(sum(col) > 0 for col in zip(*counts)):
            try:
                mix_p = stats.mix_change(counts)["p_value"]
            except ValueError:
                mix_p = None
        mix_share = share_of(decomposition["mix_effect"])
        hypotheses.append(
            {
                "id": f"mix_change:{dim}",
                "kind": "business",
                "statement": f"The composition of volume across {dim} shifted and moves the total.",
                "test": {"method": "scipy.stats.chi2_contingency on member volumes (reference vs target)", "p_value": mix_p},
                "explained_change": _num(decomposition["mix_effect"]),
                "share_of_change": mix_share,
                "support": _support(mix_p, (decomposition["mix_effect"] > 0) == (delta > 0) if delta != 0 else True, mix_share, share_min=0.2),
                "counter_evidence": [] if mix_p is not None and mix_p < diag_stats.ALPHA_WEAK else ["the member mix did not shift significantly"],
            }
        )
    deadline.check("hypotheses")
    if deadline.expired_at:  # a governed read was refused or cut short, so the segment evidence above may be missing
        raise DeadlineExpired(deadline.expired_at)
    report["hypotheses"] = hypotheses
    if proposals:
        report["model_proposals"] = {"label": proposal_label, "items": proposals, "role": "suggested which dimensions to examine; every number and verdict is deterministic"}

    # ---- residual, verdict
    supported = [h for h in hypotheses if h["support"] == "supported"]
    dq_supported = [h for h in supported if h["kind"] == "data_quality"]
    residual: dict[str, Any] = {"change": _num(delta), "identity_residual": _num(overall["identity_residual"])}
    if top_member is not None and top_member.get("change") is not None:
        residual["outside_top_segment"] = _num(delta - _frac(top_member["change"]))
        residual["top_segment"] = {"dimension": top_dim, "member": top_member["member"]}
    dq_total = sum((_frac(h.get("explained_change_estimate")) for h in dq_supported if h.get("explained_change_estimate") is not None), Fraction(0))
    residual["after_data_quality_estimates"] = _num(delta - dq_total) if dq_supported else _num(delta)
    residual["note"] = "'outside_top_segment' is the change not located in the leading segment; 'after_data_quality_estimates' is the change left after subtracting estimated data-quality effects"
    report["residual"] = residual
    business_supported = [h for h in supported if h["kind"] == "business"]
    if dq_supported:
        verdict = "data_quality_suspected"
        headline = "Data-quality problems are supported by the tests; resolve them before reading the change as a business movement."
    elif significant or (anomalies.get("flagged") and delta != 0):
        verdict = "significant_change"
        headline = "The daily series differs between the windows beyond chance under the stated tests."
    elif business_supported:
        verdict = "significant_change"
        headline = "The total moved within normal day-to-day variation, but at least one segment or component changed significantly under the stated tests."
    else:
        verdict = "no_significant_change"
        headline = "No statistically significant change between the windows under the stated tests."
    report["verdict"] = verdict
    report["headline"] = headline
    deadline.check("report")  # nothing is reported completed after the absolute deadline
    report["status"] = STATUS_COMPLETED
    report["metric_reconciliation"] = _reconcile(adef, cover, metric_value)
    attach_query_trail(report, query)
    return finalize(session, report, persist=persist)


class _Isolated:
    """SciPy and ruptures in the isolated child with the operation deadline: at the deadline the work is killed and discarded."""

    def __init__(self, worker: IsolatedWorker) -> None:
        self.worker = worker

    def _call(self, name: str, **arguments: Any) -> Any:
        try:
            return self.worker.call(f"stats.{name}", arguments)
        except IsolatedError as exc:
            if exc.code == "component_missing":
                raise components.ComponentMissing(str(exc.details.get("component", "scipy")), str(exc.details.get("hint", ""))) from exc
            raise  # fail closed: a statistic that could not be computed is never replaced by a guess (the run reports run_error)

    def window_compare(self, reference: list[float], target: list[float]) -> Any:
        return self._call("window_compare", reference=reference, target=target)

    def robust_anomalies(self, days: list[str], values: list[float], baseline: list[float]) -> Any:
        return self._call("robust_anomalies", days=days, values=values, baseline=baseline)

    def change_points(self, days: list[str], values: list[float]) -> Any:
        return self._call("change_points", days=days, values=values)

    def rate_change(self, bad_ref: int, n_ref: int, bad_tgt: int, n_tgt: int) -> Any:
        return self._call("rate_change", bad_ref=bad_ref, n_ref=n_ref, bad_tgt=bad_tgt, n_tgt=n_tgt)

    def mix_change(self, counts: list[list[int]]) -> Any:
        return self._call("mix_change", counts=counts)


def _max_p(test: dict[str, Any]) -> float | None:
    """The less significant of the two window tests (both must agree to count as significant)."""

    if not test.get("applicable"):
        return None
    ps = [test.get("welch_t", {}).get("p_value"), test.get("mann_whitney_u", {}).get("p_value")]
    ps = [p for p in ps if p is not None]  # an undefined test (zero variance) is skipped; the other must still decide
    return max(ps) if ps else None


def _member_series(rows: dict[str, dict[str, Any]], days: list[date]) -> list[float]:
    return [float(rows[d.isoformat()]["v"] or 0) for d in days if d.isoformat() in rows]


def _rest_series(by_member: dict[str, dict[str, dict[str, Any]]], lead: str, days: list[date]) -> list[float]:
    out = []
    for d in days:
        key = d.isoformat()
        total, seen = 0.0, False
        for member, rows in by_member.items():
            if member != lead and key in rows:
                total += float(rows[key]["v"] or 0)
                seen = True
        if seen:
            out.append(total)
    return out


def _reconcile(adef: AnalysisDef, cover: dict[str, Any], metric_value: dict[str, Any] | None) -> dict[str, Any] | None:
    if adef.metric_ref is None:
        return None
    info: dict[str, Any] = {"metric": {"metric_id": adef.metric_ref[0], "version": adef.metric_ref[1]}, "whole_table_total": cover.get("total")}
    if metric_value is None:
        info["status"] = "not_run"
        return info
    info["trusted_bi_status"] = metric_value.get("status")
    info["certified"] = bool(metric_value.get("certified"))
    info["certified_value"] = metric_value.get("value")
    if metric_value.get("certified"):
        info["reconciled"] = str(metric_value.get("value")) == str(cover.get("total"))
        info["note"] = "the whole-table aggregate " + ("equals" if info["reconciled"] else "DIFFERS from") + " the certified Trusted BI value"
    else:
        info["reconciled"] = None
        info["note"] = "Trusted BI did not certify this metric (see its rules); the diagnosis total is an uncertified aggregate"
    return info


def _abort(session: AppSession, report: dict[str, Any], query: GovernedQuery, failed: list[tuple[str, Outcome]], persist: bool) -> dict[str, Any]:
    first_name, first = failed[0]
    mapping = {"rejected": STATUS_REJECTED, "budget_exhausted": STATUS_BUDGET, "ok": STATUS_NEEDS_VERIFICATION}
    report["status"] = mapping.get(first.status, STATUS_RUN_ERROR)
    report["verdict"] = "not_completed"
    reason = f"statement '{first_name}' did not complete: {first.status} {first.code or ''}".strip()
    if first.status == "ok" and first.truncated:
        reason = f"statement '{first_name}' hit the gateway row or byte ceiling; a partial result is never analyzed"
    report["reason"] = reason
    attach_query_trail(report, query)
    return finalize(session, report, persist=persist)
