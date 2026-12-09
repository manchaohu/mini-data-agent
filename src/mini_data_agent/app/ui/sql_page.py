"""SQL Advisor page."""

from __future__ import annotations

import streamlit as st

from mini_data_agent.app.render import clean
from mini_data_agent.app.ui import common, pro_common
from mini_data_agent.pro import sql_advisor

workspace = common.workspace_from_argv()
session = pro_common.session(st, workspace)
pro_common.header(
    st,
    "SQL Advisor",
    "Paste one DuckDB SELECT. It is checked by the kernel SQL gate first, then analyzed with SQLGlot; candidate rewrites are compared on this snapshot "
    "(result multiset and order) and timed with EXPLAIN ANALYZE in the read-only worker. Nothing is written.",
    workspace,
)
sql = st.text_area("Statement", "SELECT region AS r, COUNT(*) AS n FROM main.orders GROUP BY region ORDER BY region", max_chars=4000, height=140)
measure = st.checkbox("Measure plans and timings", value=True)
if st.button("Analyze", type="primary"):
    st.session_state["advisor"] = sql_advisor.run_advisor(session, sql, measure=measure)
report = st.session_state.get("advisor")
if report:
    pro_common.status_banner(st, report)
    for f in (report.get("original") or {}).get("static_findings", []):
        st.write(f"**{f['severity']}** `{f['rule']}`: {clean(f['message'], 250)}")
    for c in report.get("candidates", []):
        with st.expander(f"{c['candidate_id']}: {c['verdict']}"):
            st.code(clean(c["sql"], 1500), language="sql")
            st.write(clean(c.get("reason", ""), 300))
            for risk in c.get("risks", []):
                st.warning(clean(risk, 250))
            if c.get("performance"):
                pro_common.json_block(st, c["performance"], 1500)
    if report.get("recommendation"):
        st.success(f"{report['recommendation']['action']}: {clean(report['recommendation']['why'], 300)}")
    st.info(clean(report["limitations"][0], 400))
    pro_common.evidence_line(st, report)
