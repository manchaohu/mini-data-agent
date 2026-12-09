"""Shared pieces of the professional Streamlit pages (MDA-02 F). Text from data is shown as text."""

from __future__ import annotations

import json
from typing import Any

from mini_data_agent.app import AppError
from mini_data_agent.app.render import STATUS_MEANING, clean
from mini_data_agent.app.ui import common

BUDGET = {"max_rows": 1000}


def session(st: Any, workspace: str) -> Any:
    from mini_data_agent.app.session import AppSession

    try:
        return AppSession.open(workspace, budget=dict(BUDGET))
    except AppError as exc:
        st.error(f"{exc.code}: {clean(exc.safe_message, 500)}")
        st.stop()
        return None


def header(st: Any, title: str, blurb: str, workspace: str) -> None:
    from mini_data_agent.app.workspace import summarize

    st.title(title)
    st.write(blurb)
    summary = summarize(workspace)
    st.caption(f"Scope `{summary.scope_id}` · snapshot `{summary.snapshot_id[:21]}…` · {len(summary.assets)} authorized assets · 127.0.0.1 only")


def status_banner(st: Any, report: dict[str, Any]) -> None:
    status = str(report.get("status"))
    certified = False if status == "completed" else None
    common.banner(st, status, certified=certified)
    st.caption(f"Verdict: **{report.get('verdict')}** · mode: {report.get('mode')} · model calls: {report.get('model', {}).get('calls', 0)} · certified: False")
    if report.get("reason"):
        st.warning(clean(report["reason"], 500))


def evidence_line(st: Any, report: dict[str, Any]) -> None:
    evidence = report.get("evidence") or {}
    st.caption(
        f"{len(evidence.get('evidence_ids', []))} gateway evidence records in {len(evidence.get('task_ids', []))} tasks · "
        f"report `{report.get('report_name', '-')}` · verify with `mda pro verify`"
    )


def json_block(st: Any, value: Any, limit: int = 5000) -> None:
    st.code(json.dumps(value, indent=2, sort_keys=True, default=str)[:limit], language="json")


def meaning(status: str) -> str:
    return STATUS_MEANING.get(status, status)
