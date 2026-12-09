"""Operator CLI.

Stdout carries one JSON document. Diagnostics go to stderr. Stub scenarios
keep the P1 flags. Real mode calls the configured provider. Scripted mode
runs the dynamic loop with the labeled scripted adapter and does not use a
scenario plan.

P3-H adds an optional ``--execution-mode autonomous|hybrid|workflow``. When
it is omitted the legacy behavior is unchanged. The compatibility table is
``execution_modes.COMPATIBILITY``; an unsupported combination is a run_error
before any workspace or provider work. Workflow omits ``--mode`` and never
builds a model adapter.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from mini_data_agent.acceptance import acceptance_for_task_kind
from mini_data_agent.agent_loop import run_agent
from mini_data_agent.budgets import BudgetConfigError, checked_budget
from mini_data_agent.commerce_fixture import create_commerce_fixture, known_commerce_datasets
from mini_data_agent.contracts import ContractError
from mini_data_agent.evidence import redact_text
from mini_data_agent.execution_modes import (
    EXECUTION_AUTONOMOUS,
    EXECUTION_MODES,
    EXECUTION_WORKFLOW,
    Combination,
    ModeCombinationError,
    check_combination,
)
from mini_data_agent.hybrid import run_hybrid_candidate, run_hybrid_profile
from mini_data_agent.hybrid_scripted import HybridScriptedAdapter
from mini_data_agent.orchestrator import run_workflow
from mini_data_agent.fixtures import FixtureError, create_fixture
from mini_data_agent.inventory import create_inventory_fixture, known_datasets
from mini_data_agent.model_adapter import OpenAICompatibleAdapter, require_model_config
from mini_data_agent.model_protocol import ConfigError
from mini_data_agent.preflight import PreflightError
from mini_data_agent.secure_fs import (
    existing_workspace_problem,
    fixture_target_problem,
    problem_message,
)
from mini_data_agent.runtime_stub import (
    exit_code,
    input_error,
    result_json,
    run_preflight_report,
    run_scenario,
)
from mini_data_agent.scripted_adapter import ScriptedModelAdapter


def _emit(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload, sort_keys=True, indent=2, ensure_ascii=False, allow_nan=False))
    sys.stdout.write("\n")


def _diag(message: str) -> None:
    sys.stderr.write(redact_text(message) + "\n")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mini_data_agent", exit_on_error=False)
    sub = parser.add_subparsers(dest="command")
    fixture = sub.add_parser("fixture", exit_on_error=False)
    fixture.add_argument("--workspace", required=True)
    fixture.add_argument("--dataset", required=False)
    run = sub.add_parser("run", exit_on_error=False)
    run.add_argument("--workspace", required=True)
    # --mode stays mandatory on every legacy path. Only the explicit
    # workflow execution mode runs without it (ADR-0008).
    run.add_argument("--mode", required=False)
    run.add_argument("--execution-mode", required=False, choices=list(EXECUTION_MODES))
    run.add_argument("--scenario", required=False)
    run.add_argument("--goal", required=False)
    run.add_argument("--model", required=False)
    # "--e" was a unique abbreviation of --endpoint before --execution-mode
    # existed. The explicit alias keeps that legacy spelling working.
    run.add_argument("--endpoint", "--e", dest="endpoint", required=False)
    run.add_argument("--task-id", required=False)
    run.add_argument("--max-rounds", type=int, required=False)
    run.add_argument("--max-actions", type=int, required=False)
    run.add_argument("--max-tool-calls", type=int, required=False)
    run.add_argument("--deadline-s", type=float, required=False)
    run.add_argument("--model-timeout-s", type=float, required=False)
    run.add_argument("--thinking", required=False, choices=["disabled"])
    run.add_argument("--dispatch", required=False, choices=["submit_action"])
    run.add_argument("--task-kind", required=False, choices=["candidate", "profile", "metric"])
    run.add_argument("--metric-id", required=False)
    run.add_argument("--metric-version", required=False)
    run.add_argument("--semantic-config", required=False)
    sub.add_parser("preflight", exit_on_error=False)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code
        if code in (0, None):
            return 0
        _emit(input_error("invalid command").to_dict())
        return 2
    except argparse.ArgumentError:
        _emit(input_error("invalid command").to_dict())
        return 2
    if args.command is None:
        _emit(input_error("invalid command").to_dict())
        return 2
    try:
        if args.command == "preflight":
            report = run_preflight_report()
            _emit(report)
            return 0 if report.get("duckdb_version") else 2
        if args.command == "fixture":
            run_preflight_report_or_fail()
            # MDA-01-R M1: only a new directory or an empty owner-private one; never
            # an existing workspace, a non-empty or foreign-owned or loose directory.
            target_problem = fixture_target_problem(Path(args.workspace))
            if target_problem is not None:
                raise FixtureError(target_problem, f"{target_problem}: {problem_message(target_problem)}")
            dataset = args.dataset or "orders"
            if dataset == "orders":
                manifest = create_fixture(Path(args.workspace))
            elif dataset in known_datasets():
                manifest = create_inventory_fixture(Path(args.workspace), dataset)
            elif dataset in known_commerce_datasets():
                manifest = create_commerce_fixture(Path(args.workspace), dataset)
            else:
                raise FixtureError("unknown_dataset", "dataset is not available")
            payload = {
                "status": "ok",
                "workspace": str(Path(args.workspace).resolve()),
                "snapshot_id": manifest["snapshot_id"],
                "database": manifest["database_file"],
            }
            if dataset != "orders":
                payload["dataset"] = dataset
            _emit(payload)
            return 0
        if args.command == "run":
            result = _run_command(args)
            _emit(json.loads(result_json(result)))
            return exit_code(result.status)
    except (FixtureError, PreflightError, ContractError, ConfigError, BudgetConfigError) as exc:
        _diag(exc.safe_message)
        _emit(input_error(exc.safe_message).to_dict())
        return 2
    except Exception:
        _diag("run_error")
        _emit(input_error("run_error").to_dict())
        return 2
    _emit(input_error("invalid command").to_dict())
    return 2


def _run_command(args: argparse.Namespace):
    execution_mode = getattr(args, "execution_mode", None)
    if execution_mode is None and args.mode is None:
        return input_error("invalid command")
    if execution_mode is not None:
        try:
            combination = check_combination(execution_mode, vars(args))
        except ModeCombinationError as exc:
            return input_error(exc.safe_message)
        if combination is not None and combination.execution_mode != EXECUTION_AUTONOMOUS:
            return _run_task_bound(args, combination)
    return _run_legacy(args, execution_mode)


def _workspace_gate(args: argparse.Namespace, semantic_config: str | None = None):
    """MDA-01-R M1: owner/private/bound-file check before any model, provider, data or workspace work.

    Same check as the MCP server and the application commands. Returns an input
    error (exit 2, stable code, no path) or None. Never creates or chmods anything.
    """

    problem = existing_workspace_problem(Path(args.workspace), semantic_config=semantic_config)
    if problem is None:
        return None
    message = f"{problem}: {problem_message(problem)}"
    _diag(message)
    return input_error(message)


def _run_task_bound(args: argparse.Namespace, combination: Combination):
    """Workflow and hybrid. Validation is complete before any side effect."""

    if not args.goal:
        return input_error("goal is required")
    budget = _budget_from_args(args)
    if combination.execution_mode == EXECUTION_WORKFLOW:
        acceptance, semantic_config = _semantic_args(args)
        assert acceptance is not None
        refused = _workspace_gate(args, semantic_config)
        if refused is not None:
            return refused
        return run_workflow(
            Path(args.workspace),
            goal=args.goal,
            metric_id=acceptance["metric_id"],
            metric_version=acceptance["version"],
            semantic_config=semantic_config,
            task_id=args.task_id,
            budget=budget,
        )
    refused = _workspace_gate(args, getattr(args, "semantic_config", None))
    if refused is not None:
        return refused
    runner = run_hybrid_candidate if combination.task_kind == "candidate" else run_hybrid_profile
    if combination.model_mode == "scripted":
        return runner(
            Path(args.workspace),
            goal=args.goal,
            adapter=HybridScriptedAdapter(),
            run_mode="scripted",
            task_id=args.task_id,
            budget=budget,
        )
    if not args.model:
        return input_error("real mode requires a model")
    config = require_model_config(
        args.model,
        args.endpoint,
        timeout_s=budget.model_deadline_s,
        max_output_tokens=budget.max_output_tokens,
        thinking=args.thinking,
        dispatch=args.dispatch,
    )
    return runner(
        Path(args.workspace),
        goal=args.goal,
        adapter=OpenAICompatibleAdapter(config),
        run_mode="real",
        task_id=args.task_id,
        budget=budget,
        model_version=config.model_id,
    )


def _run_legacy(args: argparse.Namespace, execution_mode: str | None):
    if getattr(args, "thinking", None) and args.mode != "real":
        return input_error("thinking disabled is only available in real mode")
    if getattr(args, "dispatch", None) and args.mode != "real":
        return input_error("submit_action dispatch is only available in real mode")
    if getattr(args, "task_kind", None) and args.mode == "stub":
        return input_error("task kind is not used in stub mode")
    if args.mode == "stub":
        if not args.scenario:
            return input_error("scenario is required in stub mode")
        refused = _workspace_gate(args)
        if refused is not None:
            return refused
        result = run_scenario(Path(args.workspace), args.scenario, task_id=args.task_id)
        if execution_mode == EXECUTION_AUTONOMOUS:
            from dataclasses import replace

            result = replace(
                result,
                execution={
                    "execution_mode": EXECUTION_AUTONOMOUS,
                    "model_calls": 0,
                    "token_usage": {"status": "unknown"},
                    "model_id": None,
                    "tool_attempts": {"orchestrator": 0, "model": 0},
                    "note": "stub scenario plan; not a model run",
                    "terminal_status": result.status,
                },
            )
        return result
    if args.scenario:
        return input_error("scenario plans are not used outside stub mode")
    if not args.goal:
        return input_error("goal is required")
    budget = _budget_from_args(args)
    acceptance, semantic_config = _semantic_args(args)
    if args.mode == "scripted":
        if args.model or args.endpoint:
            return input_error("scripted mode does not accept a model or endpoint")
        refused = _workspace_gate(args, semantic_config)
        if refused is not None:
            return refused
        return run_agent(
            Path(args.workspace),
            goal=args.goal,
            run_mode="scripted",
            adapter=ScriptedModelAdapter(),
            task_id=args.task_id,
            budget=budget,
            acceptance=acceptance,
            semantic_config=semantic_config,
            execution_mode=execution_mode,
        )
    if args.mode == "real":
        if not args.model:
            return input_error("real mode requires a model")
        refused = _workspace_gate(args, semantic_config)
        if refused is not None:
            return refused
        config = require_model_config(
            args.model,
            args.endpoint,
            timeout_s=budget.model_deadline_s,
            max_output_tokens=budget.max_output_tokens,
            thinking=args.thinking,
            dispatch=args.dispatch,
        )
        return run_agent(
            Path(args.workspace),
            goal=args.goal,
            run_mode="real",
            adapter=OpenAICompatibleAdapter(config),
            task_id=args.task_id,
            budget=budget,
            model_version=config.model_id,
            acceptance=acceptance,
            semantic_config=semantic_config,
            execution_mode=execution_mode,
        )
    return input_error("unsupported mode")


def _semantic_args(args: argparse.Namespace) -> tuple[dict | None, str | None]:
    kind = getattr(args, "task_kind", None)
    config_name = getattr(args, "semantic_config", None)
    if config_name is not None and (
        not isinstance(config_name, str) or config_name != Path(config_name).name or config_name.startswith(".")
    ):
        raise ContractError("malformed_arguments", "semantic config name is invalid")
    if kind is None:
        if config_name or getattr(args, "metric_id", None) or getattr(args, "metric_version", None):
            raise ContractError("malformed_arguments", "task kind is required")
        return None, None
    try:
        acceptance = acceptance_for_task_kind(
            kind,
            metric_id=getattr(args, "metric_id", None),
            metric_version=getattr(args, "metric_version", None),
        )
    except ValueError as exc:
        raise ContractError("malformed_arguments", "metric id and version are required") from exc
    return acceptance, config_name


def _budget_from_args(args: argparse.Namespace):
    overrides = {}
    if args.max_rounds is not None:
        overrides["max_rounds"] = args.max_rounds
    if args.max_actions is not None:
        overrides["max_actions"] = args.max_actions
    if args.max_tool_calls is not None:
        overrides["max_tool_attempts"] = args.max_tool_calls
    if args.deadline_s is not None:
        overrides["run_deadline_s"] = args.deadline_s
    if args.model_timeout_s is not None:
        overrides["model_deadline_s"] = args.model_timeout_s
    try:
        return checked_budget(**overrides)
    except BudgetConfigError as exc:
        raise ConfigError("invalid_budget", exc.safe_message) from exc


def run_preflight_report_or_fail() -> None:
    report = run_preflight_report()
    if not report.get("duckdb_version"):
        raise PreflightError(
            str(report.get("error_code") or "preflight_failed"),
            str(report.get("safe_message") or "preflight failed"),
        )


if __name__ == "__main__":
    sys.exit(main())
