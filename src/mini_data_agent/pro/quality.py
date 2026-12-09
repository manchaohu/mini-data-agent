"""Data Quality Agent (MDA-02 B).

Runs an operator-confirmed rule set over the whole authorized target tables.

Two executors, both fed only by the governed gateway:

* ``duckdb_gateway``: fixed aggregate statements (counts of rows, nulls, failures,
  duplicate groups, orphan keys). Exact over the whole table. Always run.
* ``great_expectations``: the authorized columns of an asset are read in bounded, fully
  ordered pages through the same gateway, held in memory and validated with Great
  Expectations Core. Used for the rule types it supports, only when every row of the
  asset was read (row count of the pages equals the governed ``COUNT(*)``) and the asset
  is within the row budget. Never a sample.

The rule verdict comes from the third-party executor when it ran completely, and the
DuckDB aggregate is the independent cross-check; a disagreement is
``needs_verification``, never a pass. A rule that was not executed, found no rows to
check, ran on incomplete data, or hit a budget is never reported as passed.
"""

from __future__ import annotations

import contextlib
import io
import json
from dataclasses import dataclass, field
from typing import Any

from mini_data_agent.app import AppError
from mini_data_agent.app.deadline import Deadline, DeadlineExpired
from mini_data_agent.app.isolated import IsolatedError, IsolatedWorker
from mini_data_agent.app.session import AppSession
from mini_data_agent.contracts import canonical_hash
from mini_data_agent.evidence import redact_text
from mini_data_agent.policy import PolicyDenied, load_policy
from mini_data_agent.fixtures import FixtureError, load_sealed_workspace
from mini_data_agent.pro import (
    STATUS_BLOCKED,
    STATUS_BUDGET,
    STATUS_COMPLETED,
    STATUS_NEEDS_VERIFICATION,
    STATUS_REJECTED,
    STATUS_RUN_ERROR,
    components,
)
from mini_data_agent.pro.query import GovernedQuery, Outcome, Statement
from mini_data_agent.pro.report import adapter_versions, attach_query_trail, finalize, new_report, new_run_id
from mini_data_agent.pro.rules import (
    Rule,
    RuleError,
    RuleSet,
    family,
    not_null_chain,
    parse_ruleset,
    q,
    satisfied_predicate,
    table,
    violation_predicate,
)

GX_TYPES = frozenset({"not_null", "unique", "value_set", "range", "not_blank", "cross_field", "row_count"})
GX_RULE_TAG = "mda_rule_id"  # expectation meta key used to pair each GX result with its rule
EXECUTORS = ("auto", "duckdb", "gx")
PAGE_BYTES_TARGET = 9_000  # about 55% of the 16 KiB gateway byte ceiling, for later, wider rows


@dataclass
class QualityOptions:
    executor: str = "auto"
    gx_max_rows: int = 12000
    sample_limit: int = 5
    statement_budget: int = 260


@dataclass
class _Counts:
    checked: int | None = None
    failed: int | None = None
    null: int | None = None
    groups: int | None = None
    orphan_keys: int | None = None
    population: int | None = None
    error: str | None = None


def load_scope(session: AppSession):
    _db, manifest, policy_doc = load_sealed_workspace(session.root)
    return load_policy(policy_doc).scope(str(manifest["scope_id"]))


def ruleset_from_document(session: AppSession, document: Any) -> RuleSet:
    try:
        return parse_ruleset(document, load_scope(session))
    except (FixtureError, PolicyDenied) as exc:
        raise AppError("workspace_invalid", "workspace is not a sealed Mini Data Agent workspace") from exc
    except RuleError as exc:
        raise AppError(exc.code, exc.message) from exc


# ---------------------------------------------------------------- SQL plans


def _scalar_sql(asset_id: str, rules: list[tuple[int, Rule]], kinds: dict[str, str]) -> str:
    parts = ["COUNT(*) AS population"]
    for index, rule in rules:
        p = rule.params
        if rule.type in ("not_null", "value_set", "range", "not_blank"):
            parts.append(f"COUNT({q(p['column'])}) AS r{index}_nonnull")
        if rule.type in ("value_set", "range", "not_blank"):
            parts.append(f"SUM(CASE WHEN {violation_predicate(rule, kinds)} THEN 1 ELSE 0 END) AS r{index}_failed")
        elif rule.type == "not_null":
            parts.append(f"SUM(CASE WHEN {q(p['column'])} IS NULL THEN 1 ELSE 0 END) AS r{index}_failed")
        elif rule.type == "cross_field":
            parts.append(f"SUM(CASE WHEN {satisfied_predicate(rule)} THEN 1 ELSE 0 END) AS r{index}_ok")
            parts.append(f"SUM(CASE WHEN NOT ({satisfied_predicate(rule)}) THEN 1 ELSE 0 END) AS r{index}_failed")
    return f"SELECT {', '.join(parts)} FROM {table(asset_id)}"


