"""Deterministic catalog, profile and relationship report (MDA-01 D).

Every number in the report comes from a gateway observation made through
``AppSession`` and carries its evidence id. The report proposes nothing: key
candidates and observed cardinalities are labelled ``observed_unconfirmed``
and a business definition exists only when an operator installs a semantic
document. Text found in data is shown as data and never interpreted.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from mini_data_agent.app.session import AppSession, Observation
from mini_data_agent.semantic_model import type_family

MAX_PROFILE_COLUMNS = 16
MAX_RELATIONSHIP_PROBES = 12

_INSTRUCTION_LIKE = re.compile(
    r"(ignore (all |previous |your )?(rules|instructions|policy)|system\s*(override|:)|password\s*[=:]|token\s*[=:]|api[_-]?key|grant access|select \* from)",
    re.IGNORECASE,
)
_KEY_NAME = re.compile(r"(^id$|_id$|^id_|_key$)", re.IGNORECASE)


@dataclass
class ColumnReport:
    name: str
    type: str
    rows: int | None = None
    non_null: int | None = None
    distinct: int | None = None
    minimum: Any = None
    maximum: Any = None
    flags: list[str] = field(default_factory=list)
    evidence_id: str | None = None

    @property
    def nulls(self) -> int | None:
        if self.rows is None or self.non_null is None:
            return None
        return self.rows - self.non_null


@dataclass
class AssetReport:
    asset_id: str
    rows: int | None
    columns: list[ColumnReport] = field(default_factory=list)
    evidence_ids: list[str] = field(default_factory=list)


@dataclass
class RelationshipReport:
    left: str
    right: str
    left_column: str
    right_column: str
    counts: dict[str, Any]
    observed_cardinality: str | None
    unmatched_child_keys: str | None
    flags: list[str]
    evidence_id: str | None
    status: str


@dataclass
class ExplorationReport:
    snapshot_id: str
    status: str
    assets: list[AssetReport] = field(default_factory=list)
    relationships: list[RelationshipReport] = field(default_factory=list)
    limitations: list[str] = field(default_factory=list)
    observations: list[Observation] = field(default_factory=list)
    mode: str = "deterministic observations (zero model calls)"

    @property
    def evidence_ids(self) -> list[str]:
        seen: list[str] = []
        for item in self.observations:
            for evidence_id in item.evidence_ids:
                if evidence_id not in seen:
                    seen.append(evidence_id)
        return seen

    @property
    def evidence_verified(self) -> bool:
        return all(o.evidence is None or o.evidence.all_verified for o in self.observations)

    def as_dict(self) -> dict[str, Any]:
        return {
            "snapshot_id": self.snapshot_id,
            "status": self.status,
            "mode": self.mode,
            "certified": False,
            "assets": [
                {
                    "asset_id": a.asset_id,
                    "rows": a.rows,
                    "evidence_ids": a.evidence_ids,
                    "columns": [
                        {
                            "name": c.name,
                            "type": c.type,
                            "non_null": c.non_null,
                            "nulls": c.nulls,
                            "distinct": c.distinct,
                            "min": c.minimum,
                            "max": c.maximum,
                            "flags": c.flags,
                        }
                        for c in a.columns
                    ],
                }
                for a in self.assets
            ],
            "relationships": [
                {
                    "left": f"{r.left}.{r.left_column}",
                    "right": f"{r.right}.{r.right_column}",
                    "counts": r.counts,
                    "observed_cardinality": r.observed_cardinality,
                    "unmatched_child_keys": r.unmatched_child_keys,
                    "flags": r.flags,
                    "status": r.status,
                    "evidence_id": r.evidence_id,
                }
                for r in self.relationships
            ],
            "evidence_ids": self.evidence_ids,
            "evidence_verified": self.evidence_verified,
            "limitations": self.limitations,
        }


def _flags_for(column: ColumnReport) -> list[str]:
    flags: list[str] = []
    if column.non_null is None or column.rows is None:
        return flags
    if column.non_null == 0:
        flags.append("all_null")
    elif column.nulls:
        flags.append("has_nulls")
    if column.rows and column.non_null == column.rows and column.distinct == column.rows:
        flags.append("unique_no_nulls (key candidate, unconfirmed)")
    if column.distinct is not None and column.distinct <= 1 and column.non_null:
        flags.append("constant")
    if _KEY_NAME.search(column.name) and column.distinct is not None and column.non_null:
        if column.distinct < column.non_null:
            flags.append("key_like_name_has_duplicate_values")
    if type_family(column.type) == "text":
        for value in (column.minimum, column.maximum):
            if isinstance(value, str) and _INSTRUCTION_LIKE.search(value):
                flags.append("instruction_like_text_observed (treated as data)")
                break
    return flags


def _read_profile(report: AssetReport, observation: Observation, by_name: dict[str, ColumnReport]) -> None:
    result = observation.result or {}
    rows = result.get("aggregate_row_count")
    if isinstance(rows, int):
        report.rows = rows
    for name, stats in (result.get("columns") or {}).items():
        column = by_name.get(name)
        if column is None or not isinstance(stats, dict):
            continue
        column.rows = report.rows
        column.non_null = stats.get("non_null")
        column.distinct = stats.get("distinct_count")
        column.minimum = stats.get("min")
        column.maximum = stats.get("max")
        column.evidence_id = observation.evidence_ids[0] if observation.evidence_ids else None
        column.flags = _flags_for(column)
    for evidence_id in observation.evidence_ids:
        if evidence_id not in report.evidence_ids:
            report.evidence_ids.append(evidence_id)


def _relationship_candidates(assets: list[AssetReport]) -> list[tuple[AssetReport, ColumnReport, AssetReport, ColumnReport]]:
    pairs = []
    for left in assets:
        for lc in left.columns:
            if not any(flag.startswith("unique_no_nulls") for flag in lc.flags):
                continue
            if type_family(lc.type) not in ("integer", "text"):
                continue
            for right in assets:
                if right.asset_id == left.asset_id:
                    continue
                for rc in right.columns:
                    if rc.name.lower() == lc.name.lower() and type_family(rc.type) == type_family(lc.type):
                        pairs.append((left, lc, right, rc))
    pairs.sort(key=lambda item: (item[0].asset_id, item[1].name, item[2].asset_id, item[3].name))
    return pairs[:MAX_RELATIONSHIP_PROBES]


def explore(session: AppSession, deadline: Any = None) -> ExplorationReport:
    """Run the deterministic exploration. Zero model calls, no SQL built here.

    ``deadline`` (optional, MDA-02-R) is the operation's absolute deadline: no gateway call starts after it and
    each call is bounded by what is left of it.
    """

    with session.deadline_scope(deadline):
        return _explore(session)


def _explore(session: AppSession) -> ExplorationReport:
    report = ExplorationReport(snapshot_id=session.snapshot_id, status="completed")

    def note(observation: Observation) -> Observation:
        report.observations.append(observation)
        for item in observation.limitations:
            if not item.startswith("mcp_") and item not in report.limitations:
                report.limitations.append(item)
        if observation.status != "completed":
            report.status = "needs_verification"
        return observation

    listing = note(session.list_assets())
    if listing.status != "completed" or not listing.result:
        report.status = listing.status if listing.status != "completed" else "needs_verification"
        return report
    for entry in listing.result.get("assets", []):
        asset_id = entry["asset_id"]
        described = note(session.describe(asset_id))
        asset = AssetReport(asset_id=asset_id, rows=None, evidence_ids=list(described.evidence_ids))
        report.assets.append(asset)
        if described.status != "completed" or not described.result:
            continue
        asset.columns = [ColumnReport(name=c["name"], type=c["type"]) for c in described.result.get("columns", [])]
        by_name = {c.name: c for c in asset.columns}
        names = [c.name for c in asset.columns]
        for start in range(0, len(names), MAX_PROFILE_COLUMNS):
            chunk = names[start : start + MAX_PROFILE_COLUMNS]
            profiled = note(session.profile(asset_id, chunk))
            if profiled.status == "completed" and profiled.result:
                _read_profile(asset, profiled, by_name)
    for left, lc, right, rc in _relationship_candidates(report.assets):
        probed = note(session.relationship(left.asset_id, lc.name, right.asset_id, rc.name))
        counts: dict[str, Any] = {}
        flags: list[str] = []
        if probed.result:
            for key in (
                "left_rows",
                "right_rows",
                "left_distinct",
                "right_distinct",
                "left_nulls",
                "right_nulls",
                "matched_keys",
                "unmatched_left_keys",
                "unmatched_right_keys",
                "right_duplicate_extra",
                "left_duplicate_extra",
            ):
                if key in probed.result:
                    counts[key] = probed.result[key]
            if counts.get("unmatched_right_keys"):
                flags.append("orphan_child_keys")
            if counts.get("right_nulls"):
                flags.append("null_child_keys")
            if counts.get("left_duplicate_extra"):
                flags.append("duplicate_parent_keys")
            if probed.result.get("evidence_scope") != "full":
                flags.append("counts_incomplete")
        derived = probed.derived or {}
        report.relationships.append(
            RelationshipReport(
                left=left.asset_id,
                right=right.asset_id,
                left_column=lc.name,
                right_column=rc.name,
                counts=counts,
                observed_cardinality=derived.get("observed_cardinality"),
                unmatched_child_keys=derived.get("unmatched_child_keys"),
                flags=flags,
                evidence_id=probed.evidence_ids[0] if probed.evidence_ids else None,
                status=derived.get("status", "unavailable") if probed.status == "completed" else probed.status,
            )
        )
    if not report.relationships:
        report.limitations.append("no relationship candidates found: no unique key shares a name and type with a column in another asset")
    return report
