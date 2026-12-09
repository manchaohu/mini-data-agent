"""One bound view of a workspace for the applications (MDA-01 B/D).

``AppSession`` binds a workspace exactly as the MCP server does at startup
(``bind_startup``: permission gate, sealed snapshot, policy, optional semantic
config, budget ceilings) and then calls the same tool service in-process. The
six calls are the six MCP tools. Observations are never certified; a metric
value exists only when the verifier certified it. Nothing here builds SQL,
opens DuckDB or decides a permission.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from mini_data_agent.app import AppError, package_version
from mini_data_agent.app.deadline import DeadlineExpired
from mini_data_agent.app.evidence import RunEvidence, load_run
from mini_data_agent.app.workspace import SEMANTIC_FILENAME, WorkspaceSummary, check_workspace, summarize
from mini_data_agent.mcp_adapter.config import StartupError, bind_startup
from mini_data_agent.mcp_adapter.service import ArgumentError, ToolService

MODE_WORKFLOW = "workflow (deterministic, zero model calls)"


@dataclass
class Observation:
    tool: str
    arguments: dict[str, Any]
    status: str
    certified: bool
    result_class: str
    task_id: str | None
    result: dict[str, Any] | None
    derived: dict[str, Any] | None
    evidence_ids: list[str]
    limitations: list[str]
    claims: list[str]
    trace_ref: str | None
    config_hash: str | None
    snapshot_id: str
    mode: str = MODE_WORKFLOW
    evidence: RunEvidence | None = None

    @property
    def ok(self) -> bool:
        return self.status == "completed"

    @property
    def value(self) -> Any:
        """The certified metric value, else None. Never derived from observations."""

        if self.tool == "data_agent_compute_metric" and self.certified and self.result:
            return self.result.get("value")
        return None

    def as_dict(self) -> dict[str, Any]:
        return {
            "tool": self.tool,
            "arguments": self.arguments,
            "status": self.status,
            "certified": self.certified,
            "result_class": self.result_class,
            "mode": self.mode,
            "task_id": self.task_id,
            "value": self.value,
            "result": self.result,
            "derived": self.derived,
            "evidence_ids": self.evidence_ids,
            "evidence_verified": None if self.evidence is None else self.evidence.all_verified,
            "limitations": self.limitations,
            "claims": self.claims,
            "config_hash": self.config_hash,
            "snapshot_id": self.snapshot_id,
        }


class AppSession:
    def __init__(
        self,
        workspace: str | Path,
        *,
        semantic_config: str | None = None,
        budget: dict[str, int | float] | None = None,
    ) -> None:
        self.root = check_workspace(workspace, semantic_config=semantic_config)
        try:
            self.config = bind_startup(
                self.root,
                semantic_config=semantic_config,
                display_name="mda-app",
                budget_overrides=budget,
            )
        except StartupError as exc:
            raise AppError(exc.code, exc.safe_message) from exc
        self.semantic_config = semantic_config
        self._service = ToolService(self.config, package_version=package_version())
        self._deadline: Any = None

    @classmethod
    def open(cls, workspace: str | Path, *, semantic_config: str | None = "auto", budget: dict[str, int | float] | None = None) -> "AppSession":
        """Bind ``semantic.json`` when the workspace has one (``auto``)."""

        name: str | None = semantic_config
        if semantic_config == "auto":
            root = check_workspace(workspace)
            name = SEMANTIC_FILENAME if (root / SEMANTIC_FILENAME).is_file() else None
        return cls(workspace, semantic_config=name, budget=budget)

    # ------------------------------------------------------------ views

    def summary(self) -> WorkspaceSummary:
        return summarize(self.root)

    @property
    def snapshot_id(self) -> str:
        return self.config.snapshot_id

    # ------------------------------------------------------------ calls

    @contextmanager
    def deadline_scope(self, deadline: Any):
        """Inside the scope every call is refused after ``deadline`` and bounded by what is left of it (MDA-02-R05)."""

        previous = self._deadline
        self._deadline = deadline
        try:
            yield self
        finally:
            self._deadline = previous

    def _bounded_service(self) -> ToolService:
        deadline = self._deadline
        if deadline is None:
            return self._service
        remaining = deadline.remaining()
        if deadline.expired() or remaining <= 2.2:  # the kernel needs 2 s of transport and cleanup allowance per statement
            deadline.note("gateway_call")
            raise DeadlineExpired("gateway_call")
        budget = replace(self.config.budget, run_deadline_s=min(float(self.config.budget.run_deadline_s), remaining))
        return ToolService(replace(self.config, budget=budget), package_version=package_version())

    def call(self, tool: str, arguments: dict[str, Any] | None = None, *, with_evidence: bool = True) -> Observation:
        args = dict(arguments or {})
        service = self._bounded_service()
        try:
            envelope = service.call(tool, args)
        except ArgumentError as exc:
            raise AppError("invalid_argument", f"argument rejected: {exc.code}") from exc
        observation = Observation(
            tool=tool,
            arguments=args,
            status=str(envelope["status"]),
            certified=bool(envelope["certified"]),
            result_class=str(envelope["result_class"]),
            task_id=envelope.get("task_id"),
            result=envelope.get("result"),
            derived=envelope.get("derived"),
            evidence_ids=list(envelope.get("evidence_ids") or []),
            limitations=list(envelope.get("limitations") or []),
            claims=list(envelope.get("claims") or []),
            trace_ref=envelope.get("trace_ref"),
            config_hash=envelope.get("config_hash"),
            snapshot_id=str(envelope.get("snapshot_id") or self.snapshot_id),
        )
        if with_evidence and observation.evidence_ids:
            observation.evidence = load_run(
                self.root,
                task_id=observation.task_id,
                trace_ref=observation.trace_ref,
                evidence_ids=observation.evidence_ids,
                snapshot_id=self.snapshot_id,
            )
        return observation

    def list_assets(self) -> Observation:
        return self.call("data_agent_list_assets")

    def describe(self, asset_id: str) -> Observation:
        return self.call("data_agent_describe_asset", {"asset_id": asset_id})

    def profile(self, asset_id: str, columns: list[str]) -> Observation:
        return self.call("data_agent_profile_asset", {"asset_id": asset_id, "columns": columns})

    def relationship(self, left_asset: str, left_column: str, right_asset: str, right_column: str) -> Observation:
        return self.call(
            "data_agent_inspect_relationship",
            {
                "left_asset_id": left_asset,
                "left_column": left_column,
                "right_asset_id": right_asset,
                "right_column": right_column,
            },
        )

    def semantics(self, metric_id: str | None = None) -> Observation:
        return self.call("data_agent_get_semantics", {"metric_id": metric_id} if metric_id else {})

    def compute(self, metric_id: str, version: str) -> Observation:
        return self.call("data_agent_compute_metric", {"metric_id": metric_id, "version": version})