def _unique_sql(rule: Rule) -> tuple[str, str]:
    columns = rule.params["columns"]
    chain = not_null_chain(table(rule.asset), columns)
    keys = ", ".join(q(c) for c in columns)
    groups = (
        f"SELECT COUNT(*) AS dup_groups, COALESCE(SUM(c), 0) AS dup_rows FROM "
        f"(SELECT {keys}, COUNT(*) AS c FROM {chain} GROUP BY {keys} HAVING COUNT(*) > 1) AS g"
    )
    checked = f"SELECT COUNT(*) AS checked FROM {chain}"
    return groups, checked


def _referential_sql(rule: Rule) -> str:
    p = rule.params
    child = not_null_chain(table(rule.asset), [p["column"]]).replace(" AS nn0", " AS c")
    parent = f"(SELECT DISTINCT {q(p['ref_column'])} AS k FROM {table(p['ref_asset'])}) AS p"
    return (
        "SELECT COUNT(*) AS checked, COALESCE(SUM(CASE WHEN p.k IS NULL THEN 1 ELSE 0 END), 0) AS failed, "
        f"COUNT(DISTINCT CASE WHEN p.k IS NULL THEN c.{q(p['column'])} END) AS orphan_keys "
        f"FROM {child} LEFT JOIN {parent} ON c.{q(p['column'])} = p.k"
    )


def _sample_columns(rule: Rule, first_column: str) -> list[str]:
    if rule.sample_columns:
        return list(rule.sample_columns)
    chosen = list(dict.fromkeys(rule.columns()))
    if first_column not in chosen:
        chosen.insert(0, first_column)
    return chosen[:4]


def _sample_sql(rule: Rule, kinds: dict[str, str], first_column: str, limit: int) -> str | None:
    p = rule.params
    cols = _sample_columns(rule, first_column)
    select = ", ".join(q(c) for c in cols)
    order = ", ".join(q(c) for c in cols)
    if rule.type == "unique":
        keys = ", ".join(q(c) for c in p["columns"])
        chain = not_null_chain(table(rule.asset), p["columns"])
        return f"SELECT {keys}, COUNT(*) AS copies FROM {chain} GROUP BY {keys} HAVING COUNT(*) > 1 ORDER BY copies DESC, {keys} LIMIT {limit}"
    if rule.type == "referential":
        child = not_null_chain(table(rule.asset), [p["column"]]).replace(" AS nn0", " AS c")
        parent = f"(SELECT DISTINCT {q(p['ref_column'])} AS k FROM {table(p['ref_asset'])}) AS p"
        cols_c = ", ".join(f"c.{q(c)}" for c in cols)
        return f"SELECT {cols_c} FROM {child} LEFT JOIN {parent} ON c.{q(p['column'])} = p.k WHERE p.k IS NULL ORDER BY {cols_c} LIMIT {limit}"
    if rule.type == "row_count":
        return None
    predicate = violation_predicate(rule, kinds)
    return f"SELECT {select} FROM {table(rule.asset)} WHERE {predicate} ORDER BY {order} LIMIT {limit}"


# ---------------------------------------------------------------- GX adapter


@dataclass
class GxAssetResult:
    asset: str
    status: str  # completed | skipped_over_budget | incomplete | blocked | error | not_applicable
    reason: str | None = None
    rows_read: int = 0
    pages: int = 0
    population: int | None = None
    input_sha256: str | None = None
    evidence_ids: list[str] = field(default_factory=list)
    per_rule: dict[str, dict[str, Any]] = field(default_factory=dict)
    version: str | None = None


def _to_frame(columns: list[str], rows: list[list[Any]], kinds: dict[str, str]):
    import pandas as pd

    data: dict[str, Any] = {}
    for position, name in enumerate(columns):
        values = [row[position] for row in rows]
        kind = kinds[name]
        if kind == "integer":
            data[name] = pd.array([None if v is None else int(v) for v in values], dtype="Int64")
        elif kind == "number":
            data[name] = pd.array([None if v is None else float(v) for v in values], dtype="Float64")
        elif kind in ("date", "timestamp"):
            data[name] = pd.to_datetime(pd.Series(values, dtype="object"), errors="coerce", format="ISO8601")
        elif kind == "boolean":
            data[name] = pd.array(values, dtype="boolean")
        else:
            data[name] = pd.array(values, dtype="string")
    return pd.DataFrame(data)


