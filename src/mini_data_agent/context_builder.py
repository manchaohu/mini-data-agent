"""Bounded context for one model call.

Mandatory instructions are the system text, skill summaries, loaded skill
bodies, tool schemas, limits, and the user goal. They are never dropped to
make room. Older observations may be omitted and are named by index. The
newest observation is required. Tool payloads stay in observation messages.
"""

from __future__ import annotations

from typing import Any

from mini_data_agent.actions import meta_tool_schemas, submit_action_schema
from mini_data_agent.model_protocol import (
    SYSTEM_INSTRUCTIONS,
    ModelRequest,
    request_context_bytes,
)
from mini_data_agent.tools import tool_schemas


class ContextOverflow(Exception):
    def __init__(self) -> None:
        super().__init__("context budget exceeded; request a narrower query")
        self.code = "context_limit"
        self.safe_message = "context budget exceeded; request a narrower query"


def all_tool_schemas(acceptance: dict[str, Any] | None = None) -> tuple[dict[str, Any], ...]:
    return tuple(tool_schemas(acceptance) + meta_tool_schemas(acceptance))


def schemas_for_dispatch(
    dispatch: str | None, acceptance: dict[str, Any] | None = None
) -> tuple[dict[str, Any], ...]:
    if dispatch == "submit_action":
        return (submit_action_schema(acceptance),)
    return all_tool_schemas(acceptance)


def build_request(
    *,
    goal: str,
    skill_summaries: tuple[dict[str, Any], ...],
    loaded_skills: tuple[dict[str, Any], ...],
    observations: tuple[dict[str, Any], ...],
    limits: dict[str, Any],
    max_bytes: int,
    acceptance: dict[str, Any] | None = None,
    schemas: tuple[dict[str, Any], ...] | None = None,
    transport: dict[str, Any] | None = None,
) -> ModelRequest:
    """Keep the newest observations that fit. The newest one is mandatory."""

    chosen_schemas = all_tool_schemas(acceptance) if schemas is None else schemas
    selected = [int(item["observation_index"]) for item in observations]
    while True:
        chosen = tuple(
            item for item in observations if int(item["observation_index"]) in selected
        )
        omitted = tuple(
            int(item["observation_index"])
            for item in observations
            if int(item["observation_index"]) not in selected
        )
        request = _request(
            goal=goal,
            skill_summaries=skill_summaries,
            loaded_skills=loaded_skills,
            observations=chosen,
            limits={**limits, "omitted_observation_indexes": list(omitted)},
            schemas=chosen_schemas,
            retained=tuple(selected),
            omitted=omitted,
            acceptance=acceptance or {},
        )
        if request_context_bytes(request, transport) <= max_bytes:
            return request
        if len(selected) <= 1:
            raise ContextOverflow()
        selected.pop(0)


def _request(
    *,
    goal: str,
    skill_summaries: tuple[dict[str, Any], ...],
    loaded_skills: tuple[dict[str, Any], ...],
    observations: tuple[dict[str, Any], ...],
    limits: dict[str, Any],
    schemas: tuple[dict[str, Any], ...],
    retained: tuple[int, ...],
    omitted: tuple[int, ...],
    acceptance: dict[str, Any],
) -> ModelRequest:
    public_skills = tuple(
        {
            "id": skill["id"],
            "version": skill["version"],
            "body": skill["body"],
        }
        for skill in loaded_skills
    )
    return ModelRequest(
        task_goal=goal,
        system_instructions=SYSTEM_INSTRUCTIONS,
        skill_summaries=skill_summaries,
        loaded_skills=public_skills,
        tool_schemas=schemas,
        observations=observations,
        limits=limits,
        retained_observation_indexes=retained,
        omitted_observation_indexes=omitted,
        acceptance=acceptance,
    )
