"""One end-to-end user journey over the four applications (MDA-02 F).

import -> audit -> diagnose -> advise -> define -> compute, on a synthetic domain, twice:

* ``raw``: the load with planted data-quality faults and a planted business change;
* ``fixed``: the corrected load (same business change, no faults).

The same operator-confirmed rules run on both, so the output shows the point of the quality step:
Trusted BI refuses to certify metrics on the raw load and certifies them on the corrected one.
Every number comes from the governed gateway; nothing here is approved on the operator's behalf
except the semantic document, which the demo installs through the same ``approve`` function an
operator uses, after showing the draft and its hash.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

from mini_data_agent.app import AppError
from mini_data_agent.app import bi
from mini_data_agent.app.demo import prepare_pro
from mini_data_agent.app.workspace import install_semantic
from mini_data_agent.app.session import AppSession
from mini_data_agent.importer import import_workspace, load_config_file
from mini_data_agent.pro import analysis_def, diagnosis, domains, quality, quality_draft, semantic_assistant, sql_advisor
from mini_data_agent.pro.cli import POLICY_BUDGET, emit, read_json_file
from mini_data_agent.secure_fs import make_private_dir


def _step(log: list[dict[str, Any]], name: str, started: float, **fields: Any) -> dict[str, Any]:
    entry = {"step": name, "seconds": round(time.monotonic() - started, 2), **fields}
    log.append(entry)
    sys.stderr.write(f"journey: {name} done in {entry['seconds']}s\n")
    return entry


def run_journey(args: argparse.Namespace) -> int:
    domain = args.domain
    work = Path(args.workdir)
    if os.path.lexists(work):
        raise AppError("demo_exists", "workdir already exists; choose a new one")
    if not work.parent.is_dir():
        raise AppError("demo_parent_missing", "the parent of the workdir does not exist")
    make_private_dir(work)
    log: list[dict[str, Any]] = []
    out: dict[str, Any] = {"journey": "import -> audit -> diagnose -> advise -> define -> compute", "domain": domain, "steps": log, "model_calls": 0, "deadlines": "each application operation below has its own absolute deadline (its step record shows it); the journey is an orchestration of independent operations, not one shared budget"}
    t = time.monotonic()
    workspaces: dict[str, Path] = {}
    files: dict[str, Path] = {}
    events = args.events_per_order if domain == "retail_sales" else 0
    for label, variant in (("raw", "journey"), ("fixed", "journey_fixed")):
        info = prepare_pro(domain, work / f"files-{label}", variant, events_per_order=events, per_day=getattr(args, "per_day", None))
        files[label] = Path(info["directory"])
        report = import_workspace(load_config_file(files[label] / "import.json"), work / f"workspace-{label}")
        workspaces[label] = report.workspace
    _step(log, "1 import", t, workspaces={k: str(v) for k, v in workspaces.items()})

    # 2 audit: draft proposals are shown, the operator-written rule set is confirmed, both loads are audited
    t = time.monotonic()
    audits: dict[str, Any] = {}
    sessions = {label: AppSession.open(ws, budget=dict(POLICY_BUDGET)) for label, ws in workspaces.items()}
    draft = quality_draft.draft_rules(sessions["raw"], "order ids must be unique and customer is required")
    ruleset_doc = read_json_file(str(files["raw"] / "quality_rules.json"))
    for label, session in sessions.items():
        quality_draft.confirm_document(session, ruleset_doc)
        ruleset = quality.ruleset_from_document(session, ruleset_doc)
        rep = quality.run_quality(session, ruleset)
        audits[label] = {"report": rep.get("report_name"), "status": rep["status"], "verdict": rep["verdict"], "summary": rep["summary"], "deadline": rep.get("deadline"), "third_party": {k: v["status"] for k, v in rep["third_party"].items()}, "failed_rules": [r["rule_id"] for r in rep["rules"] if r["status"] == "rule_failed"]}
    _step(log, "2 audit", t, draft_rules_proposed=len(draft["rules"]), draft_deadline=draft.get("deadline"), audits=audits)

    # 3 diagnose on the corrected load
    t = time.monotonic()
    fixed = sessions["fixed"]
    adef = analysis_def.parse_analysis(read_json_file(str(files["fixed"] / "analysis.json")), quality.load_scope(fixed))
    truth = read_json_file(str(files["fixed"] / "truth.json"))
    ref = analysis_def.parse_window(":".join(truth["windows"]["reference"]))
    tgt = analysis_def.parse_window(":".join(truth["windows"]["target"]))
    diag = diagnosis.run_diagnosis(fixed, adef, ref, tgt)
    supported = [h["id"] for h in diag.get("hypotheses", []) if h["support"] == "supported"]
    _step(log, "3 diagnose", t, status=diag["status"], verdict=diag.get("verdict"), report=diag.get("report_name"), deadline=diag.get("deadline"), change_pct=diag.get("facts", {}).get("change_pct"), supported_hypotheses=supported, planted=truth["planted_change"])

    # 4 advise
    t = time.monotonic()
    advice = []
    for item in read_json_file(str(files["fixed"] / "advisor_examples.json"))[:5]:
        targets = [("", fixed)] + ([(" (raw load)", sessions["raw"])] if item["name"] == "not_in" else [])
        for suffix, target in targets:
            rep = sql_advisor.run_advisor(target, item["sql"], repeats=3)
            advice.append({"name": item["name"] + suffix, "status": rep["status"], "verdict": rep["verdict"], "report": rep.get("report_name"), "deadline": rep.get("deadline"), "candidates": {c["candidate_id"]: c["verdict"] for c in rep.get("candidates", [])}, "expect": item["expect"]})
    _step(log, "4 advise", t, examples=advice)

    # 5 define: MetricFlow-style config -> draft -> approval -> Trusted BI, on both loads. The derived source metric has a
    # filtered parent, so the importer rejects it (its meaning differs from the kernel's parent-grain subtraction). The
    # trusted operator (this demo) then defines a separately named native metric through the existing native install entry.
    t = time.monotonic()
    semantic: dict[str, Any] = {}
    text = (files["fixed"] / "metricflow.yml").read_text(encoding="utf-8")
    names = domains.parent_grain_metric(domain)

    def compute(workspace: Path, metric_id: str, version: str, identity: str) -> dict[str, Any]:
        observation = bi.compute_metric(AppSession.open(workspace, budget=dict(POLICY_BUDGET)), metric_id, version)
        failed = [v["rule_id"] for v in (observation.result or {}).get("rule_verdicts", []) if v.get("status") != "pass"]
        return {"metric": metric_id, "identity": identity, "status": observation.status, "certified": observation.certified, "value": observation.value, "failed_rules": failed}

    for label, session in sessions.items():
        draft_s = semantic_assistant.from_metricflow(session, text, semantic_id=f"{domain}_mf")
        approval = semantic_assistant.approve(session, draft_s["draft_id"], draft_hash=draft_s["draft_hash"], version=draft_s["document"]["version"])
        results = [compute(workspaces[label], m["metric_id"], m["version"], "source:metricflow") for m in approval["metrics"]]
        installed = json.loads((workspaces[label] / "semantic.json").read_text(encoding="utf-8"))
        native_doc = semantic_assistant.with_native_difference(
            installed,
            metric_id=names["native_metric"],
            source_metric=names["source_metric"],
            label=f"{names['source_metric'].replace('_', ' ').capitalize()} parent grain native",
            definition=f"Native operator definition, not the MetricFlow expression {names['parent']} minus {names['child']}: {names['parent']} minus only the {names['child_scope']}",
            parent_metric=names["parent"],
            child_metric=names["child"],
        )
        native = install_semantic(workspaces[label], native_doc, replace=True)
        results.append(compute(workspaces[label], names["native_metric"], "1", "native:operator"))
        semantic[label] = {
            "draft_hash": draft_s["draft_hash"],
            "kernel_valid": draft_s["kernel_validation"]["valid"],
            "losses": len(draft_s["losses"]),
            "source_import_rejected": [{"element": r["element"], "reason": r["reason"][:160]} for r in draft_s["rejected"]],
            "native_definition": {"metric_id": names["native_metric"], "installed_hash": native["canonical_hash"], "differs_from_source": f"{names['source_metric']} (MetricFlow) subtracts the independent {names['child']}; the native metric subtracts only the {names['child_scope']}"},
            "deadline": draft_s.get("deadline"),
            "metrics": results,
        }
    _step(log, "5 define and compute", t, semantic=semantic)
    out["summary"] = {
        "raw_load": {"quality": audits["raw"]["verdict"], "failed_rules": audits["raw"]["failed_rules"], "certified_metrics": sum(1 for m in semantic["raw"]["metrics"] if m["certified"])},
        "fixed_load": {"quality": audits["fixed"]["verdict"], "certified_metrics": sum(1 for m in semantic["fixed"]["metrics"] if m["certified"])},
    }
    out["workdir"] = str(work)
    if args.json:
        emit(out)
    else:
        print(f"Journey on {domain}: {' -> '.join(s['step'] for s in log)}")
        for entry in log:
            print(f"\n[{entry['step']}] {entry['seconds']}s")
            print(json.dumps({k: v for k, v in entry.items() if k not in ("step", "seconds")}, indent=2, default=str)[:2200])
        print("\nSummary:", json.dumps(out["summary"], indent=2))
    return 0
