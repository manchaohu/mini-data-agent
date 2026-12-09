"""Rule drafts for the Data Quality Agent (MDA-02 B).

A draft is a list of *proposed* rules with their basis (observed profile facts, a phrase of the
business description, or a model suggestion). Nothing here runs: the operator reviews the draft,
edits it if needed and ``confirm`` turns the chosen rules into a confirmed rule set. A draft
carries ``status: draft`` and the quality runner refuses it.
"""

from __future__ import annotations

import re
import time
from typing import Any

from mini_data_agent.app import AppError
from mini_data_agent.app.analysis import explore
from mini_data_agent.app.deadline import Deadline, DeadlineExpired
from mini_data_agent.app.session import AppSession
from mini_data_agent.contracts import canonical_hash
from mini_data_agent.pro.model import Proposals
from mini_data_agent.pro.query import GovernedQuery, Statement
from mini_data_agent.pro.quality import load_scope, ruleset_from_document
from mini_data_agent.pro.report import new_run_id
from mini_data_agent.pro.rules import SCHEMA, RuleError, family, q, table, validate_rule_dict
from mini_data_agent.pro.store import ProStore

DRAFT_KIND = "quality_draft"
_NONNEG = re.compile(r"(amount|price|cents|cost|fee|quantity|qty|count|total)", re.IGNORECASE)
_START = re.compile(r"(order|created|opened|start|begin|placed|ship(ped)?_on|signup)", re.IGNORECASE)
_END = re.compile(r"(ship|deliver|closed|end|finish|complete|refund)", re.IGNORECASE)


def _rule_id(prefix: str, *parts: str) -> str:
    return re.sub(r"[^A-Za-z0-9_]+", "_", "_".join((prefix, *parts))).strip("_")[:60]


