"""Semantic Assistant page. Drafts only: approval is an operator CLI step."""

from __future__ import annotations

import streamlit as st

from mini_data_agent.app import AppError, bi
from mini_data_agent.app.render import clean
from mini_data_agent.app.ui import common, pro_common
from mini_data_agent.pro import components, semantic_assistant as sa

workspace = common.workspace_from_argv()
session = pro_common.session(st, workspace)
pro_common.header(
    st,
    "Semantic Assistant",
    "Draft entities, measures and metrics from the workspace or from a MetricFlow-style configuration (restricted subset). "
    "A draft is never a definition: the operator approves it with `mda semantic approve`, which binds the draft hash, scope, snapshot and version.",
    workspace,
)
mf = components.probe("metricflow")
st.caption(f"MetricFlow semantic-interfaces parser: {mf.get('version') or 'not installed'}")
tab_propose, tab_import, tab_bi = st.tabs(["Propose from data", "Import MetricFlow YAML", "Trusted BI"])


def show(draft: dict) -> None:
    st.warning("DRAFT, not approved. " + clean(draft["mode"], 200))
    st.caption(f"kernel validation: {draft['kernel_validation']} · draft hash `{draft['draft_hash']}`")
    st.table([{"metric": m["metric_id"], "operation": m["operation"], "label": m["label"]} for m in draft["document"]["metrics"]])
    for item in draft.get("rejected", []):
        st.error(f"REJECTED {item['element']}: {clean(item['reason'], 250)}")
    for item in draft.get("losses", []):
        st.write(f"Loss: {clean(item, 250)}")
    st.code(f"mda semantic approve --workspace WS --draft {draft['draft_id']} --draft-hash {draft['draft_hash']} --version {draft['document']['version']}", language="bash")


with tab_propose:
    description = st.text_input("Business description", "total completed revenue of orders", max_chars=500)
    if st.button("Propose (zero model calls)"):
        st.session_state["sem_draft"] = sa.propose(session, description)
    if st.session_state.get("sem_draft"):
        show(st.session_state["sem_draft"])
with tab_import:
    text = st.text_area("MetricFlow-style YAML", "", height=240, max_chars=60000)
    semantic_id = st.text_input("Semantic id", "imported_semantics")
    if st.button("Import to a draft") and text.strip():
        try:
            st.session_state["sem_import"] = sa.from_metricflow(session, text, semantic_id=semantic_id)
        except AppError as exc:
            st.session_state["sem_import"] = None
            st.error(f"{exc.code}: {clean(exc.safe_message, 400)}")
    if st.session_state.get("sem_import"):
        show(st.session_state["sem_import"])
with tab_bi:
    entries, catalog = bi.confirmed_metrics(session)
    if not entries:
        st.info("No approved semantic document is installed.")
    else:
        st.table([e.__dict__ for e in entries])
        labels = [f"{e.metric_id} v{e.version}" for e in entries]
        pick = st.selectbox("Metric", labels)
        entry = entries[labels.index(pick)]
        if st.button("Compute through Trusted BI"):
            result = bi.compute_metric(session, entry.metric_id, entry.version)
            common.banner(st, result.status, certified=result.certified)
            if result.certified:
                st.metric("Certified value", f"{result.value} {(result.result or {}).get('unit')}")
            else:
                st.markdown("### No value published")
                common.limitations(st, result.limitations)
