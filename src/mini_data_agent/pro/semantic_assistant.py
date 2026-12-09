"""Semantic Assistant (MDA-02 E).

Two ways to make a semantic draft, one way to make a definition:

* ``propose``: entities, measures, filters, relationships and metrics suggested from what the
  workspace shows (exploration facts and a short business description);
* ``from_metricflow``: a MetricFlow-style YAML mapped through ``mf_import``;
* ``approve``: the operator's explicit act. It binds the draft hash, the scope, the snapshot
  and the version, refuses to overwrite an installed confirmed document unless the operator
  names its hash, and installs through the existing ``install_semantic`` (the kernel validator
  is the only judge).

A draft is never loadable by the kernel: it is a wrapper object in the private store, and the
proposal text is untrusted. Nothing here calls ``install_semantic`` except ``approve``.
"""

from __future__ import annotations

import re
import time
from typing import Any

from mini_data_agent.app import AppError
from mini_data_agent.app.deadline import Deadline, DeadlineExpired
from mini_data_agent.app.isolated import IsolatedError, IsolatedWorker
from mini_data_agent.app.analysis import explore
from mini_data_agent.app.session import AppSession
from mini_data_agent.app.workspace import SEMANTIC_FILENAME, install_semantic, summarize
from mini_data_agent.contracts import canonical_hash, parse_json_strict
from mini_data_agent.fixtures import load_sealed_workspace
from mini_data_agent.pro import components
from mini_data_agent.pro.mf_import import finish_import
from mini_data_agent.pro.query import GovernedQuery, Statement
from mini_data_agent.pro.quality import load_scope
from mini_data_agent.pro.report import new_run_id
from mini_data_agent.pro.rules import q, table
from mini_data_agent.pro.store import ProStore
from mini_data_agent.semantic_model import SemanticError, seal_semantic_document, type_family, validate_model

DRAFT_KIND = "semantic_draft"
_WORD = re.compile(r"[a-z0-9]+")
_MEASURE_HINT = re.compile(r"(amount|cents|cost|fee|price|total|revenue|value|spend)", re.IGNORECASE)
_STATUS_HINT = re.compile(r"(status|state|stage|kind|type)$", re.IGNORECASE)
_STOP = {"the", "of", "a", "an", "in", "and", "total", "sum", "for", "by", "with", "per", "on"}


_SYNONYMS = {"revenue": {"amount", "total"}, "sales": {"amount", "total"}, "spend": {"amount", "cost"}, "income": {"amount"}, "refunded": {"refund"}, "refunds": {"refund"}}


def _tokens(text: str) -> set[str]:
    found = {t for t in _WORD.findall(text.lower()) if t not in _STOP and len(t) > 2}
    for word in list(found):
        found |= _SYNONYMS.get(word, set())
    return found


def _slug(text: str, default: str) -> str:
    value = re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")[:40]
    return value if value and value[0].isalpha() else default


def _draft_record(session: AppSession, *, origin: str, document: dict[str, Any], notes: dict[str, Any]) -> dict[str, Any]:
    draft_id = f"semantic-{new_run_id()}"
    return {
        "kind": DRAFT_KIND,
        "draft_id": draft_id,
        "origin": origin,
        "approved": False,
        "requires_operator_approval": True,
        "scope_id": session.config.scope_id,
        "snapshot_id": session.snapshot_id,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "draft_hash": canonical_hash(document),
        "document": document,
        **notes,
    }


def kernel_check(session: AppSession, document: dict[str, Any]) -> dict[str, Any]:
    try:
        validate_model(seal_semantic_document(document), load_scope(session))
        return {"valid": True}
    except SemanticError as exc:
        return {"valid": False, "code": exc.code}


# ------------------------------------------------------------------ propose from the workspace


