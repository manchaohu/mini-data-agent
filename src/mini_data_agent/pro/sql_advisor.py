"""SQL Advisor (MDA-02 D).

Input: one DuckDB ``SELECT`` that the operator typed. The advisor never runs a statement the
kernel gate has not authorized, never executes a candidate the gate rejects, and never writes.

1. Gate. ``authorize_sql`` (the kernel allowlist) is applied to the original and to every
   candidate on its own. A write, a second statement, an external read, a hidden asset or an
   unsupported function is rejected without execution. A harmless ``SELECT`` over authorized
   assets that only uses syntax the gate does not support (for example ``AND``/``OR``, known
   limitation G1) gets static suggestions only.
2. Static analysis with SQLGlot: lint findings and rule-based rewrite candidates, including
   SQLGlot optimizer rules. An operator or model may add candidate text; it is untrusted.
3. Comparison on the bound snapshot, through the gateway: both ``DESCRIBE`` results must be
   complete and unambiguous (not truncated, plain unique case-insensitive names, bounded width),
   then the full result multiset (``GROUP BY`` over all columns of both results, NULLs and
   duplicates included) with an independent ``COUNT(*)`` of each side, and the row order when the
   original has a top-level ``ORDER BY``. Integers, DECIMAL, strings and dates are compared
   exactly; only DOUBLE/FLOAT/REAL columns use a rounding tolerance, and the report says whether
   the agreement was exact or only within that tolerance. A statement whose selection of rows is
   not provably deterministic (unordered or not provably total ``LIMIT``/``OFFSET`` in any layer,
   random or time dependent expressions) is never compared and never recommended.
   This proves equality on this snapshot. It is not a proof of equivalence on other data.
4. Plans and timing for equal candidates: ``EXPLAIN`` and repeated ``EXPLAIN ANALYZE`` in the
   read-only worker, alternating original and candidate, with a warm-up and raw timings.
   A speed-up is claimed only when every candidate timing is below every original timing.
"""

from __future__ import annotations

import re
import statistics
from dataclasses import dataclass, field
from typing import Any

import sqlglot
from sqlglot import exp

from mini_data_agent.app.deadline import Deadline
from mini_data_agent.app.session import AppSession
from mini_data_agent.fixtures import load_sealed_workspace
from mini_data_agent.policy import PolicyDenied, authorize_sql, load_policy
from mini_data_agent.pro import (
    STATUS_BUDGET,
    STATUS_COMPLETED,
    STATUS_NEEDS_VERIFICATION,
    STATUS_REJECTED,
    STATUS_RUN_ERROR,
)
from mini_data_agent.pro.query import KIND_ADVISOR, MIN_BATCH_SECONDS, GovernedQuery, Outcome, Statement
from mini_data_agent.pro.report import adapter_versions, attach_query_trail, finalize, new_report, new_run_id

MAX_SQL_CHARS = 4000
MAX_CANDIDATES = 6
REPEATS = 3
FLOAT_ROUND_DIGITS = 6
# Wider results are not compared: the DESCRIBE payload must fit the gateway byte ceiling completely and the
# comparison statements stay small. 64 columns is far above what a reviewed query returns.
MAX_COMPARE_COLUMNS = 64
_APPROX_TYPES = frozenset({"DOUBLE", "FLOAT", "REAL", "FLOAT4", "FLOAT8"})
_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_TIME = re.compile(r"Total Time:\s*([0-9.]+)s")

_WRITE_ROOTS = (exp.Insert, exp.Delete, exp.Update, exp.Create, exp.Drop, exp.Alter, exp.Copy, exp.Merge, exp.Command, exp.Use, exp.Set, exp.Pragma, exp.Attach, exp.Detach, exp.Transaction, exp.Commit, exp.Rollback)
_REJECT_CLASS = {
    "multi_statement": "multi_statement",
    "table_function": "external_read",
    "system_relation": "external_read",
    "relation_not_allowed": "hidden_or_unknown_asset",
    "invalid_identifier": "invalid_identifier",
    "recursive_cte": "unsupported_syntax",
    "unknown_function": "unsupported_syntax",
    "unsupported_syntax": "unsupported_syntax",
}
_GATE_UNSUPPORTED = frozenset({"unknown_function", "unsupported_syntax"})


@dataclass
class Candidate:
    candidate_id: str
    origin: str
    sql: str
    rationale: str
    risks: list[str] = field(default_factory=list)


def _scope(session: AppSession):
    _db, manifest, policy_doc = load_sealed_workspace(session.root)
    policy = load_policy(policy_doc)
    return policy, policy.scope(str(manifest["scope_id"]))


def _schema_dict(scope: Any) -> dict[str, Any]:
    out: dict[str, dict[str, dict[str, str]]] = {}
    for asset in scope.assets:
        out.setdefault(asset.schema, {})[asset.name] = {c.name: c.type_name for c in asset.columns}
    return out


def classify_gate(policy: Any, scope: Any, sql: str) -> tuple[str | None, str | None]:
    """(normalized SQL, None) when authorized, else (None, rejection class)."""

    try:
        return authorize_sql(policy, scope, sql), None
    except PolicyDenied as exc:
        return None, exc.reason


def _static_only_ok(sql: str, scope: Any) -> tuple[exp.Expression | None, str | None]:
    """Parse a statement the gate cannot run. Static advice is allowed only for a plain SELECT over authorized tables."""

    try:
        statements = [s for s in sqlglot.parse(sql, read="duckdb") if s is not None]
    except Exception:  # noqa: BLE001
        return None, "unparseable"
    if len(statements) != 1:
        return None, "multi_statement"
    tree = statements[0]
    if isinstance(tree, _WRITE_ROOTS) or any(isinstance(n, _WRITE_ROOTS) for n in tree.walk()):
        return None, "write_or_command"
    if not isinstance(tree, (exp.Select, exp.Union)):
        return None, "not_a_select"
    allowed = {(a.schema.lower(), a.name.lower()) for a in scope.assets}
    ctes = {c.alias_or_name.lower() for c in tree.find_all(exp.CTE)}
    for table in tree.find_all(exp.Table):
        if not isinstance(table.this, exp.Identifier):
            return None, "external_read"
        name = table.name.lower()
        schema = (table.args.get("db").name.lower() if table.args.get("db") else "main")
        if schema == "main" and name in ctes and not table.args.get("db"):
            continue
        if (schema, name) not in allowed:
            return None, "hidden_or_unknown_asset"
    for func in tree.find_all(exp.Anonymous):
        if str(func.name).lower().startswith(("read_", "duckdb_", "pragma_", "glob")):
            return None, "external_read"
    return tree, None


