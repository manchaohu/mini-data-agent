"""Data Diagnosis Agent page."""

from __future__ import annotations

import streamlit as st

from mini_data_agent.app.render import clean
from mini_data_agent.app.ui import common, pro_common
from mini_data_agent.pro import analysis_def, diagnosis
from mini_data_agent.pro.quality import load_scope
from mini_data_agent.pro.rules import RuleError, family

workspace = common.workspace_from_argv()
session = pro_common.session(st, workspace)
pro_common.header(
    st,
    "Data Diagnosis Agent",
    "Why did a measure move between a reference window and a target window? Governed aggregates, SciPy statistics and ruptures change points, "
    "hypotheses with counter-evidence. Associations in observed data are never shown as proven causes.",
    workspace,
)
scope = load_scope(session)
assets = {a.asset_id: a for a in scope.assets}
asset_id = st.selectbox("Table", list(assets))
asset = assets[asset_id]
time_cols = [c.name for c in asset.columns if family(c.type_name) in ("date", "timestamp")]
num_cols = [c.name for c in asset.columns if family(c.type_name) in ("integer", "number")]
text_cols = [c.name for c in asset.columns if family(c.type_name) in ("text", "integer")]
col1, col2, col3 = st.columns(3)
time_col = col1.selectbox("Time column", time_cols) if time_cols else None
agg = col2.selectbox("Measure", ["sum", "count"])
measure_col = col3.selectbox("Measure column", num_cols) if num_cols and agg == "sum" else None
dims = st.multiselect("Split by (at most 4)", text_cols, max_selections=4)
filter_col = st.selectbox("Equality filter column (optional)", [""] + [c.name for c in asset.columns if family(c.type_name) == "text"])
filter_val = st.text_input("Filter value", "") if filter_col else ""
key_col = st.selectbox("Key column for duplicate checks (optional)", [""] + [c.name for c in asset.columns])
ref = st.text_input("Reference window START:END", "2026-03-01:2026-03-14")
tgt = st.text_input("Target window START:END", "2026-03-15:2026-03-28")
if st.button("Diagnose", type="primary"):
    document = {"schema": "mda.analysis.1", "analysis_id": "ui_analysis", "scope_id": scope.scope_id, "status": "confirmed", "label": measure_col or "row count", "asset": asset_id,
                "time_column": time_col, "measure": {"agg": agg, **({"column": measure_col} if agg == "sum" else {})}, "dimensions": dims}
    if filter_col:
        document["filter"] = {"column": filter_col, "op": "eq", "value": filter_val}
    if key_col:
        document["key_column"] = key_col
    try:
        adef = analysis_def.parse_analysis(document, scope)
        st.session_state["diagnosis"] = diagnosis.run_diagnosis(session, adef, analysis_def.parse_window(ref), analysis_def.parse_window(tgt))
    except RuleError as exc:
        st.session_state["diagnosis"] = {"status": "rejected", "verdict": "rejected", "reason": f"{exc.code}: {exc.message}"}
report = st.session_state.get("diagnosis")
if report:
    pro_common.status_banner(st, report)
    if report.get("headline"):
        st.subheader(report["headline"])
    facts = report.get("facts") or {}
    if "reference_total" in facts:
        a, b, c = st.columns(3)
        a.metric("Reference total", facts["reference_total"])
        b.metric("Target total", facts["target_total"])
        c.metric("Change", facts["change"], None if facts.get("change_pct") is None else f"{facts['change_pct']}%")
    if report.get("series"):
        st.line_chart({row["day"]: float(row["value"] or 0) for row in report["series"]})
    stats = (report.get("statistics") or {}).get("window_comparison") or {}
    if stats.get("applicable"):
        fmt = lambda v: "undefined" if v is None else f"{v:.4g}"  # noqa: E731
        st.caption(f"Welch p={fmt(stats['welch_t']['p_value'])} · Mann-Whitney p={fmt(stats['mann_whitney_u']['p_value'])} · Cohen's d={stats.get('cohens_d')} · n={stats['n_reference']}/{stats['n_target']} days")
    points = ((report.get("statistics") or {}).get("change_points") or {}).get("stable") or []
    if points:
        st.caption("Stable change points (ruptures PELT): " + ", ".join(p["day"] for p in points))
    if report.get("hypotheses"):
        st.table([{"hypothesis": h["id"], "kind": h["kind"], "support": h["support"], "explained": h.get("explained_change", h.get("explained_change_estimate")), "share": h.get("share_of_change")} for h in report["hypotheses"]])
        for h in report["hypotheses"]:
            for note in h.get("counter_evidence", []):
                st.write(f"Counter-evidence for `{h['id']}`: {clean(note, 250)}")
    if report.get("residual"):
        pro_common.json_block(st, report["residual"], 1500)
    st.info(clean((report.get("limitations") or [""])[0], 500))
    pro_common.evidence_line(st, report)