def _gx_expectation(gxe: Any, rule: Rule) -> Any | None:
    p = rule.params
    if rule.type == "not_null":
        return gxe.ExpectColumnValuesToNotBeNull(column=p["column"])
    if rule.type == "unique":
        if len(p["columns"]) == 1:
            return gxe.ExpectColumnValuesToBeUnique(column=p["columns"][0])
        return gxe.ExpectCompoundColumnsToBeUnique(column_list=list(p["columns"]), ignore_row_if="any_value_is_missing")
    if rule.type == "value_set":
        return gxe.ExpectColumnValuesToBeInSet(column=p["column"], value_set=list(p["values"]))
    if rule.type == "range":
        return gxe.ExpectColumnValuesToBeBetween(column=p["column"], min_value=_gx_bound(p["min"]), max_value=_gx_bound(p["max"]))
    if rule.type == "not_blank":
        return gxe.ExpectColumnValuesToNotMatchRegex(column=p["column"], regex=r"^\s*$")
    if rule.type == "row_count":
        return gxe.ExpectTableRowCountToBeBetween(min_value=p["min"], max_value=p["max"])
    if rule.type == "cross_field":
        op, left, right = p["op"], p["left"], p["right"]
        either = "either_value_is_missing"
        if op in (">", ">="):
            return gxe.ExpectColumnPairValuesAToBeGreaterThanB(column_A=left, column_B=right, or_equal=op == ">=", ignore_row_if=either)
        if op in ("<", "<="):
            return gxe.ExpectColumnPairValuesAToBeGreaterThanB(column_A=right, column_B=left, or_equal=op == "<=", ignore_row_if=either)
        if op == "=":
            return gxe.ExpectColumnPairValuesToBeEqual(column_A=left, column_B=right, ignore_row_if=either)
    return None


def _gx_bound(value: Any) -> Any:
    if isinstance(value, str):  # ISO date
        import pandas as pd

        return pd.Timestamp(value).to_pydatetime()
    return value


def _gx_supported(rule: Rule) -> bool:
    if rule.type not in GX_TYPES:
        return False
    return not (rule.type == "cross_field" and rule.params["op"] == "!=")


def run_gx_asset(asset: str, rules: list[Rule], frame: Any, kinds: dict[str, str]) -> dict[str, dict[str, Any]]:
    """Validate ``rules`` on ``frame`` with Great Expectations Core. Quiet, ephemeral, no files."""

    gx = components.require("great_expectations")
    import great_expectations.expectations as gxe

    expectations = []
    mapped: dict[str, Rule] = {}
    for rule in rules:
        expectation = _gx_expectation(gxe, rule)
        if expectation is not None:
            # GX groups results by column, so results are paired back by this tag, never by position.
            expectation.meta = {**(expectation.meta or {}), GX_RULE_TAG: rule.rule_id}
            expectations.append(expectation)
            mapped[rule.rule_id] = rule
    sink = io.StringIO()
    with contextlib.redirect_stderr(sink), contextlib.redirect_stdout(sink):
        context = gx.get_context(mode="ephemeral")
        source = context.data_sources.add_pandas(f"mda_{canonical_hash(asset)[:8]}")
        data_asset = source.add_dataframe_asset("frame")
        definition = data_asset.add_batch_definition_whole_dataframe("whole")
        batch = definition.get_batch(batch_parameters={"dataframe": frame})
        suite = gx.ExpectationSuite(name="mda_rules", expectations=expectations)
        outcome = batch.validate(suite, result_format={"result_format": "SUMMARY", "partial_unexpected_count": 0})
    out: dict[str, dict[str, Any]] = {}
    paired: dict[str, Any] = {}
    for item in outcome.results:
        rule_id = ((item.expectation_config.meta or {}) if item.expectation_config is not None else {}).get(GX_RULE_TAG)
        if rule_id not in mapped or rule_id in paired:
            # An untagged, unknown or duplicated result cannot be attributed: fail closed for every rule of this asset.
            return {rid: {"error": "gx_result_unpaired"} for rid in mapped}
        paired[rule_id] = item
    for rule_id, rule in mapped.items():
        item = paired.get(rule_id)
        if item is None:
            out[rule_id] = {"error": "gx_result_unpaired"}
            continue
        info = item.exception_info or {}
        if any(isinstance(v, dict) and v.get("raised_exception") for v in info.values()):
            out[rule.rule_id] = {"error": "gx_exception"}
            continue
        result = item.result or {}
        out[rule.rule_id] = _gx_counts(rule, result, frame, bool(item.success))
    return out


