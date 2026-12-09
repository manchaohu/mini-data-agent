"""Professional Data Agent applications (MDA-02).

Four local applications share one workspace, one governed query path and one
report/evidence format:

* ``quality``: Data Quality Agent (operator-confirmed rules, Great Expectations
  plus governed DuckDB aggregates);
* ``diagnosis``: Data Diagnosis Agent (governed aggregates, SciPy and ruptures);
* ``sql_advisor``: SQL Advisor (SQLGlot analysis, governed comparison and plans);
* ``semantic_assistant``: Semantic Assistant (drafts, MetricFlow-style import,
  operator approval, Trusted BI).

Every data read goes through the unchanged gateway (SQL allowlist, read-only
worker, budgets, evidence). Third-party libraries only see already authorized,
bounded data held in memory. Nothing here approves a definition or widens a
permission.
"""

from __future__ import annotations

from mini_data_agent.app import AppError

STATUS_COMPLETED = "completed"
STATUS_NEEDS_VERIFICATION = "needs_verification"
STATUS_REJECTED = "rejected"
STATUS_RUN_ERROR = "run_error"
STATUS_BUDGET = "budget_exhausted"
STATUS_BLOCKED = "BLOCKED"
STATUS_REFUSED = "REFUSED"

EXIT_FINDINGS = 7  # opt-in (--fail-on-findings): the run completed and reported failed rules or anomalies

__all__ = [
    "AppError",
    "STATUS_BLOCKED",
    "STATUS_BUDGET",
    "STATUS_COMPLETED",
    "STATUS_NEEDS_VERIFICATION",
    "STATUS_REFUSED",
    "STATUS_REJECTED",
    "STATUS_RUN_ERROR",
    "EXIT_FINDINGS",
]
