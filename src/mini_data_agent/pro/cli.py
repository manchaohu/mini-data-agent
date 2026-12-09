"""Command line of the four professional applications (MDA-02 F).

Exit codes extend ``mda``: 0 completed, 1 run_error, 2 rejected or refused input, 3 needs_verification,
4 budget_exhausted, 5 BLOCKED (component, credential or cap missing; nothing ran), 6 REFUSED (opt-in
missing; nothing ran). ``--fail-on-findings`` adds 7: the run completed and reported failed rules, a
significant change or suspected data-quality problems.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from mini_data_agent.app import AppError
from mini_data_agent.app.deadline import Deadline
from mini_data_agent.app.render import EXIT_CODES, STATUS_MEANING, clean, table
from mini_data_agent.app.session import AppSession
from mini_data_agent.contracts import CanonicalError, parse_json_strict
from mini_data_agent.pro import EXIT_FINDINGS, components
from mini_data_agent.pro import model as pro_model
from mini_data_agent.pro.rules import RuleError

POLICY_BUDGET = {"max_rows": 1000}  # the hard row ceiling; bytes stay at the 16 KiB default ceiling
MAX_DOC_BYTES = 256 * 1024


def emit(payload: Any) -> None:
    sys.stdout.write(json.dumps(payload, sort_keys=True, indent=2, ensure_ascii=True, default=str) + "\n")


def code_for(status: str) -> int:
    if status == "BLOCKED":
        return 5
    if status == "REFUSED":
        return 6
    return EXIT_CODES.get(status, 2)


def read_json_file(path: str) -> Any:
    try:
        info = os.lstat(path)
        if not os.path.isfile(path) or os.path.islink(path) or info.st_size > MAX_DOC_BYTES:
            raise AppError("document_unreadable", "document must be a regular file under 256 KiB")
        return parse_json_strict(Path(path).read_text(encoding="utf-8"), reject_duplicate_keys=True)
    except (OSError, UnicodeError, CanonicalError) as exc:
        raise AppError("document_invalid", "document is not strict JSON") from exc


def read_text_file(path: str, limit: int = 64 * 1024) -> str:
    try:
        info = os.lstat(path)
        if not os.path.isfile(path) or os.path.islink(path) or info.st_size > limit:
            raise AppError("document_unreadable", f"file must be a regular file under {limit // 1024} KiB")
        return Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise AppError("document_unreadable", "file is not readable text") from exc


def open_session(args: argparse.Namespace) -> AppSession:
    return AppSession.open(args.workspace, budget=dict(POLICY_BUDGET))


def add_workspace(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--workspace", required=True, help="sealed workspace directory (created by `mda import`)")
    parser.add_argument("--json", action="store_true", help="print one JSON document")


def add_proposals(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--proposals", choices=["none", "scripted", "real"], default="none", help="optional model proposals; default none (zero model calls)")
    parser.add_argument("--model", help="model id for --proposals real")
    parser.add_argument("--accept-egress", action="store_true", help="allow a bounded JSON of authorized names and aggregates to leave this machine (real only)")


def proposal_status_code(proposals: pro_model.Proposals) -> int | None:
    if proposals.status == "BLOCKED":
        return 5
    if proposals.status == "REFUSED":
        return 6
    if proposals.status == "budget_exhausted":
        return 4
    return None


# ------------------------------------------------------------------ parser


def register(sub: Any, semantic_sub: Any) -> None:
    quality = sub.add_parser("quality", help="Data Quality Agent: operator-confirmed rules over the whole authorized tables")
    qsub = quality.add_subparsers(dest="quality_command", required=True)
    p = qsub.add_parser("draft", help="propose rule drafts from the profile and a business description (never approved)")
    add_workspace(p)
    p.add_argument("--description", default="")
    add_proposals(p)
    p = qsub.add_parser("confirm", help="operator step: turn chosen draft rules, or an operator-written file, into a confirmed rule set")
    add_workspace(p)
    p.add_argument("--draft")
    p.add_argument("--accept", nargs="*", help="rule ids to accept (default: all rules of the draft)")
    p.add_argument("--ruleset-id")
    p.add_argument("--version", default="1")
    p.add_argument("--tolerance", action="append", default=[], metavar="RULE=N", help="allowed failing rows for a rule (default 0)")
    p.add_argument("--file", help="a rule set JSON file written by the operator (status confirmed)")
    p.add_argument("--replace", action="store_true")
    p = qsub.add_parser("rules", help="list stored rule sets and drafts")
    add_workspace(p)
    p = qsub.add_parser("run", help="run a confirmed rule set; writes a verifiable report")
    add_workspace(p)
    p.add_argument("--rules", help="stored rule set name, for example retail_sales_quality-v1")
    p.add_argument("--file", help="a confirmed rule set JSON file (not stored)")
    p.add_argument("--executor", choices=["auto", "duckdb", "gx"], default="auto")
    p.add_argument("--gx-max-rows", type=int, default=12000)
    p.add_argument("--fail-on-findings", action="store_true")

    diagnose = sub.add_parser("diagnose", help="Data Diagnosis Agent: why did a measure move between two windows?")
    dsub = diagnose.add_subparsers(dest="diagnose_command", required=True)
    p = dsub.add_parser("run", help="governed aggregates, SciPy and ruptures statistics, hypotheses with counter-evidence")
    add_workspace(p)
    p.add_argument("--analysis", help="analysis definition JSON (mda.analysis.1)")
    p.add_argument("--metric", help="derive the definition from an installed confirmed sum metric")
    p.add_argument("--metric-version", default="1")
    p.add_argument("--time-column")
    p.add_argument("--dimension", action="append", default=[])
    p.add_argument("--reference", required=True, help="START:END, inclusive ISO dates")
    p.add_argument("--target", required=True, help="START:END, inclusive ISO dates")
    p.add_argument("--fail-on-findings", action="store_true")
    add_proposals(p)

    sql = sub.add_parser("sql", help="SQL Advisor: static analysis, snapshot-checked rewrites, plans and timings")
    ssub = sql.add_subparsers(dest="sql_command", required=True)
    p = ssub.add_parser("advise", help="analyze one DuckDB SELECT")
    add_workspace(p)
    p.add_argument("--sql")
    p.add_argument("--file", help="read the statement from a file")
    p.add_argument("--candidate-file", action="append", default=[], help="operator-written candidate SQL (untrusted, gated like the original)")
    p.add_argument("--no-measure", action="store_true", help="skip plans and timings")
    p.add_argument("--repeats", type=int, default=3)
    add_proposals(p)

    p = semantic_sub.add_parser("propose", help="Semantic Assistant: draft entities, measures and metrics from the workspace and a description")
    add_workspace(p)
    p.add_argument("--description", default="")
    p.add_argument("--semantic-id", default="proposed_semantics")
    add_proposals(p)
    p = semantic_sub.add_parser("import-metricflow", help="Semantic Assistant: map a MetricFlow-style YAML subset to a draft (never installed)")
    add_workspace(p)
    p.add_argument("--config", required=True)
    p.add_argument("--semantic-id", required=True)
    p.add_argument("--version", default="1")
    p.add_argument("--asset-map", action="append", default=[], metavar="MODEL=main.asset")
    p.add_argument("--key", action="append", default=[], metavar="MODEL=COLUMN")
    p = semantic_sub.add_parser("drafts", help="list semantic drafts")
    add_workspace(p)
    p = semantic_sub.add_parser("approve", help="operator approval: install a draft as the confirmed semantic document")
    add_workspace(p)
    p.add_argument("--draft", required=True)
    p.add_argument("--draft-hash", required=True, help="the draft hash you reviewed")
    p.add_argument("--version", required=True, help="the document version you reviewed")
    p.add_argument("--replace-hash", help="canonical hash of the installed document you agree to replace")
    p.add_argument("--compute", action="store_true", help="then compute every installed metric through Trusted BI")

    pro = sub.add_parser("pro", help="professional applications: component check, report verification, end-to-end journey")
    psub = pro.add_subparsers(dest="pro_command", required=True)
    p = psub.add_parser("doctor", help="installed third-party components with real versions and licenses")
    p.add_argument("--json", action="store_true")
    p = psub.add_parser("verify", help="re-check a stored report: content hash, evidence hashes, snapshot")
    add_workspace(p)
    p.add_argument("--report", required=True)
    p = psub.add_parser("reports", help="list stored reports")
    add_workspace(p)
    p = psub.add_parser("journey", help="import, audit, diagnose, advise, define, compute on one synthetic domain, end to end")
    p.add_argument("--domain", choices=["retail_sales", "logistics"], default="retail_sales")
    p.add_argument("--workdir", required=True, help="new directory for files and workspaces")
    p.add_argument("--events-per-order", type=int, default=20, help="rows of the order_events log per order (retail only; 0 skips it)")
    p.add_argument("--per-day", type=int, help="orders or shipments generated per day (smaller is faster; default 100 retail, 60 logistics)")
    p.add_argument("--json", action="store_true")


# ------------------------------------------------------------------ handlers


def dispatch(args: argparse.Namespace) -> int:
    command = args.command
    if command == "quality":
        return _quality(args)
    if command == "diagnose":
        return _diagnose(args)
    if command == "sql":
        return _sql(args)
    if command == "pro":
        return _pro(args)
    raise AssertionError(command)


def dispatch_semantic(args: argparse.Namespace) -> int | None:
    handlers = {"propose": _sem_propose, "import-metricflow": _sem_import, "drafts": _sem_drafts, "approve": _sem_approve}
    handler = handlers.get(args.semantic_command)
    return None if handler is None else handler(args)


def _pairs(items: list[str], what: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in items:
        name, sep, value = item.partition("=")
        if not sep or not name or not value:
            raise AppError("invalid_argument", f"{what} must look like NAME=VALUE")
        out[name] = value
    return out


# ---- quality


def _quality(args: argparse.Namespace) -> int:
    from mini_data_agent.pro import quality, quality_draft
    from mini_data_agent.pro.store import ProStore

    session = open_session(args)
    deadline = Deadline.for_session(session)  # one clock for this command: proposals, queries, statistics, validation
    if args.quality_command == "draft":
        proposals = _proposals_for_quality(session, args, deadline)
        if proposals is not None and (code := proposal_status_code(proposals)) is not None:
            emit(proposals.as_dict()) if args.json else print(_proposal_text(proposals))
            return code
        draft = quality_draft.draft_rules(session, args.description, proposals=proposals, deadline=deadline)
        if args.json:
            emit(draft)
        else:
            print(f"Quality draft {draft['draft_id']}  ({draft['mode']})")
            print(f"snapshot {draft['snapshot_id']}  draft hash {draft['draft_hash'][:16]}…  NOT APPROVED: the operator must confirm")
            print("\n".join(table([{"rule_id": c["rule"]["rule_id"], "type": c["rule"]["type"], "asset": c["rule"]["asset"], "confidence": c["confidence"], "basis": clean(c["basis"], 90)} for c in draft["candidates"] if c.get("rule")], ["rule_id", "type", "asset", "confidence", "basis"])))
            print(f"\nnext: mda quality confirm --workspace WS --draft {draft['draft_id']} --ruleset-id NAME --version 1")
        return 0
    if args.quality_command == "confirm":
        if args.file:
            result = quality_draft.confirm_document(session, read_json_file(args.file), replace=args.replace)
        else:
            if not args.draft or not args.ruleset_id:
                raise AppError("invalid_argument", "give --draft and --ruleset-id, or --file")
            tolerances = {k: int(v) for k, v in _pairs(args.tolerance, "--tolerance").items()}
            result = quality_draft.confirm(session, args.draft, accept=args.accept, ruleset_id=args.ruleset_id, version=args.version, tolerances=tolerances)
        emit({"status": "confirmed", **result}) if args.json else print(f"confirmed rule set {result['name']}: {result['rules']} rules, hash {result['ruleset_hash'][:16]}…")
        return 0
    if args.quality_command == "rules":
        store = ProStore(session.root)
        listing = {"rule_sets": store.names("rules"), "drafts": [n for n in store.names("drafts") if n.startswith("quality-")]}
        emit(listing) if args.json else print(json.dumps(listing, indent=2))
        return 0
    # run
    if bool(args.rules) == bool(args.file):
        raise AppError("invalid_argument", "give exactly one of --rules and --file")
    document = read_json_file(args.file) if args.file else ProStore(session.root).read("rules", args.rules)
    if isinstance(document, dict):
        document = {k: v for k, v in document.items() if k != "content_hash"} if args.rules else document
    try:
        ruleset = quality.ruleset_from_document(session, document)
    except AppError as exc:
        report = {"app": "data_quality_agent", "status": "rejected", "verdict": "rejected", "reason": f"{exc.code}: {exc.safe_message}", "executed": False}
        emit(report) if args.json else print(f"Rule set refused ({exc.code}): {clean(exc.safe_message, 300)}. Nothing was executed.")
        return 2
    options = quality.QualityOptions(executor=args.executor, gx_max_rows=args.gx_max_rows)
    report = quality.run_quality(session, ruleset, options, deadline=deadline)
    emit(report) if args.json else print(quality_text(report))
    return _report_exit(report, args)


def _report_exit(report: dict[str, Any], args: argparse.Namespace) -> int:
    status = str(report.get("status"))
    if status == "completed" and getattr(args, "fail_on_findings", False) and report.get("verdict") in ("rule_failed", "significant_change", "data_quality_suspected"):
        return EXIT_FINDINGS
    return code_for(status)


def quality_text(report: dict[str, Any]) -> str:
    lines = [f"Data Quality Agent  run {report['run_id']}", "=" * 40]
    lines.append(f"Status        : {STATUS_MEANING.get(report['status'], report['status'])}")
    lines.append(f"Verdict       : {report.get('verdict')}   (certified: False; quality findings are not business metrics)")
    ruleset = report.get("ruleset", {})
    lines.append(f"Rule set      : {ruleset.get('ruleset_id')} v{ruleset.get('version')} hash {str(ruleset.get('content_hash'))[:16]}…")
    lines.append(f"Snapshot      : {report.get('snapshot_id')}")
    lines.append(f"Third party   : {report.get('third_party_quality_adapter')}  adapters: " + ", ".join(f"{k} {v.get('version')}" for k, v in (report.get("adapters") or {}).items()))
    lines.append(f"Model calls   : {report.get('model', {}).get('calls', 0)}")
    if report.get("reason"):
        lines.append(f"Reason        : {clean(report['reason'], 400)}")
    rows = []
    for r in report.get("rules", []):
        rows.append({"rule": r["rule_id"], "type": r["type"], "status": r["status"], "executor": r.get("executor") or "-", "checked": r.get("checked_rows"), "failed": r.get("failed_rows"), "nulls": r.get("null_rows")})
    if rows:
        lines += ["", *table(rows, ["rule", "type", "status", "executor", "checked", "failed", "nulls"])]
    for r in report.get("rules", []):
        if r["status"] != "passed":
            lines.append(f"\n- {r['rule_id']}: {r['status']}  " + "; ".join(clean(x, 200) for x in r.get("reasons", [])))
            for sample in r.get("samples", [])[:5]:
                lines.append(f"    sample: {clean(json.dumps(sample, default=str), 200)}")
    ev = report.get("evidence", {})
    if ev:
        lines.append(f"\nEvidence      : {len(ev.get('evidence_ids', []))} gateway records in {len(ev.get('task_ids', []))} tasks; verify with: mda pro verify --report {report.get('report_name', 'NAME')}")
    for item in report.get("limitations", [])[:3]:
        lines.append(f"  - {clean(item, 300)}")
    return "\n".join(lines)


def _proposals_for_quality(session: AppSession, args: argparse.Namespace, deadline: Deadline | None = None) -> pro_model.Proposals | None:
    if args.proposals == "none":
        return None
    from mini_data_agent.pro.quality import load_scope
    from mini_data_agent.pro.rules import validate_rule_dict

    scope = load_scope(session)
    payload = {"schema": [{"asset": a.asset_id, "columns": [{"name": c.name, "type": c.type_name} for c in a.columns]} for a in scope.assets][:8], "description": args.description[:600]}
    first = scope.assets[0]
    column = next((c.name for c in first.columns if c.name.endswith("_id")), first.columns[0].name)
    scripted = [{"rule": {"rule_id": "simulated_not_null_" + column, "type": "not_null", "asset": first.asset_id, "column": column}, "rationale": "simulated proposal"}]
    return pro_model.request("quality_rules", payload, pro_model.validate_rules(lambda rule: validate_rule_dict(rule, scope)), mode=args.proposals, model=args.model, accept_egress=args.accept_egress, scripted=scripted, deadline=deadline)


def _proposal_text(p: pro_model.Proposals) -> str:
    return f"{STATUS_MEANING.get(p.status, p.status)}: {clean(p.reason or '', 400)}"


# ---- diagnose


def _diagnose(args: argparse.Namespace) -> int:
    from mini_data_agent.app import bi
    from mini_data_agent.pro import analysis_def, diagnosis
    from mini_data_agent.pro.quality import load_scope

    session = open_session(args)
    deadline = Deadline.for_session(session)
    scope = load_scope(session)
    try:
        reference, target = analysis_def.parse_window(args.reference), analysis_def.parse_window(args.target)
        metric_value = None
        if args.analysis:
            adef = analysis_def.parse_analysis(read_json_file(args.analysis), scope)
        elif args.metric:
            if not args.time_column:
                raise AppError("invalid_argument", "--metric needs --time-column")
            from mini_data_agent.app.workspace import SEMANTIC_FILENAME
            from mini_data_agent.semantic_model import load_confirmed_file

            model = load_confirmed_file(session.root / SEMANTIC_FILENAME, scope)
            adef = analysis_def.from_metric(scope, model, args.metric, args.metric_version, time_column=args.time_column, dimensions=args.dimension)
            with session.deadline_scope(deadline):
                observation = bi.compute_metric(session, args.metric, args.metric_version)
            metric_value = {"status": observation.status, "certified": observation.certified, "value": observation.value}
        else:
            raise AppError("invalid_argument", "give --analysis or --metric")
    except RuleError as exc:
        report = {"app": "data_diagnosis_agent", "status": "rejected", "verdict": "rejected", "reason": f"{exc.code}: {exc.message}"}
        emit(report) if args.json else print(f"Refused ({exc.code}): {clean(exc.message, 300)}")
        return 2
    proposals = None
    if args.proposals != "none":

        catalog = {"volume_change", "price_change", "mix_change", "segment_concentration", "dq_duplicate_rows", "dq_missing_values", "dq_missing_days", "dq_negative_values"}
        payload = {"measure": adef.label, "dimensions": list(adef.dimensions), "catalog": sorted(catalog), "windows": {"reference": reference.as_dict(), "target": target.as_dict()}}
        scripted = [{"kind": "segment_concentration", "dimension": adef.dimensions[0] if adef.dimensions else None, "rationale": "simulated proposal"}]
        proposals = pro_model.request("diagnosis_focus", payload, pro_model.validate_focus(catalog, set(adef.dimensions)), mode=args.proposals, model=args.model, accept_egress=args.accept_egress, scripted=scripted, deadline=deadline)
        if (code := proposal_status_code(proposals)) is not None:
            emit(proposals.as_dict()) if args.json else print(_proposal_text(proposals))
            return code
    report = diagnosis.run_diagnosis(
        session, adef, reference, target,
        proposals=proposals.items if proposals else None,
        proposal_label=proposals.label if proposals else None,
        metric_value=metric_value,
        deadline=deadline,
    )
    if proposals is not None:
        report["model"] = proposals.as_dict()
    emit(report) if args.json else print(diagnosis_text(report))
    return _report_exit(report, args)


def _p(value: Any) -> str:
    return "undefined" if value is None else f"{value:.4g}"


def diagnosis_text(report: dict[str, Any]) -> str:
    lines = [f"Data Diagnosis Agent  run {report['run_id']}", "=" * 40]
    lines.append(f"Status        : {STATUS_MEANING.get(report['status'], report['status'])}")
    lines.append(f"Verdict       : {report.get('verdict')}   (certified: False)")
    lines.append(f"Snapshot      : {report.get('snapshot_id')}")
    lines.append("Adapters      : " + ", ".join(f"{k} {v.get('version')}" for k, v in (report.get("adapters") or {}).items()))
    if report.get("reason"):
        lines.append(f"Reason        : {clean(report['reason'], 400)}")
    facts = report.get("facts") or {}
    if "reference_total" in facts:
        lines.append(f"\nFacts: {facts.get('measure')}: reference {facts['reference_total']} -> target {facts['target_total']}  change {facts['change']} ({facts.get('change_pct')}%)")
        lines.append(f"       rows {facts['reference_rows']} -> {facts['target_rows']}; days with data {facts['reference_days_with_data']}/{facts['target_days_with_data']}")
    if report.get("headline"):
        lines.append(f"\n{report['headline']}")
    stats = (report.get("statistics") or {}).get("window_comparison") or {}
    if stats.get("applicable"):
        lines.append(f"Window test   : Welch p={_p(stats['welch_t']['p_value'])}  Mann-Whitney p={_p(stats['mann_whitney_u']['p_value'])}  Cohen's d={stats.get('cohens_d')}  n={stats['n_reference']}/{stats['n_target']} days")
    points = ((report.get("statistics") or {}).get("change_points") or {}).get("stable") or []
    if points:
        lines.append("Change points : " + ", ".join(f"{p['day']} ({p['found_in_runs']}/{p['of_runs']} penalties)" for p in points))
    rows = [{"hypothesis": h["id"], "kind": h["kind"], "support": h["support"], "explained": h.get("explained_change", h.get("explained_change_estimate")), "share": None if h.get("share_of_change") is None else round(float(h["share_of_change"]), 3)} for h in report.get("hypotheses", [])]
    if rows:
        lines += ["", *table(rows, ["hypothesis", "kind", "support", "explained", "share"])]
    for h in report.get("hypotheses", []):
        for note in h.get("counter_evidence", [])[:2]:
            if h["support"] in ("supported", "inconclusive"):
                lines.append(f"  counter-evidence ({h['id']}): {clean(note, 200)}")
    residual = report.get("residual")
    if residual:
        lines.append(f"\nResidual      : {clean(json.dumps({k: v for k, v in residual.items() if k != 'note'}, default=str), 300)}")
    lines.append(f"\nCaution: {clean((report.get('limitations') or [''])[0], 400)}")
    return "\n".join(lines)


# ---- sql advisor


def _sql(args: argparse.Namespace) -> int:
    from mini_data_agent.pro import sql_advisor

    session = open_session(args)
    deadline = Deadline.for_session(session)
    sql = args.sql if args.sql else (read_text_file(args.file, 8000) if args.file else None)
    if sql is None:
        raise AppError("invalid_argument", "give --sql or --file")
    extras: list[dict[str, Any]] = [{"sql": read_text_file(f, 8000).strip(), "origin": f"operator:{Path(f).name}", "rationale": "candidate written by the operator"} for f in args.candidate_file]
    label = None
    proposals = None
    if args.proposals != "none":
        from mini_data_agent.pro.quality import load_scope

        scope = load_scope(session)
        payload = {"statement": sql[:2000], "schema": [{"asset": a.asset_id, "columns": [c.name for c in a.columns]} for a in scope.assets][:10]}
        scripted = [{"sql": sql.strip().rstrip(";"), "rationale": "simulated proposal that repeats the original"}]
        proposals = pro_model.request("sql_candidates", payload, pro_model.validate_sql_candidates(), mode=args.proposals, model=args.model, accept_egress=args.accept_egress, scripted=scripted, deadline=deadline)
        if (code := proposal_status_code(proposals)) is not None:
            emit(proposals.as_dict()) if args.json else print(_proposal_text(proposals))
            return code
        extras += [{"sql": i["sql"], "origin": f"model:{proposals.label}", "rationale": i.get("rationale")} for i in proposals.items]
        label = proposals.label
    report = sql_advisor.run_advisor(session, sql, extra_candidates=extras, extra_label=label, measure=not args.no_measure, repeats=max(1, min(args.repeats, 7)), deadline=deadline)
    if proposals is not None:
        report["model"] = proposals.as_dict()
    emit(report) if args.json else print(advisor_text(report))
    return code_for(str(report["status"]))


def advisor_text(report: dict[str, Any]) -> str:
    lines = [f"SQL Advisor  run {report['run_id']}", "=" * 40]
    lines.append(f"Status        : {STATUS_MEANING.get(report['status'], report['status'])}")
    lines.append(f"Verdict       : {report.get('verdict')}")
    lines.append(f"Snapshot      : {report.get('snapshot_id')}")
    if report.get("reason"):
        lines.append(f"Reason        : {clean(report['reason'], 400)}")
    original = report.get("original", {})
    lines.append(f"Original      : {clean(original.get('normalized_sql') or original.get('sql'), 300)}")
    for f in original.get("static_findings", []):
        lines.append(f"  [{f['severity']}] {f['rule']}: {clean(f['message'], 200)}")
    for c in report.get("candidates", []):
        lines += ["", f"Candidate {c['candidate_id']} ({c['origin']}): {c['verdict']}", f"  {clean(c['sql'], 300)}", f"  {clean(c.get('reason', ''), 200)}"]
        for risk in c.get("risks", []):
            lines.append(f"  risk: {clean(risk, 200)}")
        cmp_ = c.get("comparison")
        if cmp_:
            lines.append(f"  rows original {cmp_['left_rows']} / candidate {cmp_['right_rows']}; differing groups {cmp_['differing_groups']}")
        perf = c.get("performance")
        if perf:
            lines.append(f"  timing: {perf.get('verdict')}  median original {perf.get('original_median_ms')} ms, candidate {perf.get('candidate_median_ms')} ms (spread {perf.get('spread_original_ms')} vs {perf.get('spread_candidate_ms')})")
    if report.get("recommendation"):
        lines.append(f"\nRecommendation: {report['recommendation']['action']}: {clean(report['recommendation']['why'], 300)}")
    lines.append(f"Caution: {clean(report['limitations'][0], 300)}")
    return "\n".join(lines)


# ---- semantic assistant


def _sem_propose(args: argparse.Namespace) -> int:
    from mini_data_agent.pro import semantic_assistant as sa

    session = open_session(args)
    deadline = Deadline.for_session(session)
    hints = None
    if args.proposals != "none":
        payload, columns = sa.hint_payload(session)
        payload["description"] = args.description[:500]
        first = next(((a, c) for a, cols in columns.items() for c in sorted(cols) if c.endswith("_cents")), None)
        scripted = [{"asset": first[0], "column": first[1], "filter": None, "label": "simulated hint", "rationale": "simulated proposal"}] if first else []
        hints = pro_model.request("semantic_hints", payload, pro_model.validate_metric_hints(columns), mode=args.proposals, model=args.model, accept_egress=args.accept_egress, scripted=scripted, deadline=deadline)
        if (code := proposal_status_code(hints)) is not None:
            emit(hints.as_dict()) if args.json else print(_proposal_text(hints))
            return code
    draft = sa.propose(session, args.description, semantic_id=args.semantic_id, hints=hints, deadline=deadline)
    emit(draft) if args.json else print(_draft_text(draft))
    return 0


def _sem_import(args: argparse.Namespace) -> int:
    from mini_data_agent.pro import semantic_assistant as sa

    session = open_session(args)
    draft = sa.from_metricflow(session, read_text_file(args.config), semantic_id=args.semantic_id, version=args.version, asset_map=_pairs(args.asset_map, "--asset-map"), key_overrides=_pairs(args.key, "--key"), deadline=Deadline.for_session(session))
    emit(draft) if args.json else print(_draft_text(draft))
    return 0


def _draft_text(draft: dict[str, Any]) -> str:
    lines = [f"Semantic draft {draft['draft_id']}  ({draft['mode']})", f"origin {draft['origin']}  scope {draft['scope_id']}  snapshot {draft['snapshot_id']}", f"draft hash {draft['draft_hash']}", f"kernel validation: {draft['kernel_validation']}   APPROVED: no"]
    for m in draft["document"]["metrics"]:
        lines.append(f"  metric {m['metric_id']} v{m['version']} ({m['operation']}): {m['label']}")
    for key, label in (("mapped", "mapped"), ("losses", "loss")):
        for item in draft.get(key, []):
            lines.append(f"  {label}: {clean(item, 200)}")
    for item in draft.get("rejected", []):
        lines.append(f"  REJECTED {item['element']}: {clean(item['reason'], 200)}")
    lines.append(f"\nnext (operator): mda semantic approve --workspace WS --draft {draft['draft_id']} --draft-hash {draft['draft_hash']} --version {draft['document']['version']}")
    return "\n".join(lines)


def _sem_drafts(args: argparse.Namespace) -> int:
    from mini_data_agent.pro import semantic_assistant as sa

    listing = sa.list_drafts(args.workspace)
    emit({"drafts": listing}) if args.json else print("\n".join(table(listing, ["draft_id", "origin", "kernel_valid", "approved"])) if listing else "no semantic drafts")
    return 0


def _sem_approve(args: argparse.Namespace) -> int:
    from mini_data_agent.app import bi
    from mini_data_agent.pro import semantic_assistant as sa

    session = open_session(args)
    result = sa.approve(session, args.draft, draft_hash=args.draft_hash, version=args.version, replace_hash=args.replace_hash)
    out: dict[str, Any] = {"status": "installed", **result}
    if args.compute:
        fresh = AppSession.open(args.workspace, budget=dict(POLICY_BUDGET))
        computed = []
        for m in result["metrics"]:
            observation = bi.compute_metric(fresh, m["metric_id"], m["version"])
            computed.append({"metric_id": m["metric_id"], "status": observation.status, "certified": observation.certified, "value": observation.value, "limitations": observation.limitations[:2]})
        out["trusted_bi"] = computed
    if args.json:
        emit(out)
    else:
        print(f"installed {result['file']} canonical_hash={result['canonical_hash'][:16]}…  approval record {result['approval']}")
        for item in out.get("trusted_bi", []):
            print(f"  {item['metric_id']}: {item['status']} certified={item['certified']} value={item['value']}")
    return 0


# ---- pro


def _pro(args: argparse.Namespace) -> int:
    from mini_data_agent.pro import report as reports
    from mini_data_agent.pro.store import ProStore

    if args.pro_command == "doctor":
        info = components.report()
        if args.json:
            emit({"components": info})
        else:
            print("\n".join(table([{"component": i["component"], "version": i["version"], "license": i["license"], "importable": i["importable"], "extra": i["extra"] or "core", "role": i["role"]} for i in info], ["component", "version", "license", "importable", "extra", "role"])))
        return 0 if all(i["importable"] for i in info) else 5
    if args.pro_command == "verify":
        verdict = reports.verify_report(args.workspace, args.report)
        emit(verdict) if args.json else print(("VERIFIED" if verdict["verified"] else "NOT VERIFIED") + f": {verdict['evidence_checked']} evidence records re-read; " + ("; ".join(verdict["problems"]) or "no problems"))
        return 0 if verdict["verified"] else 1
    if args.pro_command == "reports":
        from mini_data_agent.app.workspace import check_workspace

        names = ProStore(check_workspace(args.workspace)).names("reports")
        emit({"reports": names}) if args.json else print("\n".join(names) or "no reports")
        return 0
    from mini_data_agent.pro.journey import run_journey

    return run_journey(args)