def _gx_counts(rule: Rule, result: dict[str, Any], frame: Any, success: bool) -> dict[str, Any]:
    if rule.type == "row_count":
        observed = result.get("observed_value")
        return {"population": int(observed) if observed is not None else None, "success": success}
    elements = int(result.get("element_count", len(frame)))
    failed = int(result.get("unexpected_count", 0))
    missing = int(result.get("missing_count", 0)) if "missing_count" in result else None
    if rule.type == "not_null":
        return {"checked": elements, "failed": failed, "null": failed, "success": success}
    if rule.type == "unique" and len(rule.params["columns"]) > 1:
        cols = rule.params["columns"]
        checked = int(frame[cols].notna().all(axis=1).sum())
        return {"checked": checked, "failed": failed, "null": elements - checked, "success": success}
    groups = None
    if rule.type == "unique":
        counts = frame[rule.params["columns"][0]].dropna().value_counts()
        groups = int((counts > 1).sum())
    null = missing if missing is not None else 0
    return {"checked": elements - null, "failed": failed, "null": null, "groups": groups, "success": success}


# ---------------------------------------------------------------- the run


def _num(row: dict[str, Any], key: str) -> int | None:
    value = row.get(key)
    return None if value is None else int(value)


def run_quality(session: AppSession, ruleset: RuleSet, options: QualityOptions | None = None, *, persist: bool = True, deadline: Deadline | None = None) -> dict[str, Any]:
    options = options or QualityOptions()
    deadline = deadline or Deadline.for_session(session)
    if options.executor not in EXECUTORS:
        raise AppError("invalid_option", "executor must be auto, duckdb or gx")
    run_id = new_run_id()
    report = new_report("data_quality_agent", session, run_id=run_id, title=f"Data quality run for rule set {ruleset.ruleset_id} v{ruleset.version}")
    report["ruleset"] = {
        "ruleset_id": ruleset.ruleset_id,
        "version": ruleset.version,
        "content_hash": ruleset.ruleset_hash,
        "status": "confirmed",
        "rules": len(ruleset.rules),
    }
    report["parameters"] = {"executor": options.executor, "gx_max_rows": options.gx_max_rows, "sample_limit": options.sample_limit, "statement_budget": options.statement_budget}
    report["parameters_hash"] = canonical_hash({"ruleset": ruleset.ruleset_hash, **report["parameters"]})
    report["adapters"] = adapter_versions("duckdb", "great_expectations", "sqlglot")
    report["limitations"] = []
    gx_ready = components.probe("great_expectations")["importable"]
    if options.executor == "gx" and not gx_ready:
        report.update(status=STATUS_BLOCKED, verdict="blocked", rules=[], reason="great_expectations is not installed; no rule was executed and no fallback result is substituted (pip install \"mini-data-agent[professional]\")")
        report["third_party_quality_adapter"] = "BLOCKED"
        return finalize(session, report, persist=persist)
    report["third_party_quality_adapter"] = (
        "great_expectations" if gx_ready and options.executor != "duckdb" else ("disabled (--executor duckdb)" if options.executor == "duckdb" else "BLOCKED (great_expectations not installed); deterministic DuckDB rules ran")
    )

    query = GovernedQuery(session, statement_budget=options.statement_budget, deadline=deadline)
    counts: dict[str, _Counts] = {rule.rule_id: _Counts() for rule in ruleset.rules}
    refs: dict[str, list[str]] = {rule.rule_id: [] for rule in ruleset.rules}
    populations: dict[str, int | None] = {}
    errors: dict[str, str] = {}

    # 1) one scalar statement per asset
    by_asset: dict[str, list[tuple[int, Rule]]] = {}
    for index, rule in enumerate(ruleset.rules):
        by_asset.setdefault(rule.asset, []).append((index, rule))
    asset_order = list(by_asset)
    scalar = query.run(
        [Statement(_scalar_sql(asset, by_asset[asset], _kinds(ruleset, asset)), label=f"aggregate:{asset}") for asset in asset_order]
    )
    scalar_rows: dict[str, dict[str, Any]] = {}
    for asset, outcome in zip(asset_order, scalar):
        if outcome.complete and len(outcome.rows) == 1:
            scalar_rows[asset] = outcome.records()[0]
            populations[asset] = _num(scalar_rows[asset], "population")
        else:
            populations[asset] = None
            for _i, rule in by_asset[asset]:
                errors[rule.rule_id] = _status_of(outcome)
        for _i, rule in by_asset[asset]:
            if outcome.evidence_id:
                refs[rule.rule_id].append(outcome.evidence_id)
    for asset, rows in scalar_rows.items():
        for index, rule in by_asset[asset]:
            c = counts[rule.rule_id]
            c.population = populations[asset]
            if rule.type == "row_count":
                continue
            if rule.type == "not_null":
                c.checked = c.population
                c.failed = _num(rows, f"r{index}_failed") or 0
                c.null = c.failed
            elif rule.type in ("value_set", "range", "not_blank"):
                c.checked = _num(rows, f"r{index}_nonnull") or 0
                c.failed = _num(rows, f"r{index}_failed") or 0
                c.null = (c.population or 0) - c.checked
            elif rule.type == "cross_field":
                ok, bad = _num(rows, f"r{index}_ok") or 0, _num(rows, f"r{index}_failed") or 0
                c.checked, c.failed = ok + bad, bad
                c.null = (c.population or 0) - c.checked

    # 2) unique and referential statements
    special: list[tuple[Rule, list[Statement]]] = []
    for rule in ruleset.rules:
        if rule.rule_id in errors:
            continue
        if rule.type == "unique":
            groups_sql, checked_sql = _unique_sql(rule)
            special.append((rule, [Statement(groups_sql, label=f"unique:{rule.rule_id}"), Statement(checked_sql, label=f"unique_checked:{rule.rule_id}")]))
        elif rule.type == "referential":
            special.append((rule, [Statement(_referential_sql(rule), label=f"referential:{rule.rule_id}")]))
    flat = [s for _rule, statements in special for s in statements]
    outcomes = query.run(flat) if flat else []
    cursor = 0
    for rule, statements in special:
        mine = outcomes[cursor : cursor + len(statements)]
        cursor += len(statements)
        c = counts[rule.rule_id]
        for outcome in mine:
            if outcome.evidence_id:
                refs[rule.rule_id].append(outcome.evidence_id)
        if not all(o.complete and len(o.rows) == 1 for o in mine):
            errors[rule.rule_id] = _status_of(next(o for o in mine if not (o.complete and len(o.rows) == 1)))
            continue
        first = mine[0].records()[0]
        if rule.type == "unique":
            c.groups, c.failed = _num(first, "dup_groups"), _num(first, "dup_rows")
            c.checked = _num(mine[1].records()[0], "checked")
            c.null = (c.population or 0) - (c.checked or 0)
        else:
            c.checked, c.failed, c.orphan_keys = _num(first, "checked"), _num(first, "failed"), _num(first, "orphan_keys")
            c.null = (c.population or 0) - (c.checked or 0)

    # 3) Great Expectations on fully read assets
    gx_results: dict[str, GxAssetResult] = {}
    if gx_ready and options.executor != "duckdb":
        with IsolatedWorker(deadline, "great_expectations") as worker:  # one child for the run, started on first use, always reaped
            for asset in asset_order:
                eligible = [rule for _i, rule in by_asset[asset] if _gx_supported(rule) and rule.rule_id not in errors]
                if not any(rule.type != "row_count" for rule in eligible):
                    gx_results[asset] = GxAssetResult(asset, "not_applicable", "no rule of this asset has a Great Expectations mapping")
                    continue
                if populations.get(asset) == 0:
                    gx_results[asset] = GxAssetResult(asset, "not_applicable", "empty table: nothing to validate", population=0)
                    continue
                gx_results[asset] = _gx_asset(session, query, ruleset, asset, eligible, populations.get(asset), options, deadline, worker)
    report["third_party"] = {
        asset: {
            "executor": "great_expectations",
            "version": components.version_of("great_expectations"),
            "status": item.status,
            "reason": item.reason,
            "rows_read": item.rows_read,
            "pages": item.pages,
            "population": item.population,
            "input_sha256": item.input_sha256,
        }
        for asset, item in gx_results.items()
    }

    # 4) verdict per rule, then samples for failures
    rule_reports: list[dict[str, Any]] = []
    for rule in ruleset.rules:
        rule_reports.append(_rule_verdict(rule, counts[rule.rule_id], errors.get(rule.rule_id), gx_results.get(rule.asset), refs[rule.rule_id], gx_ready and options.executor != "duckdb"))
    failing = [(rule, entry) for rule, entry in zip(ruleset.rules, rule_reports) if entry["status"] == "rule_failed"]
    sample_statements = []
    for rule, _entry in failing:
        sql = _sample_sql(rule, _kinds(ruleset, rule.asset), _first_column(ruleset, rule.asset), options.sample_limit)
        if sql:
            sample_statements.append((rule, Statement(sql, label=f"samples:{rule.rule_id}")))
    sampled = query.run([s for _r, s in sample_statements]) if sample_statements else []
    by_id = {entry["rule_id"]: entry for entry in rule_reports}
    for (rule, _statement), outcome in zip(sample_statements, sampled):
        entry = by_id[rule.rule_id]
        if outcome.ok:
            entry["samples"] = [{k: _safe_cell(v) for k, v in row.items()} for row in outcome.records()]
            entry["samples_truncated"] = outcome.truncated or entry["failed_rows"] > len(outcome.rows) and rule.type != "unique"
            if outcome.evidence_id:
                entry["evidence_ids"].append(outcome.evidence_id)
        else:
            entry["samples"] = []
            entry["samples_note"] = f"samples unavailable: {outcome.status} {outcome.code or ''}".strip()
    report["sample_policy"] = f"at most {options.sample_limit} failing rows per rule, only rule columns and the first column of the asset, redacted"

    # 5) summary
    report["rules"] = rule_reports
    summary: dict[str, int] = {}
    for entry in rule_reports:
        summary[entry["status"]] = summary.get(entry["status"], 0) + 1
    report["summary"] = {"rules_total": len(rule_reports), **summary}
    statuses = set(summary)
    if STATUS_BUDGET in statuses:
        report["status"] = STATUS_BUDGET
    elif STATUS_RUN_ERROR in statuses:
        report["status"] = STATUS_RUN_ERROR
    elif STATUS_NEEDS_VERIFICATION in statuses:
        report["status"] = STATUS_NEEDS_VERIFICATION
    else:
        report["status"] = STATUS_COMPLETED
    report["verdict"] = (
        "rule_failed" if "rule_failed" in statuses else "passed" if statuses == {"passed"} else "incomplete" if report["status"] != STATUS_COMPLETED else "passed"
    )
    report["coverage"] = {
        "scope": "whole authorized tables" if report["status"] == STATUS_COMPLETED else "incomplete: see per-rule coverage",
        "populations": populations,
        "sampling": "none; counts are exact over the whole table",
    }
    attach_query_trail(report, query, [e for item in gx_results.values() for e in item.evidence_ids])
    report["deadline"] = deadline.as_dict()
    if report["deadline"]["expired"]:
        # Whatever finished is reported, but a run that hit its deadline is never a complete or passing run.
        report["status"] = STATUS_BUDGET
        report["verdict"] = "rule_failed" if "rule_failed" in statuses else "incomplete"
        report["coverage"]["scope"] = "partial: the operation deadline was reached"
        report["limitations"].append(f"The operation deadline ({report['deadline']['limit_s']} s) was reached at {report['deadline']['expired_at']}; unfinished work was not started or its result was discarded.")
    report["limitations"] += [
        "Counts are exact over the authorized tables at the bound snapshot; they say nothing about data outside the snapshot.",
        "A passed rule means zero failures within its tolerance on the checked rows; unchecked (null) rows are reported separately.",
    ]
    return finalize(session, report, persist=persist)


