"""Independent check of structured claims against stored evidence.

Accepted claim text is rendered from the stored value and the selector.
Model prose is kept as an unverified suggestion. A truncated, foreign,
tampered, or mismatched selector cannot complete the task. This module
does not know gold answers or metric semantics.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from mini_data_agent.acceptance import claim_fulfills, coverage_satisfied
from mini_data_agent.actions import ClaimSpec
from mini_data_agent.contracts import Claim, canonical_dumps, normalize
from mini_data_agent.evidence import redact_text
from mini_data_agent.fixtures import FixtureError
from mini_data_agent.semantic_verify import (
    verify_candidate_finish,
    verify_metric_finish,
    verify_profile_compact,
)


@dataclass(frozen=True)
class Verification:
    status: str
    claims: tuple[Claim, ...]
    limitations: tuple[str, ...]


def verify_finish(
    *,
    store: Any,
    task_id: str,
    snapshot_id: str,
    known_call_ids: set[str],
    acceptance: dict[str, Any],
    claims: tuple[ClaimSpec, ...],
    model_limitations: tuple[str, ...],
    truncated_evidence_ids: set[str],
    policy_denial: bool,
    catalog_evidence_ids: tuple[str, ...] = (),
    visible_evidence_ids: set[str] | None = None,
    profile_evidence_ids: tuple[str, ...] = (),
    proposals: tuple[dict[str, Any], ...] = (),
    metric_evidence_id: str | None = None,
    semantic_model: Any = None,
    semantic_binding: Any = None,
) -> Verification:
    kind = acceptance.get("kind")
    if kind == "metric":
        status, metric_claims, metric_limits = verify_metric_finish(
            store=store,
            task_id=task_id,
            snapshot_id=snapshot_id,
            known_call_ids=known_call_ids,
            acceptance=acceptance,
            claims=claims,
            model_limitations=model_limitations,
            truncated_evidence_ids=truncated_evidence_ids,
            policy_denial=policy_denial,
            metric_evidence_id=metric_evidence_id,
            proposals=proposals,
            profile_evidence_ids=profile_evidence_ids,
            catalog_evidence_ids=catalog_evidence_ids,
            visible_evidence_ids=visible_evidence_ids,
            semantic_model=semantic_model,
            semantic_binding=semantic_binding,
        )
        return Verification(status, metric_claims, metric_limits)
    if kind == "candidate":
        status, candidate_claims, candidate_limits = verify_candidate_finish(
            store=store,
            task_id=task_id,
            snapshot_id=snapshot_id,
            known_call_ids=known_call_ids,
            acceptance=acceptance,
            model_limitations=model_limitations,
            truncated_evidence_ids=truncated_evidence_ids,
            policy_denial=policy_denial,
            proposals=proposals,
            metric_evidence_id=metric_evidence_id,
            catalog_evidence_ids=catalog_evidence_ids,
            visible_evidence_ids=visible_evidence_ids,
        )
        return Verification(status, candidate_claims, candidate_limits)
    if kind == "profile" and acceptance.get("delivery") == "compact":
        status, profile_claims, profile_limits = verify_profile_compact(
            store=store,
            task_id=task_id,
            snapshot_id=snapshot_id,
            known_call_ids=known_call_ids,
            acceptance=acceptance,
            claims=claims,
            model_limitations=model_limitations,
            truncated_evidence_ids=truncated_evidence_ids,
            policy_denial=policy_denial,
            profile_evidence_ids=profile_evidence_ids,
            catalog_evidence_ids=catalog_evidence_ids,
            visible_evidence_ids=visible_evidence_ids,
        )
        return Verification(status, profile_claims, profile_limits)
    limitations = [_label_model(item) for item in model_limitations]
    accepted: list[Claim] = []
    failures: list[str] = []
    kinds: list[str] = []
    statements: list[str] = []
    catalog_records: list[tuple[Any, dict[str, Any]]] = []
    if catalog_evidence_ids:
        if acceptance.get("kind") != "discover":
            failures.append("catalog references are only a discovery finish")
        else:
            expanded, catalog_failures = _expand_catalog(
                store=store,
                task_id=task_id,
                snapshot_id=snapshot_id,
                known_call_ids=known_call_ids,
                evidence_ids=catalog_evidence_ids,
                truncated_evidence_ids=truncated_evidence_ids,
                visible_evidence_ids=visible_evidence_ids,
            )
            failures.extend(catalog_failures)
            for rendered, statement, record, payload in expanded:
                accepted.append(rendered)
                kinds.append("registry_field")
                statements.append(statement)
                catalog_records.append((record, payload))
    for claim in claims:
        if claim.note:
            limitations.append("unverified suggestion: " + redact_text(claim.note))
        ok, reason, rendered, statement = _check_one(
            store=store,
            task_id=task_id,
            snapshot_id=snapshot_id,
            known_call_ids=known_call_ids,
            claim=claim,
            truncated_evidence_ids=truncated_evidence_ids,
            acceptance=acceptance,
        )
        if ok and rendered is not None and statement is not None:
            accepted.append(rendered)
            kinds.append(claim.kind)
            statements.append(statement)
        else:
            failures.append(reason)
    limitations.extend(failures)
    if failures or not accepted:
        status = "rejected" if policy_denial and not accepted else "needs_verification"
        if policy_denial and not accepted:
            limitations.append("policy denial was not corrected")
        return Verification(status, (), tuple(_unique(limitations)))
    if acceptance.get("kind") == "discover" and not _discovery_covers_listed_assets(catalog_records or _records_for_claims(store, accepted)):
        limitations.append("discovery coverage is incomplete")
        return Verification("needs_verification", (), tuple(_unique(limitations)))
    if not coverage_satisfied(acceptance, statements, kinds):
        limitations.append("required observations for the task acceptance were not all present")
        return Verification("needs_verification", (), tuple(_unique(limitations)))
    if "cell_value" in kinds:
        limitations.append(
            "The claim restates one observed cell. It is not a certified business metric."
        )
    if "profile_field" in kinds:
        limitations.append(
            "Distinct counts are candidate keys only and are not confirmed keys."
        )
    if "registry_field" in kinds:
        limitations.append(
            "Registry fields describe the trusted scope. They are not a confirmed semantic model."
        )
    return Verification("completed", tuple(accepted), tuple(_unique(limitations)))


def _expand_catalog(
    *,
    store: Any,
    task_id: str,
    snapshot_id: str,
    known_call_ids: set[str],
    evidence_ids: tuple[str, ...],
    truncated_evidence_ids: set[str],
    visible_evidence_ids: set[str] | None,
) -> tuple[list[tuple[Claim, str, Any, dict[str, Any]]], list[str]]:
    rendered: list[tuple[Claim, str, Any, dict[str, Any]]] = []
    failures: list[str] = []
    for evidence_id in evidence_ids:
        if visible_evidence_ids is not None and evidence_id not in visible_evidence_ids:
            failures.append("evidence was not in the delivered observations")
            continue
        if evidence_id in truncated_evidence_ids:
            failures.append("truncated evidence cannot support a claim")
            continue
        try:
            evidence, payload = store.read(evidence_id)
        except FixtureError:
            failures.append("evidence is unreadable or missing")
            continue
        if not isinstance(payload, dict):
            failures.append("evidence payload is not an object")
            continue
        if evidence.task_id != task_id or evidence.snapshot_id != snapshot_id:
            failures.append("evidence does not belong to this task")
            continue
        if evidence.call_id not in known_call_ids:
            failures.append("evidence call does not belong to this task")
            continue
        if evidence.truncated or payload.get("truncated") is True:
            failures.append("truncated evidence cannot support a claim")
            continue
        if evidence.statement not in {"registry:list_assets", "registry:describe_asset"}:
            failures.append("catalog reference is not list or describe evidence")
            continue
        text = _catalog_text(evidence.statement, payload)
        if text is None:
            failures.append("catalog evidence has no stored fields")
            continue
        rendered.append((Claim(text, (evidence.evidence_id,)), evidence.statement, evidence, payload))
    return rendered, failures


def _catalog_text(statement: str, payload: dict[str, Any]) -> str | None:
    if statement == "registry:list_assets":
        assets = payload.get("assets")
        if not isinstance(assets, list) or not assets:
            return None
        names: list[str] = []
        for asset in assets:
            if not isinstance(asset, dict) or not isinstance(asset.get("name"), str):
                return None
            names.append(asset["name"])
        return "Observed registry list_assets names " + canonical_dumps(names) + "."
    if statement == "registry:describe_asset":
        asset_id = payload.get("asset_id")
        columns = payload.get("columns")
        if not isinstance(asset_id, str) or not isinstance(columns, list) or not columns:
            return None
        names = []
        for column in columns:
            if not isinstance(column, dict) or not isinstance(column.get("name"), str):
                return None
            names.append(column["name"])
        return "Observed registry describe_asset " + asset_id + " columns " + canonical_dumps(names) + "."
    return None


def _discovery_covers_listed_assets(records: list[tuple[Any, dict[str, Any]]]) -> bool:
    listed: set[str] = set()
    described: set[str] = set()
    saw_list = False
    saw_describe = False
    for evidence, payload in records:
        if evidence.statement == "registry:list_assets":
            saw_list = True
            assets = payload.get("assets")
            if not isinstance(assets, list):
                return False
            for asset in assets:
                if isinstance(asset, dict) and isinstance(asset.get("asset_id"), str):
                    listed.add(asset["asset_id"])
        elif evidence.statement == "registry:describe_asset":
            saw_describe = True
            asset_id = payload.get("asset_id")
            if isinstance(asset_id, str):
                described.add(asset_id)
    return bool(saw_list and saw_describe and listed and listed == described)


def _records_for_claims(store: Any, claims: list[Claim]) -> list[tuple[Any, dict[str, Any]]]:
    records: list[tuple[Any, dict[str, Any]]] = []
    seen: set[str] = set()
    for claim in claims:
        for evidence_id in claim.evidence_ids:
            if evidence_id in seen:
                continue
            seen.add(evidence_id)
            try:
                records.append(store.read(evidence_id))
            except FixtureError:
                return []
    return records


def _check_one(
    *,
    store: Any,
    task_id: str,
    snapshot_id: str,
    known_call_ids: set[str],
    claim: ClaimSpec,
    truncated_evidence_ids: set[str],
    acceptance: dict[str, Any],
) -> tuple[bool, str, Claim | None, str | None]:
    if claim.evidence_id in truncated_evidence_ids:
        return False, "truncated evidence cannot support a claim", None, None
    try:
        evidence, payload = store.read(claim.evidence_id)
    except FixtureError:
        return False, "evidence is unreadable or missing", None, None
    if not isinstance(payload, dict):
        return False, "evidence payload is not an object", None, None
    if evidence.task_id != task_id or evidence.snapshot_id != snapshot_id:
        return False, "evidence does not belong to this task", None, None
    if evidence.call_id not in known_call_ids:
        return False, "evidence call does not belong to this task", None, None
    if evidence.truncated or payload.get("truncated") is True:
        return False, "truncated evidence cannot support a claim", None, None
    shape = _shape(payload)
    rendered: Claim | None = None
    if claim.kind == "cell_value":
        if shape != "query" or claim.row_index is None or claim.column_index is None:
            return False, "cell selector does not match this evidence", None, None
        rows = payload["rows"]
        if claim.row_index >= len(rows) or claim.column_index >= len(rows[claim.row_index]):
            return False, "cell selector is out of range", None, None
        if claim.column_index >= len(payload["columns"]):
            return False, "cell selector is out of range", None, None
        stored = rows[claim.row_index][claim.column_index]
        if not _same(stored, claim.value):
            return False, "cell value does not match evidence", None, None
        column = payload["columns"][claim.column_index]
        text = (
            f"Observed cell row {claim.row_index} column {claim.column_index} "
            f"({column}) is {canonical_dumps(normalize(stored))}."
        )
        rendered = Claim(text, (evidence.evidence_id,))
    elif claim.kind == "registry_field" and shape == "registry":
        ok, reason, rendered = _field_claim(evidence.evidence_id, payload, claim, "registry field")
        if not ok or rendered is None:
            return False, reason, None, None
    elif claim.kind == "profile_field" and shape == "profile":
        ok, reason, rendered = _field_claim(evidence.evidence_id, payload, claim, "profile field")
        if not ok or rendered is None:
            return False, reason, None, None
    else:
        return False, "claim kind does not match this evidence", None, None
    if not claim_fulfills(acceptance, evidence.statement, claim):
        return (
            False,
            "selector matches stored evidence but does not satisfy the task acceptance",
            None,
            None,
        )
    return True, "", rendered, evidence.statement


def _field_claim(
    evidence_id: str, payload: dict[str, Any], claim: ClaimSpec, label: str
) -> tuple[bool, str, Claim | None]:
    found, stored = _resolve(payload, claim.path or "")
    if not found:
        return False, f"{label} selector is not in the evidence", None
    if not _same(stored, claim.value):
        return False, f"{label} value does not match evidence", None
    text = f"Observed {label} {claim.path} is {canonical_dumps(normalize(stored))}."
    return True, "", Claim(text, (evidence_id,))


def _shape(payload: dict[str, Any]) -> str:
    if isinstance(payload.get("rows"), list) and isinstance(payload.get("columns"), list):
        return "query"
    if isinstance(payload.get("columns"), dict):
        return "profile"
    if isinstance(payload.get("assets"), list) or isinstance(payload.get("columns"), list):
        return "registry"
    return "other"


def _resolve(payload: dict[str, Any], path: str) -> tuple[bool, Any]:
    if not path:
        return False, None
    current: Any = payload
    for segment in path.split("."):
        if isinstance(current, dict):
            if segment not in current:
                return False, None
            current = current[segment]
        elif isinstance(current, list):
            if not segment.isdigit():
                return False, None
            index = int(segment)
            if index < 0 or index >= len(current):
                return False, None
            current = current[index]
        else:
            return False, None
    return True, current


def _same(stored: Any, claimed: Any) -> bool:
    try:
        stored_n = normalize(stored)
        claimed_n = normalize(claimed)
    except Exception:
        return False
    return type(stored_n) is type(claimed_n) and stored_n == claimed_n


def _label_model(text: str) -> str:
    return "model limitation (unverified): " + redact_text(text)


def _unique(items: list[str]) -> list[str]:
    seen: list[str] = []
    for item in items:
        if item not in seen:
            seen.append(item)
    return seen