# ----------------------------------------------------------------- static findings


def lint(tree: exp.Expression) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []

    def add(rule: str, severity: str, message: str, node: exp.Expression | None = None) -> None:
        findings.append({"rule": rule, "severity": severity, "message": message, "snippet": (node.sql(dialect="duckdb")[:120] if node is not None else None)})

    for select in tree.find_all(exp.Select):
        for proj in select.expressions:
            if isinstance(proj, exp.Star) or (isinstance(proj, exp.Column) and isinstance(proj.this, exp.Star)):
                add("select_star", "info", "SELECT * returns every column; list the columns you need so the engine reads less and the result shape is stable", proj)
                break
        if select.args.get("distinct") and select.args.get("group"):
            group_sql = {g.sql() for g in select.args["group"].expressions}
            if all(p.unalias().sql() in group_sql for p in select.expressions if not isinstance(p.unalias(), exp.AggFunc)):
                add("distinct_with_group_by", "info", "DISTINCT is redundant when every selected column is a GROUP BY key", select)
        join_nodes = select.args.get("joins") or []
        for join in join_nodes:
            if not join.args.get("on") and not join.args.get("using") and str(join.args.get("kind") or "").upper() != "CROSS" and not join.args.get("method"):
                add("join_without_condition", "warning", "a JOIN without ON/USING multiplies rows (cartesian product)", join)
            if str(join.args.get("kind") or "").upper() == "CROSS":
                add("cross_join", "warning", "CROSS JOIN multiplies rows; make sure that is intended", join)
        having = select.args.get("having")
        if having is not None and not list(having.find_all(exp.AggFunc)):
            add("having_without_aggregate", "info", "this HAVING condition uses no aggregate; filtering with WHERE before grouping reads fewer rows", having)
        order = select.args.get("order")
        parent = select.parent
        if order is not None and isinstance(parent, (exp.Subquery, exp.CTE)) and select.args.get("limit") is None and select.args.get("offset") is None:
            add("order_by_in_subquery", "info", "ORDER BY inside a subquery without LIMIT has no effect on the final result and costs a sort", order)
    for node in tree.find_all(exp.Not):
        if isinstance(node.this, exp.In) and node.this.args.get("query") is not None:
            add("not_in_subquery", "warning", "NOT IN (subquery) returns no rows if the subquery produces any NULL; NOT EXISTS has different NULL behavior", node)
    for node in tree.find_all(exp.Union):
        if node.args.get("distinct", True):
            add("union_distinct", "info", "UNION removes duplicates and sorts or hashes the whole result; UNION ALL is cheaper when the branches cannot overlap", node)
    for where in tree.find_all(exp.Where):
        for cmp in where.find_all(exp.EQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.NEQ):
            for side in (cmp.this, cmp.args.get("expression")):
                if isinstance(side, (exp.Lower, exp.Upper, exp.Trim, exp.Cast, exp.Abs, exp.Round, exp.Length)) and side.find(exp.Column):
                    add("function_on_filter_column", "info", "a function wraps a column in a filter; comparing the raw column lets the engine use min/max pruning", cmp)
                    break
    for reason in determinism(tree)["reasons"]:
        if reason["code"] == "limit_without_order_by":
            add("limit_without_order_by", "warning", f"LIMIT without ORDER BY ({reason['where']}) returns an unspecified set of rows; the result is not repeatable and cannot be compared")
        elif reason["code"] == "unprovable_selection_order":
            add("unstable_row_selection", "warning", f"{reason['message']} ({reason['where']})")
        else:
            add("nondeterministic_expression", "warning", f"{reason['message']}; the result is not repeatable and cannot be compared")
    return findings


_TIME_FUNCS = frozenset({"now", "today", "current_date", "current_time", "current_timestamp", "get_current_timestamp", "get_current_time", "localtimestamp", "localtime", "transaction_timestamp", "statement_timestamp", "clock_timestamp"})
_RANDOM_FUNCS = frozenset({"random", "uuid", "gen_random_uuid", "uuidv4", "uuidv7", "setseed", "nextval", "currval", "rand"})
_NONDET_NODES = tuple(getattr(exp, n) for n in ("Rand", "Uuid", "CurrentDate", "CurrentTimestamp", "CurrentTime", "CurrentDatetime", "TableSample") if hasattr(exp, n))
_ORDER_DEPENDENT_AGGS = tuple(getattr(exp, n) for n in ("AnyValue", "First", "Last", "ArrayAgg", "GroupConcat") if hasattr(exp, n))
_UNORDERED_WINDOW_FUNCS = tuple(getattr(exp, n) for n in ("RowNumber", "Rank", "DenseRank", "Lead", "Lag", "FirstValue", "LastValue", "NthValue") if hasattr(exp, n))


def _identity(node: exp.Expression) -> str:
    """Case-insensitive identity of an expression with table qualifiers removed."""

    copy = node.copy()
    for col in list(copy.find_all(exp.Column)):
        col.set("table", None)
        col.set("db", None)
        col.set("catalog", None)
    return copy.sql(dialect="duckdb").lower()


def _query_body(node: exp.Expression) -> exp.Expression | None:
    """The first SELECT whose projections name the result columns of ``node``."""

    seen = 0
    while node is not None and seen < 50:
        seen += 1
        if isinstance(node, exp.Select):
            return node
        if isinstance(node, exp.Subquery):
            node = node.this
        elif isinstance(node, exp.SetOperation):
            node = node.args.get("this")
        else:
            return None
    return None


def _aggregate_in(select: exp.Select) -> bool:
    for proj in select.expressions:
        for agg in proj.find_all(exp.AggFunc):
            if agg.find_ancestor(exp.Window) is None:
                return True
    return False