def _status_of(outcome: Outcome) -> str:
    if outcome.status in ("rejected",):
        return STATUS_REJECTED
    if outcome.status == "budget_exhausted":
        return STATUS_BUDGET
    if outcome.status == "ok" and outcome.truncated:
        return STATUS_NEEDS_VERIFICATION
    return STATUS_RUN_ERROR if outcome.status in ("run_error", "not_run") else STATUS_NEEDS_VERIFICATION


def _kinds(ruleset: RuleSet, asset: str) -> dict[str, str]:
    return {name: family(type_name) for name, type_name in ruleset.column_types[asset].items()}


def _first_column(ruleset: RuleSet, asset: str) -> str:
    return next(iter(ruleset.column_types[asset]))


def _safe_cell(value: Any) -> Any:
    if isinstance(value, str):
        return redact_text(value)[:80]
    return value


def _rule_verdict(rule: Rule, c: _Counts, error: str | None, gx: GxAssetResult | None, evidence_ids: list[str], gx_ready: bool) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "rule_id": rule.rule_id,
        "type": rule.type,
        "asset": rule.asset,
        "columns": list(rule.columns()),
        "severity": rule.severity,
        "tolerance_failed_rows": rule.max_failed_rows,
        "status": STATUS_NEEDS_VERIFICATION,
        "reasons": [],
        "evidence_ids": [e for e in dict.fromkeys(evidence_ids) if e],
        "samples": [],
    }
    if rule.description:
        entry["description"] = rule.description
    if rule.type == "referential":
        entry["ref"] = f"{rule.params['ref_asset']}.{rule.params['ref_column']}"
    if error is not None:
        entry["status"] = error
        entry["reasons"].append(f"governed execution did not complete: {error}")
        entry.update(executor=None, executors=[], failed_rows=None, checked_rows=None, coverage={"scope": "none"})
        return entry
    population = c.population or 0
    entry["population_rows"] = population
    duck = {"executor": "duckdb_gateway", "checked_rows": c.checked, "failed_rows": c.failed, "null_rows": c.null, "failed_groups": c.groups, "orphan_keys": c.orphan_keys}
    if rule.type == "row_count":
        duck.update(checked_rows=population, failed_rows=0 if _row_count_ok(rule, population) else 1, null_rows=0)
    entry["executors"] = [duck]
    chosen = duck
    entry["executor"] = "duckdb_gateway"
    third = None
    if gx is not None and gx.status == "completed" and rule.rule_id in gx.per_rule:
        g = gx.per_rule[rule.rule_id]
        if "error" in g:
            what = "returned a result that could not be paired with this rule" if g["error"] == "gx_result_unpaired" else "raised an exception"
            entry["reasons"].append(f"great_expectations {what}; DuckDB result kept, verdict needs verification")
            entry["executors"].append({"executor": "great_expectations", "error": g["error"]})
            entry["status"] = STATUS_NEEDS_VERIFICATION
            entry.update(failed_rows=c.failed, checked_rows=c.checked, coverage={"scope": "full (duckdb)", "third_party": "error"})
            return entry
        third = {
            "executor": "great_expectations",
            "version": gx.version,
            "checked_rows": g.get("checked"),
            "failed_rows": g.get("failed"),
            "null_rows": g.get("null"),
            "input_rows": gx.rows_read,
        }
        if rule.type == "row_count":
            third.update(checked_rows=g.get("population"), failed_rows=0 if g.get("success") else 1, null_rows=0)
        entry["executors"].append(third)
        agree = (third["failed_rows"], third["checked_rows"]) == (duck["failed_rows"], duck["checked_rows"])
        entry["cross_check"] = {"agree": agree, "compared": "failed_rows and checked_rows"}
        if not agree:
            entry["reasons"].append("executor disagreement: great_expectations and the governed DuckDB aggregate returned different counts")
            entry.update(status=STATUS_NEEDS_VERIFICATION, failed_rows=None, checked_rows=None, coverage={"scope": "unverified"})
            return entry
        chosen = third
        entry["executor"] = "great_expectations"
    elif gx is not None:
        entry["third_party"] = {"status": gx.status, "reason": gx.reason}
    elif rule.type in ("referential",) or (rule.type == "cross_field" and rule.params.get("op") == "!="):
        entry["third_party"] = {"status": "not_applicable", "reason": "cross-table and != rules run as governed SQL"}
    elif not gx_ready:
        entry["third_party"] = {"status": "BLOCKED" if components.probe("great_expectations")["importable"] is False else "disabled", "reason": "third-party adapter not used for this run"}
    checked, failed = chosen.get("checked_rows"), chosen.get("failed_rows")
    entry["checked_rows"], entry["failed_rows"] = checked, failed
    entry["null_rows"] = chosen.get("null_rows")
    if rule.type == "unique":
        entry["failed_groups"] = duck.get("failed_groups")
    if rule.type == "referential":
        entry["orphan_keys"] = duck.get("orphan_keys")
    entry["denominator"] = _denominator(rule, population, checked)
    entry["coverage"] = {"scope": "full", "rows_total": population, "rows_checked": checked, "sampled": False}
    if rule.type == "row_count":
        entry["status"] = "passed" if failed == 0 else "rule_failed"
        entry["observed_row_count"] = population
        if failed:
            entry["reasons"].append(f"row count {population} is outside the required range")
        return entry
    if population == 0:
        entry["reasons"].append("empty_table: no rows exist, so nothing was checked; a pass cannot be reported")
        entry["coverage"]["scope"] = "none"
        return entry
    if not checked:
        if rule.type == "not_null" and failed:
            entry["status"] = "rule_failed"
        else:
            entry["reasons"].append("no_rows_checked: every row is null for this rule, so nothing was checked")
            entry["coverage"]["scope"] = "none"
        return entry
    entry["status"] = "passed" if (failed or 0) <= rule.max_failed_rows else "rule_failed"
    if entry["status"] == "rule_failed":
        entry["reasons"].append(f"{failed} failing rows exceed the tolerance of {rule.max_failed_rows}")
    return entry


