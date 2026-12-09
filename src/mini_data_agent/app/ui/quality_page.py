"""Data Quality Agent page. Launch: ``mda ui pro --workspace WS`` or this page alone via streamlit."""

from __future__ import annotations

import streamlit as st

from mini_data_agent.app import AppError
from mini_data_agent.app.render import clean
from mini_data_agent.app.ui import common, pro_common
from mini_data_agent.pro import components, quality, quality_draft
from mini_data_agent.pro.store import ProStore

workspace = common.workspace_from_argv()
session = pro_common.session(st, workspace)
pro_common.header(
    st,
    "Data Quality Agent",
    "Run operator-confirmed rules over the whole authorized tables. Counts are exact; samples are limited; a rule that was not "
    "fully checked is never shown as passed. Rules are confirmed by the operator (CLI), never by this page or a model.",
    workspace,
)
store = ProStore(session.root)
gx = components.probe("great_expectations")
st.caption(f"Great Expectations: {gx.get('version') or 'not installed'}" + ("" if gx.get("importable") else " (BLOCKED: pip install \"mini-data-agent[professional]\"; DuckDB rules still run)"))
tab_run, tab_draft = st.tabs(["Run rules", "Draft proposals"])

with tab_run:
    names = store.names("rules")
    if not names:
        st.info("No confirmed rule set yet. Create one with `mda quality confirm --workspace WS --file quality_rules.json`.")
    else:
        chosen = st.selectbox("Confirmed rule set", names)
        executor = st.selectbox("Executor", ["auto", "duckdb", "gx"])
        if st.button("Run quality check", type="primary"):
            try:
                ruleset = quality.ruleset_from_document(session, store.read("rules", chosen))
                st.session_state["quality"] = quality.run_quality(session, ruleset, quality.QualityOptions(executor=executor))
            except AppError as exc:
                st.session_state["quality"] = {"status": "rejected", "verdict": "rejected", "reason": f"{exc.code}: {exc.safe_message}"}
        report = st.session_state.get("quality")
        if report:
            pro_common.status_banner(st, report)
            st.caption(f"Third-party adapter: {report.get('third_party_quality_adapter')}")
            rows = [
                {"rule": r["rule_id"], "type": r["type"], "status": r["status"], "executor": r.get("executor") or "-", "checked": r.get("checked_rows"), "failed": r.get("failed_rows"), "nulls": r.get("null_rows")}
                for r in report.get("rules", [])
            ]
            if rows:
                st.table(rows)
            for r in report.get("rules", []):
                if r["status"] != "passed":
                    with st.expander(f"{r['rule_id']}: {r['status']}"):
                        for reason in r.get("reasons", []):
                            st.write(clean(reason, 300))
                        if r.get("samples"):
                            st.caption("Limited samples (untrusted data, shown as text)")
                            st.table([{k: clean(v, 80) for k, v in s.items()} for s in r["samples"]])
            pro_common.evidence_line(st, report)

with tab_draft:
    description = st.text_area("Business description (optional)", "", max_chars=600)
    if st.button("Propose rule drafts (zero model calls)"):
        st.session_state["quality_draft"] = quality_draft.draft_rules(session, description)
    draft = st.session_state.get("quality_draft")
    if draft:
        st.warning("These are proposals, not approved rules.")
        st.table([{"rule": c["rule"]["rule_id"], "type": c["rule"]["type"], "asset": c["rule"]["asset"], "confidence": c["confidence"], "basis": clean(c["basis"], 100)} for c in draft["candidates"] if c.get("rule")])
        st.code(f"mda quality confirm --workspace WS --draft {draft['draft_id']} --ruleset-id NAME --version 1", language="bash")
