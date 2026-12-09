"""Data Explorer page. Launch: ``mda ui explorer --workspace WS``."""

from __future__ import annotations

import streamlit as st

from mini_data_agent.app.analysis import explore
from mini_data_agent.app.render import clean
from mini_data_agent.app.runner import GOALS, HybridRequest, credentials_present, run_hybrid
from mini_data_agent.app.ui import common
from mini_data_agent.app.workspace import summarize

st.set_page_config(page_title="Mini Data Agent: Data Explorer", layout="wide")
workspace = common.workspace_from_argv()
session = common.open_session(st, workspace)

st.title("Data Explorer")
st.write(
    "Catalog, profile and relationship observations over your imported data, plus unconfirmed candidate "
    "definitions. Observations are not business results. Nothing here approves a definition."
)
summary = summarize(workspace)
st.caption(f"Scope `{summary.scope_id}` · snapshot `{summary.snapshot_id[:21]}…` · {len(summary.assets)} authorized assets")

tab_report, tab_candidates, tab_workspace = st.tabs(["Observations", "Candidates", "Workspace"])

with tab_report:
    if st.button("Run deterministic exploration", type="primary"):
        st.session_state["report"] = explore(session)
    report = st.session_state.get("report")
    if report is None:
        st.info("Press the button. This makes gateway observations only; zero model calls.")
    else:
        common.mode_caption(st, report.mode)
        common.banner(st, report.status, certified=False)
        st.caption(f"Evidence records: {len(report.evidence_ids)} · hashes re-verified: {report.evidence_verified}")
        for asset in report.assets:
            st.subheader(f"{asset.asset_id} ({asset.rows} rows)")
            st.table(
                [
                    {
                        "column": c.name,
                        "type": c.type,
                        "non_null": c.non_null,
                        "distinct": c.distinct,
                        "min": clean(c.minimum, 80),
                        "max": clean(c.maximum, 80),
                        "flags": "; ".join(c.flags),
                    }
                    for c in asset.columns
                ]
            )
        st.subheader("Observed relationships (counts only, unconfirmed)")
        if report.relationships:
            st.table(
                [
                    {
                        "relationship": f"{r.left}.{r.left_column} -> {r.right}.{r.right_column}",
                        "observed_cardinality": r.observed_cardinality,
                        "unmatched_child_keys": r.unmatched_child_keys,
                        "flags": "; ".join(r.flags),
                        "evidence": r.evidence_id,
                    }
                    for r in report.relationships
                ]
            )
        else:
            st.write("None probed.")
        common.limitations(st, report.limitations)
        with st.expander("Evidence"):
            for observation in report.observations:
                if observation.evidence is not None:
                    common.evidence_panel(st, observation.evidence)

with tab_candidates:
    task = st.selectbox("Task", list(GOALS))
    real = st.checkbox("Use a real model (needs MDA_MODEL_* in the environment)", value=False)
    model = st.text_input("Model id", value="", disabled=not real)
    egress = st.checkbox(
        "I accept that bounded observations of the authorized assets are sent to the configured provider",
        value=False,
        disabled=not real,
    )
    if real and not credentials_present():
        st.info("BLOCKED: MDA_MODEL_API_KEY and MDA_MODEL_BASE_URL are not configured. Nothing will run.")
    if st.button("Run candidate task"):
        st.session_state["hybrid"] = run_hybrid(
            HybridRequest(workspace=summary.root, task_kind=task, real=real, model=model or None, accept_egress=egress)
        )
    run = st.session_state.get("hybrid")
    if run is not None:
        st.caption(f"Mode: **{run.label}**")
        common.banner(st, run.status)
        if run.reason:
            st.write(run.reason)
        st.warning("Needs operator verification. " + run.note)
        if run.ran:
            st.caption(f"exit {run.exit_code} · {run.duration_s:.2f}s · model calls {run.model_calls}")
        for proposal in run.proposals:
            st.text(f"[{proposal.kind}] {clean(proposal.subject)} -> {clean(proposal.definition)} · assessed={clean(proposal.assessed)} · approved={proposal.approved}")
        for entry in run.profiles:
            st.text("profile: " + clean(entry))
        common.limitations(st, list((run.result or {}).get("limitations") or []))
        with st.expander("Evidence"):
            common.evidence_panel(st, run.evidence)
        with st.expander("Command"):
            st.code(run.command_line() if run.ran else "The kernel was not started.", language="bash")

with tab_workspace:
    st.table(
        [
            {"asset": a.asset_id, "rows": a.rows, "source": a.source_format, "source_sha256": (a.source_sha256 or "")[:16], "columns": len(a.columns)}
            for a in summary.assets
        ]
    )
    if summary.hidden_assets:
        st.caption("Stored outside the authorized scope: " + ", ".join(clean(n) for n in summary.hidden_assets))