def _order_covers(layer: exp.Expression) -> bool:
    """True only when the layer's ORDER BY provably gives every result row (or every group) a distinct position.

    Provable means: every projected expression (or, for GROUP BY, every group key) appears as an ORDER BY key,
    by output alias, by ordinal or by expression text. ``*`` and anything else the check cannot see through
    count as not provable.
    """

    order = layer.args.get("order")
    body = _query_body(layer)
    if order is None or body is None:
        return False
    projections = list(body.expressions)
    if not projections or any(isinstance(p, exp.Star) or (isinstance(p, exp.Column) and isinstance(p.this, exp.Star)) for p in projections):
        return False

    def proj_ids(p: exp.Expression) -> set[str]:
        return {_identity(p.unalias()), p.alias_or_name.lower()} - {""}

    def resolve(expr: exp.Expression) -> set[str]:
        ids = {_identity(expr)}
        if isinstance(expr, exp.Literal) and not expr.is_string and expr.name.isdigit():
            at = int(expr.name)
            if 1 <= at <= len(projections):
                ids |= proj_ids(projections[at - 1])
        elif isinstance(expr, exp.Column) and not expr.args.get("table"):
            for p in projections:
                if p.alias_or_name.lower() == expr.name.lower():
                    ids |= proj_ids(p)
        return ids

    keys: set[str] = set()
    for ordered in order.expressions:
        keys |= resolve(ordered.this if isinstance(ordered, exp.Ordered) else ordered)
    if isinstance(body, exp.Select) and body.args.get("group") is not None and not body.args.get("distinct"):
        g = body.args["group"]
        if g.args.get("all") or g.args.get("rollup") or g.args.get("cube") or g.args.get("grouping_sets"):
            return False
        return bool(g.expressions) and all(resolve(item) & keys for item in g.expressions)
    return all(proj_ids(p) & keys for p in projections)


def _where(node: exp.Expression, top: exp.Expression) -> str:
    if node is top:
        return "main query"
    if node.find_ancestor(exp.CTE) is not None:
        return "a CTE"
    if isinstance(node.parent, exp.SetOperation) or isinstance(node, exp.SetOperation):
        return "a set operation branch"
    return "a subquery"


def determinism(tree: exp.Expression) -> dict[str, Any]:
    """Is the set of selected rows (and the shown order) repeatable? Every layer is checked, not only the top one.

    A layer with LIMIT/OFFSET, the main query included, needs an ORDER BY that provably covers every selected value, or it
    must be a single-row aggregate or ``LIMIT 0``. Otherwise tied rows at the cut can be selected differently on each
    execution, even on the same snapshot, and the statement is not repeatable (no comparison, no recommendation).
    Random, time dependent, sampling and order dependent expressions make the result unrepeatable too.
    Only an ORDER BY without any cut keeps ``order_ties_possible``: the rows are the same, only their order among
    tied rows is undefined.
    """

    reasons: list[dict[str, str]] = []
    ties = False
    for node in tree.walk():
        if isinstance(node, (exp.Select, exp.SetOperation, exp.Subquery)) and (node.args.get("limit") is not None or node.args.get("offset") is not None):
            body = _query_body(node)
            single_row = isinstance(body, exp.Select) and body.args.get("group") is None and _aggregate_in(body) and not body.args.get("distinct")
            limit = node.args.get("limit")
            zero = limit is not None and getattr(limit, "expression", None) is not None and str(limit.expression.sql()).strip() == "0"
            if single_row or zero:
                continue
            where = _where(node, tree)
            if node.args.get("order") is None and not (isinstance(node, exp.Subquery) and node.this is not None and node.this.args.get("order") is not None):
                reasons.append({"code": "limit_without_order_by", "where": where, "message": ("LIMIT" if node.args.get("limit") is not None else "OFFSET") + " without ORDER BY"})
            elif not _order_covers(node):
                reasons.append({"code": "unprovable_selection_order", "where": where, "message": "LIMIT/OFFSET after an ORDER BY that does not provably order every selected value, so tied rows may be selected differently on each execution, even on this same snapshot"})
    for node in tree.walk():
        if isinstance(node, _NONDET_NODES):
            reasons.append({"code": "nondeterministic_expression", "where": "expression", "message": f"{node.sql(dialect='duckdb')[:40]} is not deterministic"})
        elif isinstance(node, exp.Anonymous) and str(node.name).lower() in (_TIME_FUNCS | _RANDOM_FUNCS):
            reasons.append({"code": "nondeterministic_expression", "where": "expression", "message": f"{str(node.name).upper()}() is not deterministic"})
        elif isinstance(node, exp.Column) and node.name.lower() in _TIME_FUNCS and not node.args.get("table") and node.name.lower().startswith("current_"):
            reasons.append({"code": "nondeterministic_expression", "where": "expression", "message": f"{node.name.upper()} is not deterministic"})
        elif isinstance(node, _ORDER_DEPENDENT_AGGS) and node.find(exp.Order) is None and node.find_ancestor(exp.Window) is None:
            reasons.append({"code": "nondeterministic_expression", "where": "expression", "message": f"{type(node).__name__.upper()} without an ordering depends on row order"})
        elif isinstance(node, exp.Window) and isinstance(node.this, _UNORDERED_WINDOW_FUNCS) and node.args.get("order") is None:
            reasons.append({"code": "nondeterministic_expression", "where": "expression", "message": f"{type(node.this).__name__.upper()} OVER without ORDER BY depends on row order"})
    # a plain ordered result without LIMIT: only the order among tied rows is undefined
    top_order = tree.args.get("order")
    cut = tree.args.get("limit") is not None or tree.args.get("offset") is not None
    if top_order is not None and not cut and not _order_covers(tree):
        ties = True
    return {
        "top_level_order_by": top_order is not None,
        "top_level_limit": tree.args.get("limit") is not None or tree.args.get("offset") is not None,
        "repeatable": not reasons,
        "order_sensitive": top_order is not None,
        "order_ties_possible": bool(ties),
        "reasons": reasons,
    }


# ----------------------------------------------------------------- candidates


def _exists_from_in(in_node: exp.In, negate: bool) -> exp.Expression | None:
    sub = in_node.args.get("query")
    if not isinstance(sub, exp.Subquery) or not isinstance(sub.this, exp.Select) or len(sub.this.expressions) != 1:
        return None
    inner = sub.this.copy()
    proj = inner.expressions[0]
    name = proj.alias_or_name
    if not name or not _IDENT.fullmatch(name):
        inner.set("expressions", [exp.alias_(proj.unalias(), "_v")])
        name = "_v"
    derived = exp.Subquery(this=inner, alias=exp.TableAlias(this=exp.to_identifier("_s")))
    probe = exp.select("1").from_(derived).where(exp.EQ(this=exp.column(name, table="_s"), expression=in_node.this.copy()))
    node: exp.Expression = exp.Exists(this=probe)
    return exp.Not(this=node) if negate else node