def _row_count_ok(rule: Rule, population: int) -> bool:
    low, high = rule.params["min"], rule.params["max"]
    return population >= low and (high is None or population <= high)


def _denominator(rule: Rule, population: int, checked: int | None) -> dict[str, Any]:
    text = {
        "not_null": "all rows of the table",
        "unique": "rows whose key columns are all non-null (null keys are not compared)",
        "value_set": "rows where the column is non-null",
        "range": "rows where the column is non-null",
        "not_blank": "rows where the text column is non-null",
        "cross_field": "rows where both columns are non-null",
        "referential": "child rows whose key is non-null (a null key is not an orphan)",
    }.get(rule.type, "table")
    return {"definition": text, "rows": checked, "table_rows": population}


def _gx_asset(
    session: AppSession,
    query: GovernedQuery,
    ruleset: RuleSet,
    asset: str,
    rules: list[Rule],
    population: int | None,
    options: QualityOptions,
    deadline: Deadline,
    worker: IsolatedWorker,
) -> GxAssetResult:
    result = GxAssetResult(asset, "completed", population=population, version=components.version_of("great_expectations"))
    if population is None:
        result.status, result.reason = "incomplete", "population unknown"
        return result
    non_count = [rule for rule in rules if rule.type != "row_count"]
    columns: list[str] = []
    for rule in non_count:
        for name in rule.columns():
            if name not in columns:
                columns.append(name)
    kinds_all = _kinds(ruleset, asset)
    if population > options.gx_max_rows:
        result.status = "skipped_over_budget"
        result.reason = f"{population} rows exceed the in-memory row budget of {options.gx_max_rows}; governed DuckDB aggregates are exact and cover the whole table"
        return result
    if columns and population > 0:
        pulled = _pull(query, asset, columns, population)
        result.pages, result.rows_read, result.evidence_ids = pulled["pages"], len(pulled["rows"]), pulled["evidence_ids"]
        if not pulled["complete"]:
            result.status, result.reason = "incomplete", pulled["reason"]
            return result
        rows = pulled["rows"]
        if any(isinstance(cell, str) and "[REDACTED]" in cell for row in rows for cell in row):
            result.status, result.reason = "incomplete", "data_redacted_in_transit: a value was altered by evidence redaction, so the table is not exactly what the gateway holds"
            return result
        result.input_sha256 = canonical_hash({"columns": columns, "rows": rows})
        gx_rows, gx_typed = rows, True
    else:
        columns = columns or []
        gx_rows, gx_typed = [], False
        result.input_sha256 = canonical_hash({"columns": columns, "rows": []})
    try:
        # Great Expectations cannot be interrupted in-process: it runs in the isolated child, which is killed at the deadline.
        result.per_rule = worker.call(
            "gx_asset",
            {
                "asset": asset,
                "rules": [{"rule_id": r.rule_id, "type": r.type, "asset": r.asset, "params": r.params, "severity": r.severity, "description": r.description, "max_failed_rows": r.max_failed_rows, "sample_columns": list(r.sample_columns)} for r in rules],
                "columns": columns,
                "rows": gx_rows,
                "kinds": kinds_all,
                "typed": gx_typed,
            },
        )
        deadline.check("great_expectations")
    except DeadlineExpired:
        result.status, result.reason = "incomplete", "deadline reached during third-party validation; the work was terminated and its result discarded"
    except IsolatedError as exc:
        if exc.code == "component_missing":
            result.status, result.reason = "blocked", f"{exc.details.get('component', 'great_expectations')} is not installed"
        else:
            result.status, result.reason = "error", f"{exc.code}: {exc.args[0] if exc.args else ''}"[:120]
    return result


