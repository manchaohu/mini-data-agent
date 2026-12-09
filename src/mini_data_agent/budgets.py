"""Trusted ceilings for one P2 agent run.

Operators may lower a ceiling. They cannot raise it. The model never sets
these values. Token figures are accounting for reported usage only; this
module does not claim a provider invoice cap.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

HARD_MAX_ROUNDS = 12
HARD_MAX_ACTIONS = 12
HARD_MAX_TOOL_ATTEMPTS = 8
HARD_QUERY_TIMEOUT_MS = 5_000
HARD_RUN_DEADLINE_S = 90.0
HARD_MODEL_DEADLINE_S = 20.0
HARD_MODEL_RESPONSE_BYTES = 64 * 1024
HARD_OUTPUT_TOKENS = 1024
HARD_OBSERVATION_BYTES = 16 * 1024
HARD_CONTEXT_BYTES = 64 * 1024
HARD_REPORTED_TOKENS = 20_000
HARD_MAX_ROWS = 1_000
HARD_MAX_OUTPUT_BYTES = 16 * 1024
NO_PROGRESS_LIMIT = 3
# Must match SubprocessConnector.parent_grace_s. The parent waits this long
# after query_timeout_ms before it kills the query process group.
QUERY_TRANSPORT_GRACE_S = 1.5
# Extra allowance for process-group cleanup after that kill. A new SQL call
# is refused unless the remaining run time covers the query timeout plus both.
QUERY_CLEANUP_GRACE_S = 0.5

GROUNDED_ACCEPTANCE = {
    "kind": "grounded_observation",
    "require_grounded_claim": True,
}


class BudgetConfigError(Exception):
    def __init__(self, safe_message: str) -> None:
        super().__init__(safe_message)
        self.code = "invalid_budget"
        self.safe_message = safe_message


@dataclass(frozen=True)
class AgentBudget:
    max_rounds: int = HARD_MAX_ROUNDS
    max_actions: int = HARD_MAX_ACTIONS
    max_tool_attempts: int = HARD_MAX_TOOL_ATTEMPTS
    query_timeout_ms: int = HARD_QUERY_TIMEOUT_MS
    run_deadline_s: float = HARD_RUN_DEADLINE_S
    model_deadline_s: float = HARD_MODEL_DEADLINE_S
    max_model_response_bytes: int = HARD_MODEL_RESPONSE_BYTES
    max_output_tokens: int = HARD_OUTPUT_TOKENS
    max_observation_bytes: int = HARD_OBSERVATION_BYTES
    max_context_bytes: int = HARD_CONTEXT_BYTES
    max_reported_tokens: int = HARD_REPORTED_TOKENS
    max_rows: int = 100
    max_output_bytes: int = HARD_MAX_OUTPUT_BYTES


def _int_ceiling(name: str, value: int, hard: int) -> None:
    if type(value) is not int or isinstance(value, bool) or value < 1 or value > hard:
        raise BudgetConfigError(f"{name} must be an integer from 1 to {hard}")


def _float_ceiling(name: str, value: float, hard: float) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise BudgetConfigError(f"{name} must be a finite number from above 0 to {hard}")
    if value <= 0 or value > hard:
        raise BudgetConfigError(f"{name} must be a finite number from above 0 to {hard}")


def checked_budget(**overrides: int | float) -> AgentBudget:
    budget = AgentBudget(**overrides)
    _int_ceiling("max_rounds", budget.max_rounds, HARD_MAX_ROUNDS)
    _int_ceiling("max_actions", budget.max_actions, HARD_MAX_ACTIONS)
    _int_ceiling("max_tool_attempts", budget.max_tool_attempts, HARD_MAX_TOOL_ATTEMPTS)
    _int_ceiling("query_timeout_ms", budget.query_timeout_ms, HARD_QUERY_TIMEOUT_MS)
    _float_ceiling("run_deadline_s", budget.run_deadline_s, HARD_RUN_DEADLINE_S)
    _float_ceiling("model_deadline_s", budget.model_deadline_s, HARD_MODEL_DEADLINE_S)
    _int_ceiling("max_model_response_bytes", budget.max_model_response_bytes, HARD_MODEL_RESPONSE_BYTES)
    _int_ceiling("max_output_tokens", budget.max_output_tokens, HARD_OUTPUT_TOKENS)
    _int_ceiling("max_observation_bytes", budget.max_observation_bytes, HARD_OBSERVATION_BYTES)
    _int_ceiling("max_context_bytes", budget.max_context_bytes, HARD_CONTEXT_BYTES)
    _int_ceiling("max_reported_tokens", budget.max_reported_tokens, HARD_REPORTED_TOKENS)
    _int_ceiling("max_rows", budget.max_rows, HARD_MAX_ROWS)
    _int_ceiling("max_output_bytes", budget.max_output_bytes, HARD_MAX_OUTPUT_BYTES)
    return budget