def rule_candidates(tree: exp.Expression, scope: Any) -> list[Candidate]:
    out: list[Candidate] = []

    def emit(rule_id: str, rationale: str, new_tree: exp.Expression, risks: list[str] | None = None) -> None:
        text = new_tree.sql(dialect="duckdb")
        out.append(Candidate(rule_id, f"rule:{rule_id}", text, rationale, list(risks or [])))

    # The outer expression of IN is moved into a subquery, so its columns must be table-qualified first.
    try:
        from sqlglot.optimizer.qualify import qualify

        qtree = qualify(tree.copy(), schema=_schema_dict(scope), dialect="duckdb", validate_qualify_columns=True)
    except Exception:  # noqa: BLE001 - without qualification the IN rewrites are skipped
        qtree = None
    # IN (subquery) -> EXISTS
    for index, in_node in enumerate(list(qtree.find_all(exp.In)) if qtree is not None else []):
        if in_node.args.get("query") is None or isinstance(in_node.parent, exp.Not):
            continue
        replacement = _exists_from_in(in_node, False)
        if replacement is not None:
            copy = qtree.copy()
            target = list(copy.find_all(exp.In))[index]
            target.replace(replacement)
            emit("in_to_exists", "IN (subquery) rewritten as a correlated EXISTS over the wrapped subquery; same result in a filter, including NULLs", copy)
            break
    # NOT IN (subquery) -> NOT EXISTS (not equivalent when the subquery can return NULL)
    for node in (qtree.find_all(exp.Not) if qtree is not None else []):
        if isinstance(node.this, exp.In) and node.this.args.get("query") is not None:
            replacement = _exists_from_in(node.this, True)
            if replacement is not None:
                copy = qtree.copy()
                for target in copy.find_all(exp.Not):
                    if isinstance(target.this, exp.In) and target.this.args.get("query") is not None:
                        target.replace(replacement)
                        break
                emit(
                    "not_in_to_not_exists",
                    "NOT IN (subquery) rewritten as NOT EXISTS; faster in many engines",
                    copy,
                    ["NOT IN and NOT EXISTS differ when the subquery returns a NULL: the rewrite is only safe if the compared column cannot be NULL"],
                )
            break
    # UNION -> UNION ALL
    unions = [u for u in tree.find_all(exp.Union) if u.args.get("distinct", True)]
    if unions:
        copy = tree.copy()
        for u in copy.find_all(exp.Union):
            u.set("distinct", False)
        emit("union_to_union_all", "UNION replaced by UNION ALL to skip the duplicate removal", copy, ["valid only if no row can appear in both branches or within one branch; the snapshot comparison decides for this data"])
    # redundant DISTINCT with GROUP BY
    for select in tree.find_all(exp.Select):
        if select.args.get("distinct") and select.args.get("group"):
            copy = tree.copy()
            for s in copy.find_all(exp.Select):
                if s.args.get("distinct") and s.args.get("group"):
                    s.set("distinct", None)
            emit("drop_redundant_distinct", "DISTINCT removed because the selected columns are the GROUP BY keys", copy)
            break
    # HAVING without aggregate -> WHERE
    for select in tree.find_all(exp.Select):
        having = select.args.get("having")
        if having is not None and not list(having.find_all(exp.AggFunc)) and select.args.get("where") is None and not select.find(exp.Subquery):
            copy = tree.copy()
            for s in copy.find_all(exp.Select):
                h = s.args.get("having")
                if h is not None and not list(h.find_all(exp.AggFunc)) and s.args.get("where") is None:
                    s.set("where", exp.Where(this=h.this.copy()))
                    s.set("having", None)
                    break
            emit("having_to_where", "a HAVING condition without aggregates moved to WHERE so rows are filtered before grouping", copy)
            break
    # ORDER BY in a subquery without LIMIT
    for select in tree.find_all(exp.Select):
        parent = select.parent
        if select.args.get("order") is not None and isinstance(parent, (exp.Subquery, exp.CTE)) and select.args.get("limit") is None:
            copy = tree.copy()
            for s in copy.find_all(exp.Select):
                if s.args.get("order") is not None and isinstance(s.parent, (exp.Subquery, exp.CTE)) and s.args.get("limit") is None:
                    s.set("order", None)
            emit("drop_subquery_order_by", "ORDER BY inside a subquery without LIMIT cannot change the final multiset", copy)
            break
    # SQLGlot optimizer rules (schema aware)
    try:
        import sqlglot.optimizer as opt
        from sqlglot.optimizer import optimize

        rules = (
            opt.qualify.qualify,
            opt.pushdown_projections.pushdown_projections,
            opt.unnest_subqueries.unnest_subqueries,
            opt.pushdown_predicates.pushdown_predicates,
            opt.merge_subqueries.merge_subqueries,
            opt.eliminate_joins.eliminate_joins,
            opt.eliminate_ctes.eliminate_ctes,
            opt.simplify.simplify,
        )
        optimized = optimize(tree.copy(), schema=_schema_dict(scope), dialect="duckdb", rules=rules)
        emit("sqlglot_optimizer", "SQLGlot optimizer rules: qualify and expand columns, push down projections and predicates, unnest subqueries, merge subqueries, drop unused joins and CTEs", optimized)
    except Exception:  # noqa: BLE001 - an optimizer limitation only removes this candidate
        pass
    return out


# ----------------------------------------------------------------- comparison SQL


def _approximate(type_name: str) -> bool:
    """Only declared floating-point types are compared within a tolerance; DECIMAL, integers and the rest are exact."""

    return str(type_name).strip().upper() in _APPROX_TYPES


def approximate_columns(columns: list[dict[str, str]]) -> list[str]:
    return [c["name"] for c in columns if _approximate(c["type"])]


def _markers(columns: list[dict[str, str]]) -> dict[str, str]:
    """Internal aliases that cannot collide with a result column, whatever its name or case."""

    taken = {c["name"].lower() for c in columns}

    def pick(base: str) -> str:
        name, n = base, 0
        while name.lower() in taken:
            n += 1
            name = f"{base}{n}"
        taken.add(name.lower())
        return name

    return {"l": pick("_mda_l"), "r": pick("_mda_r"), "lc": pick("left_count"), "rc": pick("right_count")}