def draft_rules(session: AppSession, description: str = "", *, proposals: Proposals | None = None, store: bool = True, deadline: Deadline | None = None) -> dict[str, Any]:
    if len(description) > 600 or not description.isprintable():
        raise AppError("invalid_request", "description must be at most 600 printable characters")
    scope = load_scope(session)
    deadline = deadline or Deadline.for_session(session)
    try:
        report = explore(session, deadline)
    except DeadlineExpired as exc:
        raise AppError("deadline_exceeded", f"the operation deadline was reached at {exc.stage}; nothing was drafted") from exc
    query = GovernedQuery(session, statement_budget=40, deadline=deadline)
    candidates: list[dict[str, Any]] = []

    def add(rule: dict[str, Any], origin: str, basis: str, evidence: list[str] | None = None, confidence: str = "heuristic") -> None:
        try:
            normalized = validate_rule_dict(rule, scope)
        except RuleError as exc:
            candidates.append({"origin": origin, "basis": basis, "rejected_by_validator": exc.code, "rule": None})
            return
        if any(c.get("rule") and c["rule"]["rule_id"] == normalized["rule_id"] for c in candidates):
            return
        candidates.append({"origin": origin, "basis": basis, "evidence_ids": evidence or [], "confidence": confidence, "rule": normalized, "approved": False})

    by_name: dict[str, list[str]] = {}
    for asset in report.assets:
        for col in asset.columns:
            by_name.setdefault(col.name, []).append(asset.asset_id)
    for asset in report.assets:
        short = asset.asset_id.split(".")[-1]
        date_cols = [c.name for c in asset.columns if family(c.type) in ("date", "timestamp")]
        for col in asset.columns:
            idlike = bool(re.search(r"(^id$|_id$)", col.name))
            flags = " ".join(col.flags)
            ev = [col.evidence_id] if col.evidence_id else []
            if idlike and ("unique_no_nulls" in flags or "key_like_name_has_duplicate_values" in flags) and col.name.split("_")[0] in short + "_":
                add({"rule_id": _rule_id("pk", short, col.name), "type": "unique", "asset": asset.asset_id, "columns": [col.name], "description": f"{col.name} should identify one {short} row"}, "profile", f"{col.name} looks like the key of {short} ({'unique so far' if 'unique_no_nulls' in flags else 'duplicate values observed'})", ev)
            if idlike and ("has_nulls" in flags or "unique_no_nulls" in flags or col.nulls == 0):
                add({"rule_id": _rule_id("nn", short, col.name), "type": "not_null", "asset": asset.asset_id, "column": col.name}, "profile", f"{col.name} is an id-like column ({'nulls observed: ' + str(col.nulls) if col.nulls else 'no nulls observed'}); ids are normally present", ev)
            if family(col.type) == "integer" and _NONNEG.search(col.name) and not idlike:
                add({"rule_id": _rule_id("nonneg", short, col.name), "type": "range", "asset": asset.asset_id, "column": col.name, "min": 0}, "profile", f"{col.name} is a quantity or money amount; a negative value is unusual (assumption, confirm)", ev, "low")
        if len(date_cols) >= 2:
            starts = [c for c in date_cols if _START.search(c)]
            ends = [c for c in date_cols if _END.search(c) and c not in starts]
            for s in starts[:1]:
                for e in ends[:1]:
                    add({"rule_id": _rule_id("order", short, e, s), "type": "cross_field", "asset": asset.asset_id, "left": e, "op": ">=", "right": s}, "profile", f"{e} normally is not earlier than {s} (name pattern, confirm)", [], "low")
        for col in asset.columns:
            if family(col.type) == "text" and col.distinct and 2 <= col.distinct <= 12 and not re.search(r"(name|note|reason|desc)", col.name):
                out = query.run_one(Statement(f"SELECT {q(col.name)} AS v, COUNT(*) AS n FROM {table(asset.asset_id)} GROUP BY {q(col.name)} ORDER BY n DESC, {q(col.name)} LIMIT 20", label=f"members:{asset.asset_id}.{col.name}"))
                if out.complete and out.rows:
                    total = sum(int(r["n"]) for r in out.records())
                    common = [str(r["v"]) for r in out.records() if r["v"] is not None and int(r["n"]) * 1000 >= total and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 _.:/@+-]{0,63}", str(r["v"]))]
                    rare = [str(r["v"]) for r in out.records() if r["v"] is not None and int(r["n"]) * 1000 < total]
                    if common and len(common) >= 2 and (rare or col.distinct <= 6):
                        add({"rule_id": _rule_id("values", short, col.name), "type": "value_set", "asset": asset.asset_id, "column": col.name, "values": common}, "profile", f"{col.name} has {len(common)} common members" + (f"; {len(rare)} member(s) below 0.1% of rows are left out as suspicious: {', '.join(rare)[:80]}" if rare else ""), out.evidence_id and [out.evidence_id] or [], "low")
    for rel in report.relationships:
        if rel.status in ("observed_unconfirmed", "unavailable") or rel.counts:
            add({"rule_id": _rule_id("ref", rel.right.split(".")[-1], rel.right_column), "type": "referential", "asset": rel.right, "column": rel.right_column, "ref_asset": rel.left, "ref_column": rel.left_column}, "profile", f"{rel.right}.{rel.right_column} matches the key {rel.left}.{rel.left_column} (flags: {', '.join(rel.flags) or 'none'})", [rel.evidence_id] if rel.evidence_id else [])
    for rule in _from_description(description, report, scope):
        add(rule["rule"], "description", rule["basis"], [], "stated")
    if proposals is not None:
        for item in proposals.items:
            add(item["rule"], f"model:{proposals.label}", item.get("rationale") or "proposed by the model", [], "model")
    kept = [c for c in candidates if c.get("rule")]
    draft_id = f"quality-{new_run_id()}"
    record = {
        "kind": DRAFT_KIND,
        "draft_id": draft_id,
        "status": "draft",
        "approved": False,
        "requires_operator_confirmation": True,
        "scope_id": scope.scope_id,
        "snapshot_id": session.snapshot_id,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "description": description,
        "mode": "deterministic draft from exploration facts and the description" + (f" plus {proposals.label}" if proposals and proposals.mode != "none" else " (zero model calls)"),
        "model": proposals.as_dict() if proposals is not None and proposals.mode != "none" else {"calls": 0},
        "candidates": candidates,
        "rules": [c["rule"] for c in kept],
        "draft_hash": canonical_hash([c["rule"] for c in kept]),
        "evidence_ids": list(dict.fromkeys(report.evidence_ids + query.evidence_ids())),
        "deadline": deadline.as_dict(),
        "partial": deadline.as_dict()["expired"],
        "limitations": ["Every rule is a proposal. Parameters, tolerances and severities are the operator's to set. Observed values do not define what is correct."],
    }
    if store:
        ProStore(session.root).write("drafts", draft_id, record)
    return record


