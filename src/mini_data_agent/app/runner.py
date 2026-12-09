"""Hybrid runs through the public kernel CLI, with explicit labels (MDA-01 D).

Status values on ``HybridRun.status``: the kernel statuses when the kernel
ran, ``BLOCKED`` when a real run was requested without operator-configured
credentials or with the attempt cap reached, and ``REFUSED`` when a real run
was requested without the explicit egress opt-in. ``BLOCKED`` and ``REFUSED``
never start the kernel and nothing is substituted for the missing real run.
A scripted run is an offline adapter and is always labelled as such.

Candidates are proposals. They are never approved here, and the run status
for a candidate task is shown together with the fixed note that an operator
must confirm any definition in a semantic document.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mini_data_agent.app import AppError
from mini_data_agent.app.evidence import RunEvidence, decode_claim, load_run
from mini_data_agent.app.ledger import AttemptLedger, LedgerBlocked, LedgerError, Reservation
from mini_data_agent.app.workspace import check_workspace
from mini_data_agent.evidence import redact_text
from mini_data_agent.fixtures import load_sealed_workspace

API_KEY_ENV = "MDA_MODEL_API_KEY"
BASE_URL_ENV = "MDA_MODEL_BASE_URL"
MODEL_ENV = "MDA_MODEL"
SUBPROCESS_TIMEOUT_S = 150.0
_SECRET_NAME = re.compile(r"(API_KEY|API_TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTHORIZATION|TOKEN)", re.IGNORECASE)

LABEL_SCRIPTED = "hybrid / scripted adapter (offline, simulated; not a model)"
CANDIDATE_NOTE = (
    "Candidates are unconfirmed proposals (approved=false). They become definitions only when an operator "
    "writes and installs a semantic document; nothing here approves them."
)
GOALS = {
    "candidate": "Propose candidate grains, keys and relationships from the permitted assets. Do not approve a definition.",
    "profile": "Profile permitted text columns across all discoverable assets.",
}


def label_real(model: str) -> str:
    return f"hybrid / real model {model}"


@dataclass(frozen=True)
class HybridRequest:
    workspace: Path
    task_kind: str  # "candidate" or "profile"
    real: bool = False
    model: str | None = None
    accept_egress: bool = False
    goal: str | None = None
    max_tool_calls: int | None = None
    semantic_config: str | None = None


@dataclass
class Proposal:
    proposal_id: str
    kind: str
    subject: dict[str, Any]
    definition: dict[str, Any]
    assessed: str
    approved: bool
    evidence_ids: list[str]


@dataclass
class HybridRun:
    request: HybridRequest
    status: str
    label: str
    mode: str  # "scripted" or "real"
    argv: list[str] = field(default_factory=list)
    exit_code: int | None = None
    duration_s: float = 0.0
    result: dict[str, Any] | None = None
    reason: str | None = None
    stderr: str = ""
    evidence: RunEvidence | None = None
    proposals: list[Proposal] = field(default_factory=list)
    profiles: list[dict[str, Any]] = field(default_factory=list)

    @property
    def ran(self) -> bool:
        return self.exit_code is not None

    @property
    def model_calls(self) -> int:
        return int(((self.result or {}).get("execution") or {}).get("model_calls") or 0)

    @property
    def needs_verification(self) -> bool:
        """Always true for hybrid output: a person must confirm before any use."""

        return True

    @property
    def note(self) -> str:
        return CANDIDATE_NOTE

    def command_line(self) -> str:
        parts = ["python" if i == 0 else part for i, part in enumerate(self.argv)]
        return " ".join(part if re.fullmatch(r"[A-Za-z0-9_./=:-]+", part) else "'" + part.replace("'", "'\\''") + "'" for part in parts)

    def as_dict(self) -> dict[str, Any]:
        execution = (self.result or {}).get("execution") or {}
        return {
            "mode": self.mode,
            "label": self.label,
            "status": self.status,
            "reason": self.reason,
            "exit_code": self.exit_code,
            "duration_s": round(self.duration_s, 2),
            "model_calls": self.model_calls,
            "model_id": execution.get("model_id"),
            "token_usage": execution.get("token_usage"),
            "needs_verification": self.needs_verification,
            "note": CANDIDATE_NOTE,
            "proposals": [p.__dict__ for p in self.proposals],
            "profiles": self.profiles,
            "limitations": (self.result or {}).get("limitations") or [],
            "evidence_ids": (self.result or {}).get("evidence_ids") or [],
            "evidence_verified": None if self.evidence is None else self.evidence.all_verified,
            "task_id": (self.result or {}).get("task_id"),
        }


def credentials_present() -> bool:
    return bool(os.environ.get(API_KEY_ENV, "").strip()) and bool(os.environ.get(BASE_URL_ENV, "").strip())


def child_environment(real: bool) -> dict[str, str]:
    """Environment for the kernel child. Secret-looking variables are dropped.

    A real run receives exactly ``MDA_MODEL_API_KEY`` and ``MDA_MODEL_BASE_URL``
    from the operator's environment. Every other secret-looking variable is
    removed from the child, real or scripted.
    """

    env = {k: v for k, v in os.environ.items() if not _SECRET_NAME.search(k) and k not in (BASE_URL_ENV, MODEL_ENV)}
    if real:
        env[API_KEY_ENV] = os.environ[API_KEY_ENV]
        env[BASE_URL_ENV] = os.environ[BASE_URL_ENV]
    return env


def build_argv(request: HybridRequest, model: str | None) -> list[str]:
    goal = request.goal or GOALS[request.task_kind]
    argv = [
        sys.executable,
        "-m",
        "mini_data_agent",
        "run",
        "--workspace",
        str(request.workspace),
        "--execution-mode",
        "hybrid",
        "--mode",
        "real" if request.real else "scripted",
    ]
    if request.real:
        argv += ["--model", str(model), "--thinking", "disabled", "--dispatch", "submit_action"]
    argv += ["--task-kind", request.task_kind]
    if request.max_tool_calls is not None:
        argv += ["--max-tool-calls", str(request.max_tool_calls)]
    argv += ["--goal", goal]
    return argv


def validate(request: HybridRequest) -> None:
    if request.task_kind not in GOALS:
        raise AppError("invalid_request", "task kind must be candidate or profile")
    goal = request.goal
    if goal is not None and (not goal.strip() or len(goal) > 500 or not goal.isprintable()):
        raise AppError("invalid_request", "goal must be 1 to 500 printable characters")
    if request.max_tool_calls is not None and not 1 <= request.max_tool_calls <= 8:
        raise AppError("invalid_request", "max tool calls must be between 1 and 8")
    if request.real and request.model is not None and not re.fullmatch(r"[A-Za-z0-9_.:/-]{1,128}", request.model):
        raise AppError("invalid_request", "model id has unsupported characters")


def _attempts_needed(task_kind: str) -> int:
    return 2 if task_kind == "candidate" else 1


def run_hybrid(request: HybridRequest, ledger: AttemptLedger | None = None) -> HybridRun:
    validate(request)
    root = check_workspace(request.workspace, semantic_config=request.semantic_config)
    model = (request.model or os.environ.get(MODEL_ENV) or "").strip() or None
    mode = "real" if request.real else "scripted"
    label = label_real(model or "(unset)") if request.real else LABEL_SCRIPTED
    reservation: Reservation | None = None
    if request.real:
        if not request.accept_egress:
            return HybridRun(
                request,
                "REFUSED",
                label,
                mode,
                reason="A real model run sends bounded observations of the authorized assets (asset and column names, "
                "types, aggregate counts, min/max values) to the configured provider. Pass the explicit egress opt-in to run one.",
            )
        if not credentials_present() or model is None:
            return HybridRun(
                request,
                "BLOCKED",
                label,
                mode,
                reason=f"{API_KEY_ENV}, {BASE_URL_ENV} and a model id ({MODEL_ENV} or --model) must be configured by the operator. "
                "No scripted result was substituted.",
            )
        ledger = ledger or AttemptLedger.from_environment()
        try:
            # Atomic: the upper bound of this run is reserved (durably, under a lock) before the kernel starts.
            reservation = ledger.reserve(model, _attempts_needed(request.task_kind), task=request.task_kind)
        except LedgerBlocked as exc:
            return HybridRun(request, "BLOCKED", label, mode, reason=f"{exc.safe_message}; the kernel was not started.")
        except LedgerError as exc:
            return HybridRun(request, "BLOCKED", label, mode, reason=f"The attempt ledger is unsafe or unusable ({exc.code}); the kernel was not started and nothing was reset.")
    argv = build_argv(HybridRequest(**{**request.__dict__, "workspace": root}), model)
    started = time.monotonic()
    try:
        done = subprocess.run(
            argv,
            env=child_environment(request.real),
            capture_output=True,
            text=True,
            timeout=SUBPROCESS_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired:
        run = HybridRun(request, "run_error", label, mode, argv=argv, duration_s=time.monotonic() - started, reason="kernel process exceeded the application timeout")
        _settle(ledger, reservation, run, reliable=False)
        return run
    duration = time.monotonic() - started
    stderr = redact_text(done.stderr or "")[:2000]
    try:
        result = json.loads(done.stdout)
    except json.JSONDecodeError:
        run = HybridRun(request, "run_error", label, mode, argv=argv, exit_code=done.returncode, duration_s=duration, stderr=stderr, reason="kernel output was not one JSON document")
        _settle(ledger, reservation, run, reliable=False)
        return run
    if not isinstance(result, dict):
        result = {}
    status = str(result.get("status", "run_error"))
    run = HybridRun(request, status, label, mode, argv=argv, exit_code=done.returncode, duration_s=duration, result=result, stderr=stderr)
    manifest_snapshot = None
    try:
        _db, manifest, _policy = load_sealed_workspace(root)
        manifest_snapshot = manifest.get("snapshot_id")
    except Exception:  # noqa: BLE001 - evidence view only
        pass
    run.evidence = load_run(
        root,
        task_id=result.get("task_id"),
        trace_ref=result.get("trace_ref"),
        evidence_ids=list(result.get("evidence_ids") or []),
        snapshot_id=manifest_snapshot,
    )
    if status == "completed":
        _decode(run, result)
    calls = ((result.get("execution") or {}) if isinstance(result.get("execution"), dict) else {}).get("model_calls")
    # Reliable only when the kernel finished normally; an error or budget stop may hide a call that was already sent.
    _settle(ledger, reservation, run, reliable=type(calls) is int and status in ("completed", "needs_verification"))
    return run


def _settle(ledger: AttemptLedger | None, reservation: Reservation | None, run: HybridRun, *, reliable: bool) -> None:
    """Close the reservation. Only a parsed kernel result with an integer call count may lower the reserved upper bound."""

    if ledger is None or reservation is None:
        return
    execution = (run.result or {}).get("execution") or {}
    ledger.settle(
        reservation,
        status=run.status,
        run_status=(run.result or {}).get("status"),
        tokens=execution.get("token_usage") if isinstance(execution, dict) else None,
        duration_s=run.duration_s,
        actual=run.model_calls if reliable else None,
        reliable=reliable,
    )


def _decode(run: HybridRun, payload: dict[str, Any]) -> None:
    for claim in payload.get("claims") or []:
        prefix, body = decode_claim(str(claim.get("text", "")))
        if body is None:
            continue
        if prefix == "Candidate proposal":
            run.proposals.append(
                Proposal(
                    proposal_id=str(body.get("proposal_id")),
                    kind=str(body.get("candidate_kind")),
                    subject=dict(body.get("subject") or {}),
                    definition=dict(body.get("definition") or {}),
                    assessed=str(body.get("assessed")),
                    approved=bool(body.get("approved")),
                    evidence_ids=list(claim.get("evidence_ids") or []),
                )
            )
        elif prefix == "Observed profile coverage":
            entry = dict(body)
            entry["evidence_ids"] = list(claim.get("evidence_ids") or [])
            run.profiles.append(entry)