def _select_list(columns: list[dict[str, str]], *, exact: bool = False) -> str:
    parts = []
    for item in columns:
        ref = f'"{item["name"]}"'
        if not exact and _approximate(item["type"]):
            parts.append(f'ROUND({ref}, {FLOAT_ROUND_DIGITS}) AS {ref}')
        else:
            parts.append(f"{ref} AS {ref}")
    return ", ".join(parts)


def comparison_sql(original: str, candidate: str, columns: list[dict[str, str]], *, differing_limit: int | None = None, exact: bool = False) -> str:
    """Multiset comparison of two statements. Side markers are chosen so they differ from every result column."""

    m = _markers(columns)
    names = ", ".join(f'"{c["name"]}"' for c in columns)
    left = f'SELECT {_select_list(columns, exact=exact)}, 1 AS "{m["l"]}", 0 AS "{m["r"]}" FROM ({original}) AS a'
    right = f'SELECT {_select_list(columns, exact=exact)}, 0 AS "{m["l"]}", 1 AS "{m["r"]}" FROM ({candidate}) AS b'
    grouped = f'SELECT {names}, SUM("{m["l"]}") AS "{m["l"]}", SUM("{m["r"]}") AS "{m["r"]}" FROM ({left} UNION ALL {right}) AS u GROUP BY {names}'
    if differing_limit is not None:
        return f'SELECT {names}, "{m["l"]}" AS "{m["lc"]}", "{m["r"]}" AS "{m["rc"]}" FROM ({grouped}) AS g WHERE "{m["l"]}" <> "{m["r"]}" ORDER BY {names} LIMIT {differing_limit}'
    return (
        f'SELECT COUNT(*) AS groups_total, COALESCE(SUM(CASE WHEN "{m["l"]}" <> "{m["r"]}" THEN 1 ELSE 0 END), 0) AS differing_groups, '
        f'COALESCE(SUM("{m["l"]}"), 0) AS left_rows, COALESCE(SUM("{m["r"]}"), 0) AS right_rows, '
        f'COALESCE(SUM(CASE WHEN "{m["l"]}" <> "{m["r"]}" THEN ABS("{m["l"]}" - "{m["r"]}") ELSE 0 END), 0) AS differing_rows FROM ({grouped}) AS g'
    )


def count_sql(sql: str) -> str:
    """Independent row count of one statement; it does not depend on any column of the result."""

    return f"SELECT COUNT(*) AS n FROM ({sql}) AS t"


def schema_problem(outcome: Outcome) -> str | None:
    """Why a DESCRIBE result cannot be used for a comparison, or None.

    The comparison needs the complete, unambiguous column list. A truncated list, a count that does not
    match what was returned, a name that is not a plain identifier, two names that differ only by case
    (DuckDB compares identifiers case-insensitively) or a very wide result are refused instead of guessed.
    """

    payload = outcome.payload or {}
    columns = payload.get("columns")
    if not outcome.ok or not isinstance(columns, list):
        return f"result schema unavailable: {outcome.status} {outcome.code or ''}".strip()
    if outcome.truncated or payload.get("truncated"):
        return f"the DESCRIBE result is truncated ({len(columns)} columns shown); the column list is not complete, so no comparison is made"
    returned = payload.get("returned_rows")
    if isinstance(returned, int) and returned != len(columns):
        return f"the DESCRIBE result is inconsistent ({returned} rows reported, {len(columns)} columns present)"
    if not columns:
        return "the statement returns no columns"
    if len(columns) > MAX_COMPARE_COLUMNS:
        return f"the result has {len(columns)} columns; results wider than {MAX_COMPARE_COLUMNS} columns are not compared"
    seen: set[str] = set()
    for item in columns:
        name, kind = (item or {}).get("name"), (item or {}).get("type")
        if not isinstance(name, str) or not isinstance(kind, str) or not kind:
            return "the DESCRIBE result has a column without a usable name or type"
        if not _IDENT.fullmatch(name):
            return "result columns need plain aliases (name them with AS) before candidates can be compared"
        if name.lower() in seen:
            return "result column names repeat or differ only by letter case; give every column a distinct alias"
        seen.add(name.lower())
    return None


def _normalize_rows(rows: list[list[Any]], columns: list[str], approx: list[str]) -> list[list[Any]]:
    index = [i for i, name in enumerate(columns) if name in approx]
    if not index:
        return [list(r) for r in rows]
    out = []
    for row in rows:
        row = list(row)
        for i in index:
            if isinstance(row[i], float):
                row[i] = round(row[i], FLOAT_ROUND_DIGITS)
        out.append(row)
    return out


def _timing(outcome: Outcome) -> float | None:
    payload = outcome.payload or {}
    text = str(payload.get("plan_text") or "")
    match = _TIME.search(text)
    if match:
        return round(float(match.group(1)) * 1000, 3)
    value = payload.get("worker_elapsed_ms")
    return float(value) if isinstance(value, (int, float)) else None


def _plan_signature(text: str) -> str:
    return re.sub(r"[\d,.]+", "#", re.sub(r"\s+", " ", text))


# ----------------------------------------------------------------- the run


def _out_of_time(query: GovernedQuery, stage: str) -> bool:
    """True when no new governed work may start; the refusal is recorded on the shared deadline."""

    d = query.deadline
    if d.expired() or d.remaining() <= MIN_BATCH_SECONDS:
        d.note(stage)
        return True
    return False


def _stopped(outcome: Outcome) -> str:
    """Budget and verification stops are incomplete evidence, not failures of the statement."""

    return "incomplete" if outcome.status in ("budget_exhausted", "needs_verification") else "run_error"


def _reasons_text(det: dict[str, Any]) -> str:
    return "; ".join(f"{r['message']} ({r['where']})" for r in det["reasons"]) or "not repeatable"


def _close(session: AppSession, report: dict[str, Any], query: GovernedQuery, persist: bool) -> dict[str, Any]:
    # The report verdict says whether ANY candidate was equal (the optimizer's own normalization often is); this map says which.
    report["candidate_verdicts"] = {c["candidate_id"]: c["verdict"] for c in report.get("candidates", [])}
    attach_query_trail(report, query)
    if query.deadline.as_dict()["expired"]:  # expired at any point (refused work, abandoned work or the clock itself): never completed
        report["status"] = STATUS_BUDGET
        if report.get("verdict") not in ("rejected",):
            report["verdict"] = "partial_deadline"
        report["recommendation"] = {"action": "keep_original", "why": "the operation deadline was reached before every check finished; nothing is shown as established"}
        report["limitations"].append(f"operation deadline reached at {query.deadline.expired_at or 'the end of the run'}: partial result, not complete")
    return finalize(session, report, persist=persist)