def hint_payload(session: AppSession) -> tuple[dict[str, Any], dict[str, set[str]]]:
    """Authorized names and types only: what a model proposal round may see (no values, no rows)."""

    scope = load_scope(session)
    columns = {a.asset_id: {c.name for c in a.columns} for a in scope.assets}
    payload = {"assets": [{"asset": a.asset_id, "columns": [{"name": c.name, "type": c.type_name} for c in a.columns]} for a in scope.assets][:8]}
    return payload, columns


def propose(session: AppSession, description: str = "", *, semantic_id: str = "proposed_semantics", version: str = "1", store: bool = True, hints: Any = None, deadline: Deadline | None = None) -> dict[str, Any]:
    """Draft from observed structure. Zero model calls unless ``hints`` (model proposals, already validated) is given."""

    if len(description) > 500 or not description.isprintable():
        raise AppError("invalid_request", "description must be at most 500 printable characters")
    deadline = deadline or Deadline.for_session(session)
    try:
        report = explore(session, deadline)
    except DeadlineExpired as exc:
        raise AppError("deadline_exceeded", f"the operation deadline was reached at {exc.stage}; nothing was drafted") from exc
    scope = load_scope(session)
    wanted = _tokens(description)
    entities: list[dict[str, Any]] = []
    entity_of: dict[str, str] = {}
    key_of: dict[str, str] = {}
    proposals: list[dict[str, Any]] = []
    for asset in report.assets:
        key = next((c for c in asset.columns if any(f.startswith("unique_no_nulls") for f in c.flags) and re.search(r"(^id$|_id$)", c.name)), None)
        if key is None:
            proposals.append({"kind": "entity", "subject": asset.asset_id, "outcome": "skipped", "reason": "no unique, non-null id-like column was observed, so no key can be proposed", "evidence_ids": asset.evidence_ids[:2]})
            continue
        entity_id = asset.asset_id.split(".")[-1]
        entity_of[asset.asset_id] = entity_id
        key_of[asset.asset_id] = key.name
        entities.append({"entity_id": entity_id, "label": entity_id.replace("_", " ").capitalize(), "asset_id": asset.asset_id, "grain": f"one {entity_id.replace('_', ' ')} row, unverified", "key_columns": [key.name], "status": "confirmed", "evidence_refs": []})
        proposals.append({"kind": "entity", "subject": asset.asset_id, "key": key.name, "basis": "observed unique, non-null id-like column; unconfirmed", "evidence_ids": [key.evidence_id] if key.evidence_id else []})
    relationships: list[dict[str, Any]] = []
    for rel in report.relationships:
        if rel.left not in entity_of or rel.right not in entity_of:
            continue
        if rel.observed_cardinality not in ("one_to_many",) and rel.status != "observed_unconfirmed":
            continue
        rid = f"{entity_of[rel.left]}_{entity_of[rel.right]}"
        if key_of[rel.left] != rel.left_column:
            continue
        relationships.append({"relationship_id": rid, "left_entity": entity_of[rel.left], "right_entity": entity_of[rel.right], "left_key": rel.left_column, "right_key": rel.right_column, "cardinality": "one_to_many", "null_policy": "reject", "orphan_policy": "reject", "status": "confirmed", "evidence_refs": []})
        proposals.append({"kind": "relationship", "subject": rid, "observed_flags": rel.flags, "basis": f"observed counts: cardinality {rel.observed_cardinality}; orphans {rel.unmatched_child_keys}; the kernel rejects metrics while keys are null, duplicated or orphaned", "evidence_ids": [rel.evidence_id] if rel.evidence_id else []})
    # candidate filter values: low-cardinality text columns, read through governed aggregates
    query = GovernedQuery(session, statement_budget=40, deadline=deadline)
    members: dict[tuple[str, str], list[str]] = {}
    for asset in report.assets:
        for col in asset.columns:
            if type_family(col.type) == "text" and col.distinct is not None and 1 < col.distinct <= 8 and _STATUS_HINT.search(col.name):
                out = query.run_one(Statement(f"SELECT {q(col.name)} AS v, COUNT(*) AS n FROM {table(asset.asset_id)} GROUP BY {q(col.name)} ORDER BY n DESC, {q(col.name)} LIMIT 10", label=f"members:{asset.asset_id}.{col.name}"))
                if out.complete:
                    members[(asset.asset_id, col.name)] = [str(r["v"]) for r in out.records() if r["v"] is not None and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", str(r["v"]))]
    measures: list[dict[str, Any]] = []
    metrics: list[dict[str, Any]] = []
    for asset in report.assets:
        if asset.asset_id not in entity_of:
            continue
        entity_id = entity_of[asset.asset_id]
        for col in asset.columns:
            if type_family(col.type) != "integer" or col.name == key_of[asset.asset_id] or col.name.endswith("_id") or not _MEASURE_HINT.search(col.name):
                continue
            unit = "cents" if col.name.endswith("_cents") else "units"
            base_id = f"{entity_id}_{col.name}"
            measures.append({"measure_id": base_id, "entity_id": entity_id, "column": col.name, "unit": unit, "aggregation": "sum", "null_policy": "reject", "filters": [], "status": "confirmed"})
            overlap = wanted & _tokens(f"{entity_id} {col.name}")
            proposals.append({"kind": "measure", "subject": f"{entity_id}.{col.name}", "unit": unit, "basis": "integer column with an amount-like name; unit is a guess from the name", "matches_description": sorted(overlap), "evidence_ids": [col.evidence_id] if col.evidence_id else []})
            metrics.append(_metric(entity_id, base_id, f"{entity_id}_{col.name}_total", f"Total {col.name.replace('_', ' ')} of {entity_id.replace('_', ' ')}", version))
            for (asset_id, column), values in members.items():
                if asset_id != asset.asset_id:
                    continue
                for value in values:
                    if value.lower() in wanted:
                        fid = f"{base_id}__{_slug(value, 'v')}"
                        measures.append({"measure_id": fid, "entity_id": entity_id, "column": col.name, "unit": unit, "aggregation": "sum", "null_policy": "reject", "filters": [{"column": column, "op": "eq", "value": value}], "status": "confirmed"})
                        metrics.append(_metric(entity_id, fid, f"{_slug(value, 'v')}_{entity_id}_{col.name}_total", f"Total {col.name.replace('_', ' ')} of {value} {entity_id.replace('_', ' ')}", version))
                        proposals.append({"kind": "metric_filter", "subject": f"{column} = '{value}'", "basis": f"the description mentions '{value}', an observed member of {column}", "evidence_ids": []})
    if hints is not None:
        types = {(a.asset_id, c.name): c.type for a in report.assets for c in a.columns}
        for item in hints.items:
            entity_id = entity_of.get(item["asset"])
            if entity_id is None or type_family(types.get((item["asset"], item["column"]), "")) != "integer":
                proposals.append({"kind": "model_hint", "subject": f"{item['asset']}.{item['column']}", "outcome": "dropped", "reason": "not an integer column of an entity with a key", "origin": hints.label})
                continue
            unit = "cents" if item["column"].endswith("_cents") else "units"
            suffix = ""
            filters: list[dict[str, Any]] = []
            if item.get("filter"):
                suffix = "__" + _slug(item["filter"]["value"], "v")
                filters = [{"column": item["filter"]["column"], "op": "eq", "value": item["filter"]["value"]}]
            measure_id = f"{entity_id}_{item['column']}{suffix}"[:79]
            if any(m["measure_id"] == measure_id for m in measures):
                # The deterministic pass already drafted this measure. Keep its metric in the draft even when the
                # description ranking would drop it; the hint adds no new definition.
                proposals.append({"kind": "model_hint", "subject": measure_id, "outcome": "kept_existing", "basis": item.get("rationale") or "model suggestion", "origin": hints.label, "evidence_ids": []})
                continue
            measures.append({"measure_id": measure_id, "entity_id": entity_id, "column": item["column"], "unit": unit, "aggregation": "sum", "null_policy": "reject", "filters": filters, "status": "confirmed"})
            label = item.get("label") or f"{item['column'].replace('_', ' ')} of {entity_id}"
            metrics.append(_metric(entity_id, measure_id, f"{measure_id}_total"[:79], re.sub(r"[^A-Za-z0-9 _.,:/+-]", " ", label)[:100] or measure_id, version))
            proposals.append({"kind": "model_hint", "subject": measure_id, "outcome": "drafted", "basis": item.get("rationale") or "model suggestion", "origin": hints.label, "evidence_ids": []})
    document = {
        "schema_version": "p3.semantic.1",
        "semantic_id": _slug(semantic_id, "proposed_semantics"),
        "version": version,
        "scope_id": scope.scope_id,
        "entities": entities,
        "relationships": relationships,
        "measures": measures,
        "metrics": _rank(metrics, wanted) if hints is None else _dedupe_metrics(_rank(metrics, wanted) + [m for m in metrics if m["measure_refs"][0] in {i["subject"] for i in proposals if i.get("kind") == "model_hint" and i.get("outcome") in ("drafted", "kept_existing")}]),
        "provenance": {"authority": "operator"},
    }
    notes = {
        "proposals": proposals,
        "mode": "deterministic proposal from exploration facts (zero model calls)" if hints is None or hints.mode == "none" else f"deterministic proposal plus {hints.label}",
        "model": hints.as_dict() if hints is not None and hints.mode != "none" else {"calls": 0},
        "description": description,
        "kernel_validation": kernel_check(session, document) if entities and measures and metrics else {"valid": False, "code": "incomplete_draft"},
        "losses": [],
        "rejected": [],
        "limitations": [
            "Entities, keys, units and metrics are guesses from names and counts. Nothing is a business definition until the operator approves it.",
            "The kernel supports integer sums, one equality filter per measure, one-to-many relationships and snapshot scope.",
        ],
        "deadline": deadline.as_dict(),
        "partial": deadline.as_dict()["expired"],
        "exploration_evidence_verified": report.evidence_verified,
        "evidence_ids": report.evidence_ids + query.evidence_ids(),
    }
    record = _draft_record(session, origin="proposal", document=document, notes=notes)
    if store:
        ProStore(session.root).write("drafts", record["draft_id"], record)
    return record


def _metric(entity_id: str, measure_id: str, metric_id: str, label: str, version: str) -> dict[str, Any]:
    return {
        "metric_id": metric_id[:79],
        "version": version,
        "label": re.sub(r"[^A-Za-z0-9 _.,:/+-]", " ", label)[:100].strip() or metric_id,
        "definition": re.sub(r"[^A-Za-z0-9 _.,:/+-]", " ", f"{label}, proposed by the assistant and unconfirmed")[:200].strip(),
        "base_entity": entity_id,
        "measure_refs": [measure_id],
        "operation": "sum",
        "relationship_ref": None,
        "time_scope": "snapshot",
        "status": "confirmed",
        "provenance": {"authority": "operator"},
    }


def _dedupe_metrics(metrics: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[str] = set()
    out = []
    for m in metrics:
        if m["metric_id"] not in seen:
            seen.add(m["metric_id"])
            out.append(m)
    return out


def _rank(metrics: list[dict[str, Any]], wanted: set[str]) -> list[dict[str, Any]]:
    if not wanted:
        return metrics
    scored = sorted(metrics, key=lambda m: -len(wanted & _tokens(m["metric_id"] + " " + m["label"])))
    best = len(wanted & _tokens(scored[0]["metric_id"] + " " + scored[0]["label"])) if scored else 0
    return [m for m in scored if len(wanted & _tokens(m["metric_id"] + " " + m["label"])) == best] if best else scored[:3]


# ------------------------------------------------------------------ MetricFlow import


def from_metricflow(session: AppSession, text: str, *, semantic_id: str, version: str = "1", asset_map: dict[str, str] | None = None, key_overrides: dict[str, str] | None = None, store: bool = True, deadline: Deadline | None = None) -> dict[str, Any]:
    deadline = deadline or Deadline.for_session(session)
    scope = load_scope(session)
    _db, manifest, policy_doc = load_sealed_workspace(session.root)
    try:
        components.require("metricflow")  # a missing component is reported here, before any child is started
    except components.ComponentMissing as exc:
        raise AppError("component_missing", f"{exc.component} is not installed ({exc.hint})") from exc
    try:
        # The MetricFlow parser cannot be interrupted in-process: it runs in the isolated child, which is killed at the deadline.
        with IsolatedWorker(deadline, "metricflow_parse") as worker:
            raw = worker.call(
                "metricflow_import",
                {"text": text, "policy": policy_doc, "scope_id": str(manifest["scope_id"]), "semantic_id": semantic_id, "version": version, "asset_map": asset_map, "key_overrides": key_overrides},
            )
        deadline.check("metricflow_import")  # a result is not accepted after the absolute deadline
        result = finish_import(raw, scope)
    except DeadlineExpired as exc:
        raise AppError("deadline_exceeded", f"the operation deadline was reached at {exc.stage}; nothing was drafted") from exc
    except IsolatedError as exc:
        if exc.code == "component_missing":
            raise AppError("component_missing", f"{exc.details.get('component', 'metricflow')} is not installed ({exc.details.get('hint', 'pip install mini-data-agent[professional]')})") from exc
        if exc.code == "import_refused":
            details = exc.details.get("details") or []
            raise AppError(str(exc.details.get("import_code") or "import_refused"), str(exc.details.get("message") or "the configuration was refused") + ("; " + "; ".join(details) if details else "")) from exc
        raise AppError("import_unavailable", f"the isolated import could not run ({exc.code}); nothing was drafted") from exc
    notes = {
        "mapped": result["mapped"],
        "losses": result["losses"],
        "rejected": result["rejected"],
        "engine": result["engine"],
        "deadline": deadline.as_dict(),
        "partial": deadline.as_dict()["expired"],
        "support_matrix": result["support_matrix"],
        "kernel_validation": result["kernel_validation"],
        "mode": "MetricFlow-style configuration import (offline parser and validator; no query engine)",
        "limitations": ["Mapped from a restricted subset. Anything in 'rejected' or 'losses' is not part of the draft.", "MetricFlow's engine was not run; only its configuration parser and validator were."],
    }
    record = _draft_record(session, origin="metricflow_import", document=result["document"], notes=notes)
    if store:
        ProStore(session.root).write("drafts", record["draft_id"], record)
    return record


# ------------------------------------------------------------------ operator-defined native metric


def with_native_difference(document: dict[str, Any], *, metric_id: str, source_metric: str, label: str, definition: str, parent_metric: str, child_metric: str) -> dict[str, Any]:
    """A copy of an installed semantic document plus one operator-defined native ``difference`` metric.

    This is not an import and not an approval. It builds the document that the trusted operator then installs through
    the existing native entry (``install_semantic`` / ``mda semantic install``); the kernel validator judges it there.
    The new metric needs its own identity: it must not reuse the name of a rejected MetricFlow metric, because its
    meaning (kernel parent-grain subtraction) differs from the source expression.
    """

    if metric_id == source_metric:
        raise AppError("semantic_name_taken", f"the native metric must not take the name of the rejected source metric {source_metric}: it has a different meaning")
    by_id = {m["metric_id"]: m for m in document["metrics"]}
    if metric_id in by_id:
        raise AppError("semantic_name_taken", f"the metric id {metric_id} already exists; a native metric needs its own identity")
    if parent_metric not in by_id or child_metric not in by_id:
        raise AppError("semantic_input_missing", "the parent and child metrics must both be installed simple metrics")
    parent, child = by_id[parent_metric], by_id[child_metric]
    relation = next((r for r in document["relationships"] if r["left_entity"] == parent["base_entity"] and r["right_entity"] == child["base_entity"]), None)
    if relation is None:
        raise AppError("semantic_relationship_missing", "no relationship links the parent entity to the child entity")
    out = {k: v for k, v in document.items() if k != "canonical_hash"}
    out["metrics"] = list(document["metrics"]) + [
        {
            "metric_id": metric_id,
            "version": parent["version"],
            "label": label,
            "definition": definition,
            "base_entity": parent["base_entity"],
            "measure_refs": [parent["measure_refs"][0], child["measure_refs"][0]],
            "operation": "difference",
            "relationship_ref": relation["relationship_id"],
            "time_scope": "snapshot",
            "status": "confirmed",
            "provenance": {"authority": "operator"},
        }
    ]
    return out


# ------------------------------------------------------------------ approval (operator only)


def approve(session: AppSession, draft_id: str, *, draft_hash: str, version: str, replace_hash: str | None = None) -> dict[str, Any]:
    """Install a draft as the confirmed semantic document. Raises ``AppError`` on any mismatch."""

    store = ProStore(session.root)
    draft = store.read("drafts", draft_id)
    if draft.get("kind") != DRAFT_KIND:
        raise AppError("draft_invalid", "stored object is not a semantic draft")
    if draft.get("draft_hash") != draft_hash or canonical_hash(draft["document"]) != draft_hash:
        raise AppError("draft_hash_mismatch", "the draft hash does not match: the draft changed or the wrong hash was given")
    document = draft["document"]
    if document.get("version") != version:
        raise AppError("draft_version_mismatch", "the version given does not match the draft document version")
    if draft.get("scope_id") != session.config.scope_id or document.get("scope_id") != session.config.scope_id:
        raise AppError("scope_mismatch", "the draft belongs to a different scope")
    if draft.get("snapshot_id") != session.snapshot_id:
        raise AppError("snapshot_mismatch", "the workspace snapshot changed since the draft was made; create a new draft")
    check = kernel_check(session, document)
    if not check["valid"]:
        raise AppError("semantic_rejected", f"the kernel validator rejects this draft ({check['code']})")
    existing = session.root / SEMANTIC_FILENAME
    replacing = existing.exists()
    if replacing:
        try:
            current = parse_json_strict(existing.read_text(encoding="utf-8")).get("canonical_hash")
        except Exception:  # noqa: BLE001
            current = None
        if replace_hash is None or replace_hash != current:
            raise AppError("semantic_exists", "a confirmed semantic document is installed; to replace it pass its canonical hash explicitly (--replace-hash)")
    installed = install_semantic(session.root, document, replace=replacing)
    if installed["canonical_hash"] != canonical_hash({k: v for k, v in seal_semantic_document(document).items() if k != "canonical_hash"}):
        raise AppError("install_mismatch", "the installed document hash differs from the approved draft")
    record = {
        "kind": "semantic_approval",
        "draft_id": draft_id,
        "draft_hash": draft_hash,
        "version": version,
        "scope_id": session.config.scope_id,
        "snapshot_id": session.snapshot_id,
        "installed_canonical_hash": installed["canonical_hash"],
        "approved_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "approved_by": "operator via mda semantic approve",
        "replaced_hash": replace_hash if replacing else None,
        "rejected_elements": [str(r.get("element")) for r in (draft.get("rejected") or []) if isinstance(r, dict)],
    }
    store.write("approvals", f"approval-{draft_id}", record, replace=True)
    return {**installed, "approval": f"approval-{draft_id}", "replaced": replacing}


def list_drafts(workspace: Any) -> list[dict[str, Any]]:
    root = summarize(workspace).root
    store = ProStore(root)
    out = []
    for name in store.names("drafts"):
        try:
            d = store.read("drafts", name)
        except AppError:
            out.append({"draft_id": name, "problem": "unreadable or tampered"})
            continue
        out.append({"draft_id": d.get("draft_id"), "origin": d.get("origin"), "draft_hash": d.get("draft_hash"), "snapshot_id": d.get("snapshot_id"), "kernel_valid": (d.get("kernel_validation") or {}).get("valid"), "approved": store.exists("approvals", f"approval-{name}")})
    return out
