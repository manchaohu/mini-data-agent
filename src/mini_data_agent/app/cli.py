"""``mda``: one operator entry point for import, explore, BI and the UIs (MDA-01 B/E).

Output: text by default, one JSON document with ``--json``. Diagnostics go
to stderr. Exit codes follow the kernel CLI: 0 completed, 1 run_error,
2 rejected or refused input, 3 needs_verification, 4 budget_exhausted. Two
codes are added for the application: 5 BLOCKED (credentials, authorization or
attempt cap missing; nothing ran) and 6 REFUSED (the explicit egress opt-in
was not given; nothing ran).
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from mini_data_agent.app import AppError, package_version
from mini_data_agent.app.deadline import DeadlineExpired
from mini_data_agent.app.render import clean, exit_code_for, exploration_text, observation_text, table

EXIT_BLOCKED = 5
EXIT_REFUSED = 6


def _emit(payload: Any) -> None:
    sys.stdout.write(json.dumps(payload, sort_keys=True, indent=2, ensure_ascii=True, default=str) + "\n")


def _fail(error: AppError, args: argparse.Namespace | None = None) -> int:
    sys.stderr.write(f"mda: refused: {error.code}: {clean(error.safe_message, 500)}\n")
    if args is not None and getattr(args, "json", False):
        _emit({"status": "refused", "code": error.code, "message": error.safe_message})
    return 4 if error.code == "deadline_exceeded" else 2


def _workspace_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--workspace", required=True, help="sealed workspace directory (created by `mda import`)")


def _json_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--json", action="store_true", help="print one JSON document")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mda", description="Mini Data Agent application entry point (research preview).")
    parser.add_argument("--version", action="version", version=f"mda {package_version()}")
    sub = parser.add_subparsers(dest="command", required=True)

    health = sub.add_parser("health", help="check the installation (and optionally one workspace)")
    health.add_argument("--workspace")
    _json_arg(health)

    # `import` forwards its own arguments to the importer CLI (see main()); listed here for --help.
    sub.add_parser("import", help="import local CSV/Parquet/DuckDB files into a new private workspace (mda import --help)", add_help=False)

    inspect_cmd = sub.add_parser("inspect", help="show a workspace summary and import provenance (no kernel call)")
    _workspace_arg(inspect_cmd)
    _json_arg(inspect_cmd)

    semantic = sub.add_parser("semantic", help="operator semantic document")
    ssub = semantic.add_subparsers(dest="semantic_command", required=True)
    install = ssub.add_parser("install", help="validate, seal and install an operator-confirmed document")
    _workspace_arg(install)
    install.add_argument("--document", required=True)
    install.add_argument("--name", default="semantic.json")
    install.add_argument("--replace", action="store_true")
    _json_arg(install)
    show = ssub.add_parser("show", help="read the confirmed catalog through the kernel")
    _workspace_arg(show)
    _json_arg(show)

    from mini_data_agent.pro import cli as pro_cli

    pro_cli.register(sub, ssub)

    explore = sub.add_parser("explore", help="Data Explorer: observations and hybrid candidates")
    esub = explore.add_subparsers(dest="explore_command", required=True)
    report = esub.add_parser("report", help="deterministic catalog, profile and relationship report")
    _workspace_arg(report)
    _json_arg(report)
    describe = esub.add_parser("describe", help="describe one asset")
    _workspace_arg(describe)
    describe.add_argument("--asset", required=True)
    _json_arg(describe)
    cand = esub.add_parser("candidates", help="hybrid candidate/profile run (scripted offline, or real with explicit opt-in)")
    _workspace_arg(cand)
    cand.add_argument("--task", choices=["candidate", "profile"], default="candidate")
    cand.add_argument("--mode", choices=["scripted", "real"], default="scripted")
    cand.add_argument("--model")
    cand.add_argument("--accept-egress", action="store_true", help="allow bounded observations to leave this machine (real mode only)")
    cand.add_argument("--goal")
    cand.add_argument("--max-tool-calls", type=int)
    _json_arg(cand)

    bi = sub.add_parser("bi", help="Trusted BI: operator-confirmed metrics")
    bsub = bi.add_subparsers(dest="bi_command", required=True)
    metrics = bsub.add_parser("metrics", help="list confirmed metrics")
    _workspace_arg(metrics)
    _json_arg(metrics)
    compute = bsub.add_parser("compute", help="compute one confirmed metric (deterministic workflow, zero model calls)")
    _workspace_arg(compute)
    compute.add_argument("--metric", required=True)
    compute.add_argument("--version")
    _json_arg(compute)
    policy = bsub.add_parser("policy", help="authorized assets and static SQL-gate decisions")
    _workspace_arg(policy)
    _json_arg(policy)

    ui = sub.add_parser("ui", help="launch a Streamlit page on 127.0.0.1 (needs the [ui] extra)")
    ui.add_argument("app", choices=["explorer", "bi", "pro", "quality", "diagnosis", "sql", "semantic"])
    _workspace_arg(ui)
    ui.add_argument("--port", type=int, default=8501)

    demo = sub.add_parser("demo", help="sample domains")
    dsub = demo.add_subparsers(dest="demo_command", required=True)
    prep = dsub.add_parser("prepare", help="write a sample domain (CSV/Parquet/DuckDB, import config, semantic document)")
    prep.add_argument("--domain", required=True)
    prep.add_argument("--variant", help="professional domains only (retail_sales, logistics): clean, dq, volume_drop, price_cut, dup_load, sparse, journey, journey_fixed")
    prep.add_argument("--out", required=True)
    _json_arg(prep)
    run = dsub.add_parser("run", help="end to end: prepare, import, install semantics, run one application")
    run.add_argument("app", choices=["explorer", "bi"])
    run.add_argument("--domain", default="saas_billing")
    run.add_argument("--workdir", required=True, help="new directory for the demo files and workspace")
    run.add_argument("--mode", choices=["scripted", "real"], default="scripted")
    run.add_argument("--model")
    run.add_argument("--accept-egress", action="store_true")
    _json_arg(run)
    return parser


# ------------------------------------------------------------------ commands


def _health(args: argparse.Namespace) -> int:
    report: dict[str, Any] = {"mda": package_version(), "python": sys.version.split()[0]}
    problems = 0
    try:
        import duckdb
        import sqlglot

        report["duckdb"] = duckdb.__version__
        report["sqlglot"] = sqlglot.__version__
    except ImportError:
        report["duckdb"] = report["sqlglot"] = None
        problems += 1
    report["mcp_extra"] = importlib.util.find_spec("mcp") is not None
    report["ui_extra"] = importlib.util.find_spec("streamlit") is not None
    report["professional_extra"] = all(importlib.util.find_spec(name) is not None for name in ("great_expectations", "scipy", "ruptures", "metricflow_semantic_interfaces"))
    try:
        from mini_data_agent.runtime_stub import run_preflight_report

        pre = run_preflight_report()
        report["kernel_preflight"] = bool(pre.get("duckdb_version"))
        problems += 0 if report["kernel_preflight"] else 1
    except Exception:  # noqa: BLE001 - report, do not crash
        report["kernel_preflight"] = False
        problems += 1
    if args.workspace:
        from mini_data_agent.app.session import AppSession

        try:
            session = AppSession.open(args.workspace)
            report["workspace"] = {"ok": True, "snapshot_id": session.snapshot_id, "semantic_bound": session.semantic_config is not None}
        except AppError as exc:
            report["workspace"] = {"ok": False, "code": exc.code, "message": exc.safe_message}
            problems += 1
    report["status"] = "ok" if problems == 0 else "unhealthy"
    if args.json:
        _emit(report)
    else:
        for key, value in report.items():
            print(f"{key:16}: {value}")
    return 0 if problems == 0 else 1


def _import(args: argparse.Namespace) -> int:  # pragma: no cover - dispatched before parsing
    raise AssertionError("import is dispatched in main()")


def _inspect(args: argparse.Namespace) -> int:
    from mini_data_agent.app.workspace import summarize

    summary = summarize(args.workspace)
    payload = {
        "workspace_scope": summary.scope_id,
        "snapshot_id": summary.snapshot_id,
        "dataset": summary.dataset,
        "imported_by_mda": summary.imported,
        "semantic_installed": summary.semantic_present,
        "hidden_assets": summary.hidden_assets,
        "limits": summary.limits,
        "assets": [
            {
                "asset_id": a.asset_id,
                "rows": a.rows,
                "source_format": a.source_format,
                "source_sha256": a.source_sha256,
                "renamed_columns": a.renamed_columns,
                "columns": [{"name": n, "type": t} for n, t in a.columns],
            }
            for a in summary.assets
        ],
    }
    if args.json:
        _emit(payload)
        return 0
    print(f"Scope {summary.scope_id}  snapshot {summary.snapshot_id}")
    print(f"Dataset {summary.dataset}  imported by mda: {summary.imported}  semantic installed: {summary.semantic_present}")
    for asset in payload["assets"]:
        print(f"\n{asset['asset_id']}  rows={asset['rows']}  source={asset['source_format']}  sha256={clean(asset['source_sha256'])}")
        print("\n".join(table(asset["columns"], ["name", "type"])))
    if summary.hidden_assets:
        print(f"\nHidden (stored, outside the authorized scope): {', '.join(clean(n) for n in summary.hidden_assets)}")
    return 0


def _semantic(args: argparse.Namespace) -> int:
    if args.semantic_command in ("propose", "import-metricflow", "drafts", "approve"):
        from mini_data_agent.pro import cli as pro_cli

        return int(pro_cli.dispatch_semantic(args))
    if args.semantic_command == "install":
        from mini_data_agent.app.workspace import install_semantic, read_document

        info = install_semantic(args.workspace, read_document(args.document), filename=args.name, replace=args.replace)
        if args.json:
            _emit({"status": "installed", **info})
        else:
            print(f"installed {info['file']}  canonical_hash={info['canonical_hash']}")
            for metric in info["metrics"]:
                print(f"  - {metric['metric_id']} v{metric['version']} ({metric['operation']})")
        return 0
    from mini_data_agent.app.bi import confirmed_metrics
    from mini_data_agent.app.session import AppSession

    session = AppSession.open(args.workspace)
    entries, observation = confirmed_metrics(session)
    if args.json:
        _emit({**observation.as_dict(), "metrics": [e.__dict__ for e in entries]})
    else:
        print(observation_text(observation, title="Confirmed semantics"))
        if entries:
            print()
            print("\n".join(table([e.__dict__ for e in entries], ["metric_id", "version", "label", "operation", "unit"])))
    return exit_code_for(observation.status)


def _explore(args: argparse.Namespace) -> int:
    from mini_data_agent.app.session import AppSession

    if args.explore_command == "candidates":
        return _candidates(args)
    session = AppSession.open(args.workspace)
    if args.explore_command == "describe":
        observation = session.describe(args.asset)
        _emit(observation.as_dict()) if args.json else print(observation_text(observation, title=f"Describe {args.asset}"))
        return exit_code_for(observation.status)
    from mini_data_agent.app.analysis import explore

    report = explore(session)
    _emit(report.as_dict()) if args.json else print(exploration_text(report))
    return exit_code_for(report.status)


def _candidates(args: argparse.Namespace) -> int:
    from mini_data_agent.app.runner import HybridRequest, run_hybrid

    request = HybridRequest(
        workspace=Path(args.workspace),
        task_kind=args.task,
        real=args.mode == "real",
        model=args.model,
        accept_egress=args.accept_egress,
        goal=args.goal,
        max_tool_calls=args.max_tool_calls,
    )
    run = run_hybrid(request)
    if args.json:
        _emit(run.as_dict())
    else:
        print(_hybrid_text(run))
    if run.status == "BLOCKED":
        return EXIT_BLOCKED
    if run.status == "REFUSED":
        return EXIT_REFUSED
    return exit_code_for(run.status)


def _hybrid_text(run: Any) -> str:
    from mini_data_agent.app.render import STATUS_MEANING, evidence_section

    lines = ["Hybrid run", "=========="]
    lines.append(f"Mode          : {run.label}")
    lines.append(f"Status        : {STATUS_MEANING.get(run.status, run.status)}")
    if run.reason:
        lines.append(f"Reason        : {clean(run.reason, 600)}")
    if run.ran:
        lines.append(f"Exit code     : {run.exit_code}   duration {run.duration_s:.2f}s   model calls {run.model_calls}")
    lines.append("Needs operator verification: yes. " + run.note)
    for proposal in run.proposals:
        lines.append(f"  - [{proposal.kind}] {clean(proposal.subject)} -> {clean(proposal.definition)} assessed={clean(proposal.assessed)} approved={proposal.approved} evidence={proposal.evidence_ids}")
    for entry in run.profiles:
        lines.append(f"  - profile {clean(entry)}")
    limits = (run.result or {}).get("limitations") or []
    if limits:
        lines += ["", "Limitations:"] + [f"  - {clean(item, 500)}" for item in limits]
    lines += evidence_section(run.evidence)
    return "\n".join(lines)


def _bi(args: argparse.Namespace) -> int:
    from mini_data_agent.app import bi
    from mini_data_agent.app.session import AppSession

    if args.bi_command == "policy":
        view = bi.policy_view(args.workspace)
        if args.json:
            _emit({**view, "decisions": [d.__dict__ for d in view["decisions"]]})
            return 0
        print(f"Scope {view['scope_id']} (policy {view['policy_version']})")
        for asset in view["assets"]:
            print(f"  - {asset['asset_id']}: {', '.join(asset['columns'])}")
        print("\n".join(table([d.__dict__ for d in view["decisions"]], ["label", "decision", "reason", "statement"])))
        print("\n" + view["note"])
        return 0
    session = AppSession.open(args.workspace)
    if args.bi_command == "metrics":
        entries, observation = bi.confirmed_metrics(session)
        if args.json:
            _emit({**observation.as_dict(), "metrics": [e.__dict__ for e in entries]})
        elif entries:
            print("\n".join(table([e.__dict__ for e in entries], ["metric_id", "version", "label", "operation", "unit"])))
        else:
            print(observation_text(observation, title="No confirmed metrics"))
        return exit_code_for(observation.status)
    observation = bi.compute_metric(session, args.metric, args.version)
    if args.json:
        _emit(observation.as_dict())
    else:
        print(observation_text(observation, title=f"Trusted BI: {args.metric}"))
    if observation.status == "completed" and not observation.certified:
        return 3
    return exit_code_for(observation.status)


def _ui(args: argparse.Namespace) -> int:
    if importlib.util.find_spec("streamlit") is None:
        sys.stderr.write('mda: streamlit is not installed; run: pip install "mini-data-agent[ui]"\n')
        return 2
    from mini_data_agent.app.workspace import check_workspace

    root = check_workspace(args.workspace)
    if not 1024 <= args.port <= 65535:
        sys.stderr.write("mda: port must be 1024-65535\n")
        return 2
    page = Path(__file__).resolve().parent / "ui" / ("pro_app.py" if args.app == "pro" else f"{args.app}_page.py")
    command = [
        sys.executable,
        "-m",
        "streamlit",
        "run",
        str(page),
        "--server.address",
        "127.0.0.1",
        "--server.port",
        str(args.port),
        "--server.headless",
        "true",
        "--browser.gatherUsageStats",
        "false",
        "--",
        "--workspace",
        str(root),
    ]
    return subprocess.call(command, env={**os.environ})


def _demo(args: argparse.Namespace) -> int:
    from mini_data_agent.app import demo

    if args.demo_command == "prepare":
        info = demo.prepare(args.domain, args.out, args.variant)
        _emit(info) if args.json else print(f"wrote {len(info['files'])} files to {info['directory']}\nnext: mda import --workspace WS --config {info['directory']}/import.json")
        return 0
    return _demo_run(args)


def _demo_run(args: argparse.Namespace) -> int:
    from mini_data_agent.app import demo
    from mini_data_agent.app.session import AppSession
    from mini_data_agent.app.workspace import install_semantic, read_document
    from mini_data_agent.importer import import_workspace, load_config_file

    work = Path(args.workdir)
    files = work / "files"
    if os.path.lexists(work):
        raise AppError("demo_exists", "workdir already exists; choose a new one")
    from mini_data_agent.secure_fs import make_private_dir

    if not work.parent.is_dir():
        raise AppError("demo_parent_missing", "the parent of the workdir does not exist")
    make_private_dir(work)
    demo.prepare(args.domain, files)
    config_name = "import_with_duckdb.json" if args.domain == "field_service" else "import.json"
    report = import_workspace(load_config_file(files / config_name), work / "workspace")
    installed = install_semantic(report.workspace, read_document(files / "semantic.json"))
    sys.stderr.write(f"demo: workspace {report.workspace} snapshot {report.snapshot_id[:21]}… semantic {installed['canonical_hash'][:16]}…\n")
    if args.app == "bi":
        from mini_data_agent.app import bi

        session = AppSession.open(report.workspace)
        entries, _ = bi.confirmed_metrics(session)
        results = [bi.compute_metric(session, e.metric_id, e.version) for e in entries]
        if args.json:
            _emit({"app": "trusted-bi", "mode": "workflow (deterministic, zero model calls)", "workspace": str(report.workspace), "results": [r.as_dict() for r in results]})
        else:
            print("Trusted BI demo (workflow mode, deterministic, zero model calls)")
            for r in results:
                print()
                print(observation_text(r, title=f"{r.arguments['metric_id']} v{r.arguments['version']}"))
        return 0 if all(r.certified for r in results) else 3
    from mini_data_agent.app.analysis import explore
    from mini_data_agent.app.runner import HybridRequest, run_hybrid

    session = AppSession.open(report.workspace)
    exploration = explore(session)
    run = run_hybrid(
        HybridRequest(
            workspace=report.workspace,
            task_kind="candidate",
            real=args.mode == "real",
            model=args.model,
            accept_egress=args.accept_egress,
        )
    )
    if args.json:
        _emit({"app": "data-explorer", "workspace": str(report.workspace), "exploration": exploration.as_dict(), "hybrid": run.as_dict()})
    else:
        print("Data Explorer demo")
        print(exploration_text(exploration))
        print()
        print(_hybrid_text(run))
    if run.status == "BLOCKED":
        return EXIT_BLOCKED
    if run.status == "REFUSED":
        return EXIT_REFUSED
    return exit_code_for(run.status if exploration.status == "completed" else exploration.status)


def _pro_command(args: argparse.Namespace) -> int:
    from mini_data_agent.pro import cli as pro_cli

    return pro_cli.dispatch(args)


_HANDLERS = {
    "quality": _pro_command,
    "diagnose": _pro_command,
    "sql": _pro_command,
    "pro": _pro_command,
    "health": _health,
    "import": _import,
    "inspect": _inspect,
    "semantic": _semantic,
    "explore": _explore,
    "bi": _bi,
    "ui": _ui,
    "demo": _demo,
}


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments and arguments[0] == "import":
        from mini_data_agent.importer.cli import main as import_main

        return import_main(arguments[1:], prog="mda import")
    parser = build_parser()
    try:
        args = parser.parse_args(arguments)
    except SystemExit as exc:
        return 0 if exc.code in (0, None) else 2
    try:
        return int(_HANDLERS[args.command](args))
    except AppError as exc:
        return _fail(exc, args)
    except DeadlineExpired as exc:
        return _fail(AppError("deadline_exceeded", f"the operation deadline was reached at {exc.stage}; the result is partial or absent"), args)
    except KeyboardInterrupt:  # pragma: no cover
        return 130
    except Exception:  # noqa: BLE001 - never print a traceback with data in it
        sys.stderr.write("mda: run_error\n")
        return 1


if __name__ == "__main__":
    sys.exit(main())
