"""Governed query path for the professional applications (MDA-02 A).

The applications need typed, bounded query results (rule counts, windowed aggregates,
result comparisons, plans). They get them the way the kernel does everything else: one
``run_bound`` task per batch, every statement one metered ``Gateway.dispatch`` that passes
``authorize_sql``, runs in the read-only worker under the row, byte, time and memory
ceilings, and leaves hash-checked evidence. This module adds no permission:

* it builds no SQL by itself and opens no database;
* it never raises a ceiling (``checked_budget`` rules apply) and never retries;
* one batch is at most ``max_tool_attempts`` statements (8); more statements run as
  more tasks, and the total is bounded by a per-run statement budget.

``plan_query`` is the only operation added to the kernel for this stage; it is fixed
(describe, explain, analyze), is refused unless this module sets the task kind to
``sql_advisor``, and receives only SQL that already passed the same gate.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field, replace
from typing import Any

from mini_data_agent.app import AppError
from mini_data_agent.app.session import AppSession
from mini_data_agent.mcp_adapter.config import current_pin_problem
from mini_data_agent.orchestrator import RunState, StepStop, dispatch_tool, record_step, run_bound
from mini_data_agent.app.deadline import Deadline
from mini_data_agent.pro import (
    STATUS_BUDGET,
    STATUS_COMPLETED,
    STATUS_REJECTED,
    STATUS_RUN_ERROR,
)

KIND_ANALYSIS = "app_analysis"
KIND_ADVISOR = "sql_advisor"
DEFAULT_STATEMENT_BUDGET = 120
# The kernel refuses a statement unless the remaining time covers the query transport and cleanup allowance (2 s);
# a batch started with less than this left could not run any statement.
MIN_BATCH_SECONDS = 2.2
# A statement that times out or exceeds the byte ceiling does not poison the next statement.
_STATEMENT_LEVEL_ERRORS = frozenset({"query_timeout", "output_limit", "connector_exception", "malformed_result"})


@dataclass(frozen=True)
class Statement:
    """One governed statement. ``tool`` is ``execute_query`` or ``plan_query``."""

    sql: str
    tool: str = "execute_query"
    mode: str | None = None  # plan_query only: describe | explain | analyze
    label: str = ""


@dataclass
class Outcome:
    statement: Statement
    status: str  # ok | rejected | needs_verification | run_error | budget_exhausted | not_run
    code: str | None = None
    evidence_id: str | None = None
    task_id: str | None = None
    columns: list[str] = field(default_factory=list)
    rows: list[list[Any]] = field(default_factory=list)
    truncated: bool = False
    payload: dict[str, Any] | None = None

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    @property
    def complete(self) -> bool:
        """The whole result is present: executed and not shortened by a ceiling."""

        return self.status == "ok" and not self.truncated

    def records(self) -> list[dict[str, Any]]:
        return [dict(zip(self.columns, row)) for row in self.rows]

    def as_ref(self) -> dict[str, Any]:
        return {
            "label": self.statement.label,
            "tool": self.statement.tool,
            "mode": self.statement.mode,
            "status": self.status,
            "code": self.code,
            "evidence_id": self.evidence_id,
            "task_id": self.task_id,
            "truncated": self.truncated,
        }


@dataclass
class BatchSummary:
    task_id: str
    status: str
    trace_ref: str | None
    evidence_ids: list[str]
    limitations: list[str]


class GovernedQuery:
    """Runs statements for one bound ``AppSession`` and keeps the audit trail of the run."""

    def __init__(self, session: AppSession, *, statement_budget: int = DEFAULT_STATEMENT_BUDGET, kind: str = KIND_ANALYSIS, deadline: Deadline | None = None) -> None:
        self.session = session
        # One absolute clock for the whole operation. Pass the operation's deadline to share it; a new
        # GovernedQuery created without one starts its own only for a stand-alone use.
        self.deadline = deadline or Deadline.for_session(session)
        self.statement_budget = statement_budget
        self.kind = kind
        self.used = 0
        self.tasks: list[BatchSummary] = []
        self.outcomes: list[Outcome] = []
        self.started = time.monotonic()

    # ------------------------------------------------------------ public

    @property
    def remaining(self) -> int:
        return max(0, self.statement_budget - self.used)

    def run_one(self, statement: Statement) -> Outcome:
        return self.run([statement])[0]

    def run(self, statements: list[Statement]) -> list[Outcome]:
        """Outcomes in the order of ``statements``. Statements beyond the budget are not run."""

        results: list[Outcome] = []
        pending = list(statements)
        step = max(1, self.session.config.budget.max_tool_attempts)
        while pending:
            batch, pending = pending[:step], pending[step:]
            if self.deadline.expired() or self.deadline.remaining() <= MIN_BATCH_SECONDS:
                self.deadline.note("governed_batch")
                results.extend(Outcome(item, "budget_exhausted", "deadline") for item in batch)
                continue
            allowed = min(len(batch), self.remaining)
            run_part, skipped = batch[:allowed], batch[allowed:]
            if run_part:
                results.extend(self._run_batch(run_part))
            for item in skipped:
                results.append(Outcome(item, "budget_exhausted", "statement_budget"))
        self.outcomes.extend(results)
        return results

    def evidence_ids(self) -> list[str]:
        seen: list[str] = []
        for item in self.outcomes:
            if item.evidence_id and item.evidence_id not in seen:
                seen.append(item.evidence_id)
        return seen

    def task_ids(self) -> list[str]:
        return [batch.task_id for batch in self.tasks]

    def ledger(self) -> dict[str, Any]:
        counts: dict[str, int] = {}
        for item in self.outcomes:
            counts[item.status] = counts.get(item.status, 0) + 1
        return {
            "statements_run": self.used,
            "statement_budget": self.statement_budget,
            "outcomes": counts,
            "tasks": len(self.tasks),
            "elapsed_s": round(time.monotonic() - self.started, 3),
            "deadline": self.deadline.as_dict(),
            "max_rows_per_statement": self.session.config.budget.max_rows,
            "max_output_bytes_per_statement": self.session.config.budget.max_output_bytes,
        }

    # ------------------------------------------------------------ internals

    def _run_batch(self, statements: list[Statement]) -> list[Outcome]:
        config = self.session.config
        problem = current_pin_problem(config)
        if problem is not None:
            raise AppError("binding_changed", f"workspace binding changed: {problem}")
        outcomes: list[Outcome | None] = [None] * len(statements)
        task_id = f"app-{uuid.uuid4().hex[:16]}"
        acceptance = {"kind": self.kind, "app": "mda-02"}

        def plan(state: RunState, _root: Any) -> tuple[str, list[Any], list[str], str | None]:
            limitations: list[str] = ["app_query: operator-run governed statements; not a certified business result"]
            terminal = STATUS_COMPLETED
            for index, statement in enumerate(statements):
                arguments: dict[str, Any] = {"sql": statement.sql}
                if statement.tool == "plan_query":
                    arguments["mode"] = statement.mode
                try:
                    evidence_id, payload = dispatch_tool(state, f"Q{index + 1}.{statement.tool}", statement.tool, arguments)
                except StepStop as stop:
                    code = stop.limitations[0] if stop.limitations else stop.terminal
                    status = stop.terminal if stop.terminal in ("rejected", "run_error", "budget_exhausted") else "needs_verification"
                    short = "deadline" if "deadline" in code else _short_code(code)
                    if short == "deadline":
                        self.deadline.note("governed_statement")
                    outcomes[index] = Outcome(statement, status, short)
                    if status == "budget_exhausted" or (status == "run_error" and short not in _STATEMENT_LEVEL_ERRORS):
                        terminal = status
                        limitations.append(code)
                        break
                    continue
                truncated = bool(payload.get("truncated")) or evidence_id in state.truncated_ids
                outcomes[index] = Outcome(
                    statement,
                    "ok",
                    None,
                    evidence_id=evidence_id,
                    columns=list(payload.get("columns") or []) if statement.tool == "execute_query" else [],
                    rows=list(payload.get("rows") or []) if statement.tool == "execute_query" else [],
                    truncated=truncated,
                    payload=payload,
                )
            record_step(state, "A.assemble", "assemble", terminal)
            return terminal, [], limitations, None

        # The task gets only what is left of the operation deadline, never a fresh one.
        budget = replace(config.budget, run_deadline_s=min(float(config.budget.run_deadline_s), max(0.001, self.deadline.remaining())))
        result = run_bound(
            config.workspace,
            goal=f"MDA-02 application query batch ({self.kind}).",
            acceptance=acceptance,
            execution_mode="workflow",
            run_mode="none",
            task_id=task_id,
            budget=budget,
            clock=None,
            connector=None,
            operator_fault=None,
            model_version=None,
            plan=plan,
        )
        self.used += len(statements)
        self.tasks.append(
            BatchSummary(task_id, result.status, result.trace_ref, list(result.evidence_ids), [str(item) for item in result.limitations])
        )
        final: list[Outcome] = []
        for index, statement in enumerate(statements):
            item = outcomes[index]
            if item is None:
                status = STATUS_BUDGET if result.status == STATUS_BUDGET else STATUS_RUN_ERROR
                item = Outcome(statement, status, "not_run")
            item.task_id = task_id
            if result.status != STATUS_COMPLETED and item.status == "ok":
                # The task did not publish (snapshot or audit failure): nothing from it is evidence.
                item = Outcome(statement, STATUS_RUN_ERROR, "task_not_published", task_id=task_id)
            final.append(item)
        return final


def _short_code(text: str) -> str:
    """Stable code from a kernel limitation line such as ``policy_denied: relation_not_allowed``."""

    if ":" in text:
        return text.split(":", 1)[1].strip().split()[0][:60] or text[:60]
    return text[:60]


def rejected_status(outcome: Outcome) -> bool:
    return outcome.status == STATUS_REJECTED
