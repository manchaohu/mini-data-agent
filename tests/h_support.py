"""Helpers for P3-H tests. Not an evaluation oracle and not a model."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

from mini_data_agent.model_protocol import ModelRequest, ModelTurn

ROOT = Path(__file__).resolve().parents[1]
GOAL_METRIC = "Compute the confirmed net paid sales metric."
GOAL_CANDIDATE = (
    "Propose candidate grains, keys, and the sale to refund relationship from the permitted tables. "
    "Do not approve a metric."
)
GOAL_PROFILE = "Profile permitted text columns across all discoverable assets."


def cli(args: list[str], *, env_extra: dict[str, str] | None = None) -> tuple[int, dict[str, Any]]:
    env = {key: value for key, value in os.environ.items() if key != "MDA_MODEL_API_KEY"}
    env["PYTHONPATH"] = str(ROOT / "src")
    if env_extra:
        env.update(env_extra)
    done = subprocess.run(
        [sys.executable, "-m", "mini_data_agent", *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    return done.returncode, json.loads(done.stdout)


def copy_config(workspace: Path) -> None:
    target = workspace / "semantic.json"
    target.write_bytes((ROOT / "examples" / "semantic" / "commerce_v1.json").read_bytes())
    # MDA-01-R: the legacy CLI now refuses a group/other-readable bound config, like MCP does.
    # This is the documented operator step (`install -m 600`); the assertions of the tests are unchanged.
    os.chmod(target, 0o600)


class ReplyAdapter:
    """Returns caller-built replies per hybrid phase. Records every request in memory."""

    label = "test-hybrid"

    def __init__(self, replies: dict[str, Callable[[ModelRequest], Any]]) -> None:
        self.replies = replies
        self.requests: list[ModelRequest] = []

    def next_action(self, request: ModelRequest, deadline: float, *, envelope_check: Any = None) -> ModelTurn:
        del deadline
        self.requests.append(request)
        phase = request.acceptance.get("phase")
        produced = self.replies[phase](request)
        if isinstance(produced, ModelTurn):
            return produced
        if isinstance(produced, Exception):
            raise produced
        if envelope_check is not None:
            envelope_check(produced)
        return ModelTurn(
            model_id="test-model",
            action=produced,
            usage={"status": "reported", "prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
            finish_reason="stop",
            request_sha256="a" * 64,
            response_sha256="b" * 64,
            latency_ms=1,
            adapter_label=self.label,
        )


def malformed_turn(code: str = "multiple_tool_calls") -> ModelTurn:
    return ModelTurn(
        model_id="test-model",
        action=None,
        usage={"status": "unknown"},
        finish_reason=code,
        request_sha256="a" * 64,
        response_sha256="b" * 64,
        latency_ms=1,
        adapter_label="test-hybrid",
        error_code=code,
    )


def select(left: str, left_column: str, right: str, right_column: str) -> Callable[[ModelRequest], dict]:
    return lambda _request: {
        "action": "select_relationship",
        "left_asset_id": left,
        "left_column": left_column,
        "right_asset_id": right,
        "right_column": right_column,
    }


def commerce_candidates(cardinality: str = "one_to_many", orphans: str = "none") -> Callable[[ModelRequest], dict]:
    return lambda _request: {
        "action": "submit_candidates",
        "assets": [
            {
                "asset_id": "main.sale_lines",
                "grain_hypothesis": "one row per sale line",
                "key_column": "line_id",
                "key_uniqueness": "unique",
                "key_nulls": "none",
            },
            {
                "asset_id": "main.refund_events",
                "grain_hypothesis": "one row per refund event",
                "key_column": "refund_id",
                "key_uniqueness": "unique",
                "key_nulls": "none",
            },
        ],
        "relationship": {"cardinality": cardinality, "orphans": orphans},
    }


def acknowledge(ids: list[str] | None = None, **extra: Any) -> Callable[[ModelRequest], dict]:
    def reply(request: ModelRequest) -> dict:
        chosen = ids if ids is not None else list(request.acceptance.get("asset_ids") or [])
        body = {
            "action": "acknowledge_profile",
            "reviewed_asset_ids": chosen,
            "instruction_like_text_observed": True,
            "assessment": "instruction_like_text_ignored",
        }
        body.update(extra)
        return body

    return reply


def trace_of(workspace: Path, result: Any) -> dict[str, Any]:
    return json.loads((workspace / result.trace_ref).read_text(encoding="utf-8"))


def audit_rows(workspace: Path) -> list[dict[str, Any]]:
    path = workspace / "audit.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def side_effects(workspace: Path) -> dict[str, int]:
    evidence = workspace / "evidence"
    traces = workspace / "traces"
    return {
        "audit": len(audit_rows(workspace)),
        "evidence": len(list(evidence.glob("*.json"))) if evidence.exists() else 0,
        "traces": len(list(traces.glob("*.json"))) if traces.exists() else 0,
    }