def run_advisor(
    session: AppSession,
    sql: str,
    *,
    extra_candidates: list[dict[str, Any]] | None = None,
    extra_label: str | None = None,
    measure: bool = True,
    repeats: int = REPEATS,
    persist: bool = True,
    statement_budget: int = 140,
    deadline: Deadline | None = None,
) -> dict[str, Any]:
    deadline = deadline or Deadline.for_session(session)
    run_id = new_run_id()
    report = new_report("sql_advisor", session, run_id=run_id, title="SQL Advisor")
    report["adapters"] = adapter_versions("duckdb", "sqlglot")
    report["limitations"] = [
        "Equivalence is checked on this snapshot only (complete column names and types, the full result multiset with independent row counts, and row order when ORDER BY is present). It is not a proof for other data.",
        "Integers, DECIMAL, strings and dates are compared exactly. Only DOUBLE/FLOAT/REAL columns are compared within a rounding tolerance, and the report says when agreement is only within that tolerance.",
        "Timings come from EXPLAIN ANALYZE in the read-only worker; they vary with machine load and are not a benchmark.",
    ]
    report["parameters"] = {
        "repeats": repeats,
        "warmup_runs": 1,
        "float_compare": f"exact for integers, DECIMAL and other types; ROUND(x, {FLOAT_ROUND_DIGITS}) before grouping only for DOUBLE/FLOAT/REAL columns",
        "max_candidates": MAX_CANDIDATES,
        "max_compare_columns": MAX_COMPARE_COLUMNS,
        "statement_budget": statement_budget,
    }
    if not isinstance(sql, str) or not sql.strip() or len(sql) > MAX_SQL_CHARS:
        report.update(status=STATUS_REJECTED, verdict="rejected", reason=f"the statement must be 1 to {MAX_SQL_CHARS} characters")
        return finalize(session, report, persist=persist)
    policy, scope = _scope(session)
    report["original"] = {"sql": sql.strip()}
    normalized, denied = classify_gate(policy, scope, sql)
    if denied is not None:
        return _gate_rejection(session, report, sql, scope, denied, persist)
    tree = sqlglot.parse_one(normalized, read="duckdb")
    report["original"]["normalized_sql"] = normalized
    report["original"]["static_findings"] = lint(tree)
    det = determinism(tree)
    report["original"]["determinism"] = det
    candidates = rule_candidates(tree, scope)
    for index, item in enumerate((extra_candidates or [])[:MAX_CANDIDATES]):
        text = item.get("sql")
        if isinstance(text, str) and text.strip():
            candidates.append(Candidate(f"supplied_{index + 1}", item.get("origin") or f"supplied:{extra_label or 'operator'}", text.strip(), str(item.get("rationale") or "")[:300], list(item.get("risks") or [])))
    seen: set[str] = {normalized}
    unique: list[Candidate] = []
    for c in candidates:
        key = re.sub(r"\s+", " ", c.sql).strip()
        if key in seen:
            continue
        seen.add(key)
        unique.append(c)
    unique = unique[:MAX_CANDIDATES]
    query = GovernedQuery(session, statement_budget=statement_budget, kind=KIND_ADVISOR, deadline=deadline)

    def not_compared(reason: str) -> list[dict[str, Any]]:
        return [{"candidate_id": c.candidate_id, "origin": c.origin, "sql": c.sql, "rationale": c.rationale, "risks": c.risks, "verdict": "not_compared", "reason": reason} for c in unique]

    if not det["repeatable"]:
        why = _reasons_text(det)
        report["original"]["comparison_refused"] = f"the original result is not repeatable ({why}), so no candidate can be shown equal"
        report["candidates"] = not_compared(f"the original is not repeatable ({why})")
        for item in report["candidates"]:
            item["risks"] = item["risks"] + [r["message"] for r in det["reasons"]]
        report.update(status=STATUS_NEEDS_VERIFICATION, verdict="not_repeatable", recommendation=_recommend([]))
        return _close(session, report, query, persist)
    described = query.run_one(Statement(normalized, tool="plan_query", mode="describe", label="describe:original"))
    problem = schema_problem(described)
    if problem is not None:
        if not described.ok:
            report.update(status=STATUS_RUN_ERROR if described.status != "rejected" else STATUS_REJECTED, verdict="not_completed", reason=f"original {problem}")
        else:
            report.update(status=STATUS_NEEDS_VERIFICATION, verdict="cannot_compare", reason=problem)
        report["original"]["result_columns"] = (described.payload or {}).get("columns") if described.ok else None
        report["candidates"] = not_compared(problem)
        return _close(session, report, query, persist)
    columns = described.payload["columns"]
    report["original"]["result_columns"] = columns
    counted = query.run_one(Statement(count_sql(normalized), label="count:original"))
    if not counted.complete or len(counted.rows) != 1 or not isinstance(counted.rows[0][0], int):
        reason = f"independent row count of the original did not complete: {counted.status} {counted.code or ''}".strip()
        report.update(status=STATUS_NEEDS_VERIFICATION, verdict="not_completed", reason=reason)
        report["candidates"] = not_compared(reason)
        return _close(session, report, query, persist)
    original_rows = int(counted.rows[0][0])
    report["original"]["row_count"] = {"value": original_rows, "evidence_id": counted.evidence_id, "method": "SELECT COUNT(*) over the statement, independent of the comparison"}
    results: list[dict[str, Any]] = []
    for candidate in unique:
        if _out_of_time(query, "advisor_candidates"):
            results.append({"candidate_id": candidate.candidate_id, "origin": candidate.origin, "sql": candidate.sql, "rationale": candidate.rationale, "risks": candidate.risks, "verdict": "not_compared", "reason": "the operation deadline was reached before this candidate was checked"})
            continue
        results.append(_evaluate(query, policy, scope, normalized, columns, det, original_rows, candidate))
    report["candidates"] = results
    equal = [r for r in results if r["verdict"] == "equivalent_on_snapshot"]
    if measure and equal and not _out_of_time(query, "advisor_measurement"):
        original_plan = _original_measurement(query, normalized, repeats)
        for r in equal:
            _candidate_plan(query, r)
        measure_pairs(query, normalized, [(r, r["normalized_sql"]) for r in equal], original_plan["timing_ms"], repeats)
        report["original"]["plan"] = original_plan["plan"]
        report["original"]["timing_ms"] = original_plan["timing_ms"]
        for r in equal:
            r["performance"] = _performance(original_plan["timing_ms"]["runs"], r["timing_ms"]["runs"])
            same_plan = _plan_signature(str(original_plan["plan"].get("explain") or "")) == _plan_signature(str((r.get("plan") or {}).get("explain") or ""))
            r["performance"]["same_physical_plan_shape"] = same_plan
    report["recommendation"] = _recommend(results)
    statuses = {r["verdict"] for r in results}
    report["verdict"] = "candidate_equivalent_on_snapshot" if "equivalent_on_snapshot" in statuses else ("no_candidate" if not results else "no_equivalent_candidate")
    report["status"] = STATUS_COMPLETED
    if any(r["verdict"] in ("incomplete", "run_error", "not_compared") for r in results):
        report["status"] = STATUS_NEEDS_VERIFICATION
    return _close(session, report, query, persist)