def _from_description(description: str, report: Any, scope: Any) -> list[dict[str, Any]]:
    text = description.lower()
    out: list[dict[str, Any]] = []
    columns: dict[str, list[str]] = {}
    for asset in report.assets:
        for col in asset.columns:
            columns.setdefault(col.name, []).append(asset.asset_id)

    def locate(name: str) -> str | None:
        found = columns.get(name)
        return found[0] if found and len(found) == 1 else (found[0] if found else None)

    for name in sorted(columns, key=len, reverse=True):
        asset = locate(name)
        if asset is None or name not in text:
            continue
        esc = re.escape(name)
        if re.search(rf"{esc}[^.;]*\b(unique|distinct|primary key)\b|\b(unique|primary key)\b[^.;]*{esc}", text):
            out.append({"basis": f"description: {name} must be unique", "rule": {"rule_id": _rule_id("stated_unique", name), "type": "unique", "asset": asset, "columns": [name]}})
        if re.search(rf"{esc}[^.;]*\b(required|not null|not empty|present|must exist|never missing)\b", text):
            out.append({"basis": f"description: {name} is required", "rule": {"rule_id": _rule_id("stated_required", name), "type": "not_null", "asset": asset, "column": name}})
        m = re.search(rf"{esc}\s*(?:is|must be|should be)?\s*(?:between|from)\s*(-?\d+)\s*(?:and|to)\s*(-?\d+)", text)
        if m:
            out.append({"basis": f"description: {name} between {m.group(1)} and {m.group(2)}", "rule": {"rule_id": _rule_id("stated_range", name), "type": "range", "asset": asset, "column": name, "min": int(m.group(1)), "max": int(m.group(2))}})
        m = re.search(rf"{esc}\s*(?:is|must be|should be)?\s*(?:at least|>=|not (?:below|less than))\s*(-?\d+)", text)
        if m:
            out.append({"basis": f"description: {name} at least {m.group(1)}", "rule": {"rule_id": _rule_id("stated_min", name), "type": "range", "asset": asset, "column": name, "min": int(m.group(1))}})
        m = re.search(rf"{esc}\s*(?:is|must be|should be)?\s*(?:one of|in)\s*[(\[]?\s*([a-z0-9_ ,'\"-]+?)\s*[)\].;]?(?:$|\.|;)", text)
        if m:
            values = [v.strip(" '\"") for v in m.group(1).split(",") if v.strip(" '\"")]
            if 1 <= len(values) <= 20:
                out.append({"basis": f"description: {name} one of {', '.join(values)}", "rule": {"rule_id": _rule_id("stated_values", name), "type": "value_set", "asset": asset, "column": name, "values": values}})
    m = re.search(r"([a-z_]+)\s+(?:is\s+)?(?:on or )?after\s+([a-z_]+)", text)
    if m and m.group(1) in columns and m.group(2) in columns and locate(m.group(1)) == locate(m.group(2)):
        out.append({"basis": f"description: {m.group(1)} after {m.group(2)}", "rule": {"rule_id": _rule_id("stated_order", m.group(1), m.group(2)), "type": "cross_field", "asset": locate(m.group(1)), "left": m.group(1), "op": ">=", "right": m.group(2)}})
    for m in re.finditer(r"([a-z_]+)\.([a-z_]+)\s+(?:must )?(?:exist|exists|match(?:es)?|refer(?:s)? to)\s+(?:in\s+)?([a-z_]+)\.([a-z_]+)", text):
        child_asset = next((a for a in columns.get(m.group(2), []) if a.endswith("." + m.group(1))), None)
        parent_asset = next((a for a in columns.get(m.group(4), []) if a.endswith("." + m.group(3))), None)
        if child_asset and parent_asset:
            out.append({"basis": f"description: {m.group(1)}.{m.group(2)} exists in {m.group(3)}.{m.group(4)}", "rule": {"rule_id": _rule_id("stated_ref", m.group(1), m.group(2)), "type": "referential", "asset": child_asset, "column": m.group(2), "ref_asset": parent_asset, "ref_column": m.group(4)}})
    return out


def confirm(session: AppSession, draft_id: str, *, accept: list[str] | None, ruleset_id: str, version: str, tolerances: dict[str, int] | None = None) -> dict[str, Any]:
    """The operator's act: turn selected draft rules into a confirmed rule set in the store."""

    store = ProStore(session.root)
    draft = store.read("drafts", draft_id)
    if draft.get("kind") != DRAFT_KIND:
        raise AppError("draft_invalid", "stored object is not a quality draft")
    if draft.get("snapshot_id") != session.snapshot_id or draft.get("scope_id") != session.config.scope_id:
        raise AppError("snapshot_mismatch", "the workspace changed since the draft was made; create a new draft")
    chosen = [r for r in draft["rules"] if accept is None or r["rule_id"] in accept]
    if accept is not None and {r["rule_id"] for r in chosen} != set(accept):
        raise AppError("unknown_rule", "an accepted rule id is not in the draft")
    if not chosen:
        raise AppError("no_rules", "no rule was accepted")
    rules = []
    for rule in chosen:
        item = dict(rule)
        if tolerances and rule["rule_id"] in tolerances:
            item["max_failed_rows"] = tolerances[rule["rule_id"]]
        rules.append(item)
    document = {"schema": SCHEMA, "ruleset_id": ruleset_id, "version": version, "scope_id": session.config.scope_id, "status": "confirmed", "provenance": {"authority": "operator"}, "rules": rules}
    return confirm_document(session, document, source_draft=draft_id)


def confirm_document(session: AppSession, document: dict[str, Any], *, source_draft: str | None = None, replace: bool = False) -> dict[str, Any]:
    document = {**document, **({"source_draft": source_draft} if source_draft else {})}
    ruleset = ruleset_from_document(session, document)
    name = f"{ruleset.ruleset_id}-v{ruleset.version}"
    stored = ProStore(session.root).write("rules", name, document, replace=replace)
    return {"name": name, "ruleset_id": ruleset.ruleset_id, "version": ruleset.version, "rules": len(ruleset.rules), "content_hash": stored["content_hash"], "ruleset_hash": ruleset.ruleset_hash}
