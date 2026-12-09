"""Explicit execution-mode routing (ADR-0008, P3-H).

The operator chooses the execution mode. Nothing here reads the goal text,
the workspace, the environment, or a provider. A combination outside the
table fails before any side effect, and there is no fallback between modes.

| execution mode | --mode            | --task-kind                 | model / provider flags |
|----------------|-------------------|-----------------------------|------------------------|
| (omitted)      | stub/scripted/real| legacy rules                | legacy rules           |
| autonomous     | stub/scripted/real| legacy rules                | legacy rules           |
| workflow       | must be omitted   | metric (id + version)       | all rejected           |
| hybrid         | scripted or real  | candidate or profile        | real: as legacy real   |
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

EXECUTION_AUTONOMOUS = "autonomous"
EXECUTION_HYBRID = "hybrid"
EXECUTION_WORKFLOW = "workflow"
EXECUTION_MODES = (EXECUTION_AUTONOMOUS, EXECUTION_HYBRID, EXECUTION_WORKFLOW)

COMPATIBILITY: dict[str, dict[str, Any]] = {
    EXECUTION_AUTONOMOUS: {
        "model_modes": ("stub", "scripted", "real"),
        "task_kinds": "legacy",
    },
    EXECUTION_WORKFLOW: {
        "model_modes": (None,),
        "task_kinds": ("metric",),
        "rejected_flags": (
            "mode",
            "model",
            "endpoint",
            "thinking",
            "dispatch",
            "scenario",
            "max_rounds",
            "max_actions",
            "model_timeout_s",
        ),
    },
    EXECUTION_HYBRID: {
        "model_modes": ("scripted", "real"),
        "task_kinds": ("candidate", "profile"),
        "rejected_flags": ("scenario", "metric_id", "metric_version", "semantic_config"),
    },
}

_FLAG_LABELS = {
    "mode": "--mode",
    "model": "--model",
    "endpoint": "--endpoint",
    "thinking": "--thinking",
    "dispatch": "--dispatch",
    "scenario": "--scenario",
    "max_rounds": "--max-rounds",
    "max_actions": "--max-actions",
    "model_timeout_s": "--model-timeout-s",
    "metric_id": "--metric-id",
    "metric_version": "--metric-version",
    "semantic_config": "--semantic-config",
}


@dataclass(frozen=True)
class Combination:
    execution_mode: str
    model_mode: str | None
    task_kind: str | None


class ModeCombinationError(Exception):
    def __init__(self, safe_message: str) -> None:
        super().__init__(safe_message)
        self.code = "unsupported_combination"
        self.safe_message = safe_message


def check_combination(execution_mode: str | None, flags: dict[str, Any]) -> Combination | None:
    """Return the accepted combination, or None for the legacy path.

    ``flags`` holds the parsed CLI values by attribute name. This function
    only inspects them. It never opens the workspace or a provider.
    """

    if execution_mode is None:
        return None
    if execution_mode not in EXECUTION_MODES:
        raise ModeCombinationError("execution mode is not available")
    model_mode = flags.get("mode")
    kind = flags.get("task_kind")
    if execution_mode == EXECUTION_AUTONOMOUS:
        if model_mode not in COMPATIBILITY[EXECUTION_AUTONOMOUS]["model_modes"]:
            raise ModeCombinationError("autonomous execution requires --mode stub, scripted, or real")
        return Combination(execution_mode, model_mode, kind)
    rule = COMPATIBILITY[execution_mode]
    for name in rule["rejected_flags"]:
        if name == "mode" and execution_mode == EXECUTION_WORKFLOW:
            if flags.get("mode") is not None:
                raise ModeCombinationError("workflow execution does not use a model; omit --mode")
            continue
        if flags.get(name) is not None:
            raise ModeCombinationError(
                f"{execution_mode} execution does not accept {_FLAG_LABELS.get(name, name)}"
            )
    if model_mode not in rule["model_modes"]:
        if execution_mode == EXECUTION_HYBRID:
            raise ModeCombinationError("hybrid execution requires --mode scripted or real")
        raise ModeCombinationError("workflow execution does not use a model; omit --mode")
    if kind not in rule["task_kinds"]:
        if execution_mode == EXECUTION_WORKFLOW:
            raise ModeCombinationError("workflow execution supports only --task-kind metric")
        raise ModeCombinationError("hybrid execution supports only --task-kind candidate or profile")
    if execution_mode == EXECUTION_WORKFLOW:
        if not flags.get("metric_id") or not flags.get("metric_version"):
            raise ModeCombinationError("workflow execution requires --metric-id and --metric-version")
    if execution_mode == EXECUTION_HYBRID and model_mode != "real":
        for name in ("model", "endpoint", "thinking", "dispatch"):
            if flags.get(name) is not None:
                raise ModeCombinationError(
                    f"scripted hybrid execution does not accept {_FLAG_LABELS[name]}"
                )
    return Combination(execution_mode, model_mode, kind)