def _gate_rejection(session: AppSession, report: dict[str, Any], sql: str, scope: Any, reason: str, persist: bool) -> dict[str, Any]:
    kind = _REJECT_CLASS.get(reason, "unsupported_syntax")
    report["gate"] = {"decision": "denied", "reason": reason, "class": kind, "executed": False}
    if reason in _GATE_UNSUPPORTED:
        tree, why = _static_only_ok(sql, scope)
        if tree is not None:
            report.update(
                status=STATUS_NEEDS_VERIFICATION,
                verdict="static_only",
                reason="the kernel SQL gate does not support part of this statement, so nothing was executed; static findings only",
            )
            report["original"]["static_findings"] = lint(tree)
            report["original"]["determinism"] = determinism(tree)
            report["candidates"] = []
            report["limitations"].append("Known limitation G1: the kernel gate rejects AND/OR and functions outside its allowlist; the advisor does not widen the gate.")
            return finalize(session, report, persist=persist)
        kind = why or kind
        report["gate"]["class"] = kind
    report.update(status=STATUS_REJECTED, verdict="rejected", reason=f"rejected by the kernel SQL gate ({reason}); nothing was executed and no advice is given for this class")
    return finalize(session, report, persist=persist)


def _evaluate(query: GovernedQuery, policy: Any, scope: Any, original: str, columns: list[dict[str, str]], det: dict[str, Any], original_rows: int, candidate: Candidate) -> dict[str, Any]:
    base: dict[str, Any] = {"candidate_id": candidate.candidate_id, "origin": candidate.origin, "sql": candidate.sql, "rationale": candidate.rationale, "risks": candidate.risks}
    normalized, denied = classify_gate(policy, scope, candidate.sql)
    if denied is not None:
        return {**base, "verdict": "rejected", "reason": f"the kernel SQL gate rejected the candidate ({denied}); it was not executed"}
    base["normalized_sql"] = normalized
    cand_tree = sqlglot.parse_one(normalized, read="duckdb")
    cand_det = determinism(cand_tree)
    base["determinism"] = {k: cand_det[k] for k in ("repeatable", "order_ties_possible")}
    if not cand_det["repeatable"]:
        return {**base, "verdict": "rejected", "reason": f"the candidate is not repeatable ({_reasons_text(cand_det)}), so it cannot be shown equal"}
    schema = query.run_one(Statement(normalized, tool="plan_query", mode="describe", label=f"describe:{candidate.candidate_id}"))
    problem = schema_problem(schema)
    if problem is not None:
        return {**base, "verdict": _stopped(schema) if not schema.ok else "incomplete", "reason": f"candidate: {problem}"}
    cand_columns = (schema.payload or {}).get("columns") or []
    if [(c["name"], c["type"]) for c in cand_columns] != [(c["name"], c["type"]) for c in columns]:
        return {**base, "verdict": "different", "reason": "column names or types differ", "original_columns": columns, "candidate_columns": cand_columns}
    counted = query.run_one(Statement(count_sql(normalized), label=f"count:{candidate.candidate_id}"))
    if not counted.complete or len(counted.rows) != 1 or not isinstance(counted.rows[0][0], int):
        return {**base, "verdict": _stopped(counted), "reason": f"independent row count of the candidate did not complete: {counted.status} {counted.code or ''}".strip()}
    candidate_rows = int(counted.rows[0][0])
    counts = {"original": original_rows, "candidate": candidate_rows, "candidate_evidence_id": counted.evidence_id}
    approx = approximate_columns(columns)
    compare = query.run_one(Statement(comparison_sql(original, normalized, columns), label=f"compare:{candidate.candidate_id}"))
    if not compare.complete or len(compare.rows) != 1:
        return {**base, "verdict": _stopped(compare), "reason": f"snapshot comparison did not complete: {compare.status} {compare.code or ''}".strip()}
    row = compare.records()[0]
    info = {
        "result_groups": int(row["groups_total"]),
        "left_rows": int(row["left_rows"]),
        "right_rows": int(row["right_rows"]),
        "differing_groups": int(row["differing_groups"]),
        "differing_rows": int(row["differing_rows"]),
        "evidence_id": compare.evidence_id,
        "independent_row_counts": counts,
        "mode": "tolerance" if approx else "exact",
        "approximate_columns": approx,
        "method": "GROUP BY over every result column with per-side row counts; NULLs group together; duplicates are counted",
    }
    if info["left_rows"] != original_rows or info["right_rows"] != candidate_rows:
        return {**base, "verdict": "run_error", "reason": "the comparison's row totals do not match the independent row counts; the result is not trusted", "comparison": info}
    if candidate_rows != original_rows and not info["differing_groups"]:
        return {**base, "verdict": "run_error", "reason": "the row counts differ but the comparison found no differing group; the result is not trusted", "comparison": info}
    if info["differing_groups"]:
        if candidate_rows != original_rows:
            info["row_count_difference"] = f"{original_rows} vs {candidate_rows}"
        sample = query.run_one(Statement(comparison_sql(original, normalized, columns, differing_limit=5), label=f"differences:{candidate.candidate_id}"))
        info["difference_samples"] = [{k: v for k, v in r.items()} for r in sample.records()] if sample.ok else []
        why = "the result multisets differ on this snapshot" + (f" (row counts {original_rows} vs {candidate_rows})" if candidate_rows != original_rows else "")
        return {**base, "verdict": "different", "reason": why, "comparison": info}
    info["agreement"] = "exact"
    if approx:
        exact = query.run_one(Statement(comparison_sql(original, normalized, columns, exact=True), label=f"compare_exact:{candidate.candidate_id}"))
        if exact.complete and len(exact.rows) == 1:
            exact_row = exact.records()[0]
            info["exact_check"] = {"differing_groups": int(exact_row["differing_groups"]), "evidence_id": exact.evidence_id}
            info["agreement"] = "exact" if int(exact_row["differing_groups"]) == 0 else "tolerance"
        else:
            info["agreement"] = "tolerance"
            info["exact_check"] = {"status": exact.status, "code": exact.code}
    order_info: dict[str, Any] = {"checked": False}
    ties_order = det["order_ties_possible"] or cand_det["order_ties_possible"]
    if det["order_sensitive"]:
        first = query.run_one(Statement(original, label="order:original"))
        second = query.run_one(Statement(normalized, label=f"order:{candidate.candidate_id}"))
        if not (first.complete and second.complete):
            return {**base, "verdict": "incomplete", "reason": "the ordered result exceeds the gateway row or byte ceiling (or was stopped), so the order could not be compared", "comparison": info}
        left = _normalize_rows(first.rows, first.columns, approx)
        right = _normalize_rows(second.rows, second.columns, approx)
        same = left == right
        order_info = {"checked": True, "rows": len(first.rows), "same_order": same, "ties_possible": ties_order}
        if not same:
            if ties_order:
                return {**base, "verdict": "incomplete", "reason": "the row order differs, but the ORDER BY does not provably order every row, so the order of tied rows is not defined; not shown equal, not shown different", "comparison": info, "order": order_info}
            return {**base, "verdict": "different", "reason": "same rows, different order, and the original has ORDER BY", "comparison": info, "order": order_info}
    reason = "same column names and types, same result multiset" + (" and same row order" if order_info.get("checked") else "")
    if info["agreement"] == "tolerance":
        reason += f" (floating-point columns {', '.join(approx)} agree only within ROUND(x, {FLOAT_ROUND_DIGITS}), not exactly)"
    result = {**base, "verdict": "equivalent_on_snapshot", "reason": reason, "comparison": info, "order": order_info}
    if ties_order:
        result["risks"] = result["risks"] + ["ORDER BY does not provably order every row: rows that tie in the order can come back in a different order on different executions, even on this same snapshot"]
    return result