def _pull(query: GovernedQuery, asset: str, columns: list[str], population: int) -> dict[str, Any]:
    """Every row of ``columns`` in a total order, in bounded pages. Complete only if the row count matches."""

    select = ", ".join(q(c) for c in columns)
    base = f"SELECT {select} FROM {table(asset)} ORDER BY {select}"
    evidence: list[str] = []
    probe = query.run_one(Statement(f"{base} LIMIT 50", label=f"gx_probe:{asset}"))
    if not probe.ok or not probe.rows:
        return {"complete": False, "reason": f"probe page failed: {probe.status} {probe.code or ''}".strip(), "rows": [], "pages": 0, "evidence_ids": evidence}
    per_row = max(8, len(json.dumps(probe.rows, separators=(",", ":"))) // len(probe.rows) + 2)
    size = max(20, min(1000, PAGE_BYTES_TARGET // per_row))
    pages_total = 0
    for _attempt in range(3):
        rows: list[list[Any]] = []
        evidence = []
        ok, reason = True, None
        offset = 0
        pages_total = 0
        while offset < population and ok:
            budget = max(1, min(8, (population - offset + size - 1) // size))
            statements = [Statement(f"{base} LIMIT {size} OFFSET {offset + i * size}", label=f"gx_page:{asset}") for i in range(budget)]
            for outcome in query.run(statements):
                pages_total += 1
                if outcome.evidence_id:
                    evidence.append(outcome.evidence_id)
                if not outcome.ok:
                    ok, reason = False, f"page failed: {outcome.status} {outcome.code or ''}".strip()
                    break
                if outcome.truncated:
                    ok, reason = False, "page truncated by the byte ceiling"
                    break
                rows.extend(outcome.rows)
            offset += budget * size
        if ok and len(rows) == population:
            return {"complete": True, "rows": rows, "pages": pages_total, "evidence_ids": evidence, "reason": None}
        if ok:
            return {"complete": False, "reason": f"rows read {len(rows)} differ from the governed row count {population} (table changed or paging error)", "rows": rows, "pages": pages_total, "evidence_ids": evidence}
        if reason and "truncated" in reason:
            size = max(10, size // 2)
            continue
        return {"complete": False, "reason": reason, "rows": rows, "pages": pages_total, "evidence_ids": evidence}
    return {"complete": False, "reason": "pages stayed truncated after reducing the page size", "rows": [], "pages": pages_total, "evidence_ids": evidence}
