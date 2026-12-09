"""Trusted BI page. Launch: ``mda ui bi --workspace WS``."""

from __future__ import annotations

import streamlit as st

from mini_data_agent.app import bi
from mini_data_agent.app.render import clean
from mini_data_agent.app.ui import common
from mini_data_agent.app.workspace import summarize

st.set_page_config(page_title="Mini Data Agent: Trusted BI", layout="wide")
workspace = common.workspace_from_argv()
session = common.open_session(st, workspace)

st.title("Trusted BI")
st.write(
    "Operator-confirmed metrics only. Each run is a deterministic workflow with zero model calls: bind the "
    "semantic document, compile a fanout-safe plan, check data-quality rules and publish a value only when "
    "every rule passes."
)
summary = summarize(workspace)
st.caption(f"Scope `{summary.scope_id}` · snapshot `{summary.snapshot_id[:21]}…`")

tab_metric, tab_policy = st.tabs(["Metric", "Read-only policy"])

with tab_metric:
    entries, catalog = bi.confirmed_metrics(session)
    if not entries:
        common.banner(st, catalog.status, certified=False)
        st.info("No operator-confirmed semantic document is installed. Install one with `mda semantic install`.")
        common.limitations(st, catalog.limitations)
    else:
        st.table([e.__dict__ for e in entries])
        labels = [f"{e.metric_id} v{e.version}" for e in entries]
        chosen = st.selectbox("Metric", labels)
        entry = entries[labels.index(chosen)]
        if st.button("Compute", type="primary"):
            st.session_state["bi"] = bi.compute_metric(session, entry.metric_id, entry.version)
        result = st.session_state.get("bi")
        if result is not None:
            common.mode_caption(st, result.mode)
            common.banner(st, result.status, certified=result.certified)
            if result.certified and result.result:
                st.metric("Certified value", f"{result.result.get('value')} {result.result.get('unit')}")
                components = result.result.get("components") or {}
                st.write(f"Components: base={components.get('base')}, child={components.get('child')}, reported={components.get('reported')}")
                st.caption(f"plan_hash {result.result.get('plan_hash')} · semantic hash {result.config_hash}")
                st.table(result.result.get("rule_verdicts") or [])
            else:
                st.markdown("### No value published")
            common.limitations(st, result.limitations)
            with st.expander("Evidence"):
                common.evidence_panel(st, result.evidence)

with tab_policy:
    view = bi.policy_view(workspace)
    st.write(f"Scope `{view['scope_id']}`, policy `{view['policy_version']}`.")
    st.table([{"asset": a["asset_id"], "columns": ", ".join(a["columns"])} for a in view["assets"]])
    st.table([{"probe": d.label, "decision": d.decision, "reason": d.reason or "", "statement": clean(d.statement)} for d in view["decisions"]])
    st.caption(view["note"])