def _candidate_plan(query: GovernedQuery, result: dict[str, Any]) -> None:
    explained = query.run_one(Statement(result["normalized_sql"], tool="plan_query", mode="explain", label=f"plan:{result['candidate_id']}"))
    warm = query.run_one(Statement(result["normalized_sql"], tool="plan_query", mode="analyze", label=f"warmup:{result['candidate_id']}"))
    result["plan"] = {"explain": (explained.payload or {}).get("plan_text") if explained.ok else None, "explain_status": explained.status}
    result["timing_ms"] = {"warmup": _timing(warm) if warm.ok else None, "runs": []}


def _original_measurement(query: GovernedQuery, normalized: str, repeats: int) -> dict[str, Any]:
    explained = query.run_one(Statement(normalized, tool="plan_query", mode="explain", label="plan:original"))
    warm = query.run_one(Statement(normalized, tool="plan_query", mode="analyze", label="warmup:original"))
    return {
        "plan": {"explain": (explained.payload or {}).get("plan_text") if explained.ok else None, "explain_status": explained.status},
        "timing_ms": {"warmup": _timing(warm) if warm.ok else None, "runs": []},
    }


def measure_pairs(query: GovernedQuery, original: str, candidates: list[tuple[dict[str, Any], str]], original_timing: dict[str, Any], repeats: int) -> None:
    """Alternate original and candidate measured runs so drift hits both the same way."""

    for _round in range(repeats):
        if _out_of_time(query, "advisor_measurement"):
            return
        one = query.run_one(Statement(original, tool="plan_query", mode="analyze", label="measure:original"))
        original_timing["runs"].append(_timing(one) if one.ok else None)
        for entry, text in candidates:
            run = query.run_one(Statement(text, tool="plan_query", mode="analyze", label=f"measure:{entry['candidate_id']}"))
            entry["timing_ms"]["runs"].append(_timing(run) if run.ok else None)


def _performance(original_runs: list[float | None], candidate_runs: list[float | None]) -> dict[str, Any]:
    a = [x for x in original_runs if x is not None]
    b = [x for x in candidate_runs if x is not None]
    if len(a) < 2 or len(b) < 2:
        return {"verdict": "not_measured", "reason": "too few completed timing runs"}
    faster = max(b) < min(a)
    slower = min(b) > max(a)
    return {
        "verdict": "candidate_faster" if faster else "candidate_slower" if slower else "not_demonstrated",
        "original_median_ms": round(statistics.median(a), 3),
        "candidate_median_ms": round(statistics.median(b), 3),
        "ratio_candidate_to_original": round(statistics.median(b) / statistics.median(a), 3) if statistics.median(a) else None,
        "rule": "faster/slower only when all candidate runs are below/above all original runs; otherwise not demonstrated",
        "spread_original_ms": [round(min(a), 3), round(max(a), 3)],
        "spread_candidate_ms": [round(min(b), 3), round(max(b), 3)],
    }


def _recommend(results: list[dict[str, Any]]) -> dict[str, Any]:
    good = [r for r in results if r["verdict"] == "equivalent_on_snapshot"]
    faster = [r for r in good if (r.get("performance") or {}).get("verdict") == "candidate_faster"]
    if faster:
        best = min(faster, key=lambda r: r["performance"]["candidate_median_ms"])
        why = "equal on this snapshot and faster in every measured run; re-check on your data before changing production SQL"
        if (best.get("comparison") or {}).get("agreement") == "tolerance":
            why += "; the floating-point columns agree only within the rounding tolerance"
        return {"action": "consider", "candidate_id": best["candidate_id"], "why": why}
    if good:
        return {"action": "optional", "candidate_id": good[0]["candidate_id"], "why": "equal on this snapshot, but a speed-up was not demonstrated; keep the original unless readability matters"}
    return {"action": "keep_original", "why": "no candidate was shown equal on this snapshot"}
