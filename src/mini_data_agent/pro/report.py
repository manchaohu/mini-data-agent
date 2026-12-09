"""Run reports shared by the four applications (MDA-02 A).

A report states what was computed, by which executor and version, over which scope and
snapshot, under which rule or analysis version and parameters, with which actual
coverage and budget, and which gateway evidence supports it. ``verify_report`` re-reads
every referenced evidence record through the kernel ``EvidenceStore`` (which recomputes
the payload hash), re-checks the snapshot id and the report's own content hash, so a
report edited afterwards, or evidence that is gone, fails verification.
"""

from __future__ import annotations

import time
import uuid
from pathlib import Path
from typing import Any

from mini_data_agent.app import AppError, package_version
from mini_data_agent.app.session import AppSession
from mini_data_agent.contracts import canonical_hash
from mini_data_agent.evidence import EvidenceStore, redact
from mini_data_agent.pro import components
from mini_data_agent.pro.query import GovernedQuery
from mini_data_agent.pro.store import ProStore, body_hash

REPORT_SCHEMA = "mda.pro.report.1"
MODE_DETERMINISTIC = "deterministic (zero model calls)"
CERTIFICATION_NOTE = (
    "Not a certified business result. Only Trusted BI metrics that the semantic verifier certified carry certified:true."
)


def new_run_id() -> str:
    return time.strftime("%Y%m%dT%H%M%S", time.gmtime()) + "-" + uuid.uuid4().hex[:8]


def adapter_versions(*keys: str) -> dict[str, dict[str, Any]]:
    info: dict[str, dict[str, Any]] = {}
    for key in keys:
        probed = components.probe(key)
        info[key] = {"version": probed.get("version"), "license": probed.get("license"), "importable": probed.get("importable")}
    return info


def new_report(app: str, session: AppSession, *, run_id: str, title: str) -> dict[str, Any]:
    return {
        "schema": REPORT_SCHEMA,
        "app": app,
        "title": title,
        "run_id": run_id,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "mda_version": package_version(),
        "scope_id": session.config.scope_id,
        "snapshot_id": session.snapshot_id,
        "mode": MODE_DETERMINISTIC,
        "model": {"calls": 0, "label": "none"},
        "certified": False,
        "certification_note": CERTIFICATION_NOTE,
    }


def attach_query_trail(report: dict[str, Any], query: GovernedQuery, extra_evidence: list[str] | None = None) -> None:
    evidence = query.evidence_ids()
    for item in extra_evidence or []:
        if item not in evidence:
            evidence.append(item)
    report["evidence"] = {
        "task_ids": query.task_ids(),
        "evidence_ids": evidence,
        "statements": [item.as_ref() for item in query.outcomes],
        "ledger": query.ledger(),
    }
    report["deadline"] = query.deadline.as_dict()


def finalize(session: AppSession, report: dict[str, Any], *, persist: bool = True, name: str | None = None) -> dict[str, Any]:
    """Re-check the snapshot, add the integrity block, redact and (optionally) store the report."""

    from mini_data_agent.mcp_adapter.config import current_pin_problem

    problem = current_pin_problem(session.config)
    report["integrity"] = {
        "snapshot_unchanged": problem is None,
        "binding_problem": problem,
        "snapshot_id": session.snapshot_id,
    }
    if problem is not None and report.get("status") == "completed":
        report["status"] = "run_error"
        report.setdefault("limitations", []).append(f"binding_changed: {problem}")
    if "parameters" in report and "parameters_hash" not in report:
        subject = report.get("analysis") or report.get("ruleset") or (report.get("original") or {}).get("sql")
        report["parameters_hash"] = canonical_hash({"parameters": report["parameters"], "subject": subject})
    cleaned = redact(report)
    if persist:
        store = ProStore(session.root)
        stored = store.write("reports", name or f"{report['app']}-{report['run_id']}", cleaned)
        stored["report_name"] = name or f"{report['app']}-{report['run_id']}"
        return stored
    cleaned["content_hash"] = canonical_hash(cleaned)
    return cleaned


def verify_report(workspace: str | Path, name: str) -> dict[str, Any]:
    """Independent re-check of a stored report. Returns a structured verdict."""

    from mini_data_agent.app.workspace import check_workspace

    root = check_workspace(workspace)
    store = ProStore(root)
    problems: list[str] = []
    try:
        document = store.read("reports", name)
    except AppError as exc:
        return {"report": name, "verified": False, "problems": [f"{exc.code}"], "evidence_checked": 0}
    if document.get("content_hash") != body_hash(document):
        problems.append("report content hash mismatch")
    evidence = document.get("evidence") or {}
    ids = [item for item in evidence.get("evidence_ids", []) if isinstance(item, str)]
    snapshot = document.get("snapshot_id")
    checked = 0
    try:
        evidence_store = EvidenceStore(root)
    except Exception:  # noqa: BLE001
        evidence_store = None
        if ids:
            problems.append("evidence store unreadable")
    for evidence_id in ids if evidence_store is not None else []:
        try:
            record, _payload = evidence_store.read(evidence_id)
        except Exception as exc:  # noqa: BLE001 - any failure is a verification failure
            problems.append(f"{evidence_id}: {getattr(exc, 'safe_message', 'unreadable')}")
            continue
        checked += 1
        if record.snapshot_id != snapshot:
            problems.append(f"{evidence_id}: snapshot mismatch")
    from mini_data_agent.app.workspace import summarize

    if summarize(root).snapshot_id != snapshot:
        problems.append("workspace snapshot differs from the report snapshot")
    return {
        "report": name,
        "app": document.get("app"),
        "status": document.get("status"),
        "verified": not problems,
        "problems": problems,
        "evidence_checked": checked,
        "snapshot_id": snapshot,
    }
