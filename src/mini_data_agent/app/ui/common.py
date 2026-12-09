"""Shared Streamlit helpers. Every string from data is shown as text, never as HTML."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from mini_data_agent.app import AppError
from mini_data_agent.app.render import STATUS_MEANING, clean


def workspace_from_argv() -> str:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--workspace", required=True)
    args, _ = parser.parse_known_args(sys.argv[1:])
    return args.workspace


def banner(st: Any, status: str, certified: bool | None = None) -> None:
    text = STATUS_MEANING.get(status, status)
    if status == "completed" and certified is not False:
        st.success(text)
    elif status in ("BLOCKED", "REFUSED"):
        st.info(text)
    elif status in ("needs_verification", "budget_exhausted") or (status == "completed" and certified is False):
        st.warning(text)
    else:
        st.error(text)


def mode_caption(st: Any, mode: str) -> None:
    st.caption(f"Mode: **{mode}**")


def limitations(st: Any, items: list[str]) -> None:
    if items:
        st.markdown("**Limitations**")
        for item in items:
            st.text("- " + clean(item, 500))


def evidence_panel(st: Any, evidence: Any) -> None:
    """Evidence items read back through the kernel store. Payloads are untrusted data."""

    if evidence is None:
        st.write("No evidence.")
        return
    if evidence.all_verified:
        st.caption("Every payload hash was re-checked by the kernel EvidenceStore.")
    for error in evidence.integrity_errors:
        st.error("Integrity error: " + clean(error))
    for item in evidence.evidence:
        with st.expander(f"{item.tool_name} · {item.evidence_id}"):
            st.caption("Untrusted data, shown as text. Secrets are redacted by the kernel.")
            st.code(clean(item.statement or "", 2000), language="text")
            st.code(json.dumps(item.payload, indent=2, sort_keys=True, default=str)[:6000], language="json")


def open_session(st: Any, workspace: str) -> Any:
    from mini_data_agent.app.session import AppSession

    try:
        return AppSession.open(workspace)
    except AppError as exc:
        st.error(f"{exc.code}: {clean(exc.safe_message, 500)}")
        st.stop()
        return None
