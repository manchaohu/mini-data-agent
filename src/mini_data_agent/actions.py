"""Strict action schema for one model turn.

The model may propose one action. It cannot set task status, permissions,
budget, snapshot identity, model identity, or run mode. Unknown fields are
rejected. Tool arguments are re-validated by the gateway before execution.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from mini_data_agent.contracts import CanonicalError, parse_json_strict
from mini_data_agent.tools import DATA_TOOL_NAMES, P3_TOOL_NAMES

_MAX_CLAIMS = 32
_MAX_LIMITATIONS = 8
_MAX_MISSING = 8
_MAX_INDEX = 10_000
_MAX_PATH = 200
_MAX_NOTE = 300
_MAX_VALUE_TEXT = 500
_MAX_LIMITATION = 400
CLAIM_KINDS = ("cell_value", "registry_field", "profile_field")
_EVIDENCE_ID = re.compile(r"^ev-[A-Za-z0-9_-]{8,64}$")
_SKILL_ID = re.compile(r"^[a-z0-9_-]{1,64}$")
_PATH = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.(?:[A-Za-z_][A-Za-z0-9_]*|[0-9]+))*$")

CALL_TOOL_FIELDS = frozenset({"action", "name", "arguments"})
LOAD_SKILL_FIELDS = frozenset({"action", "skill_id"})
FINISH_FIELDS = frozenset(
    {
        "action",
        "claims",
        "limitations",
        "catalog_evidence_ids",
        "profile_evidence_ids",
        "proposals",
        "metric_evidence_id",
    }
)
CLARIFY_FIELDS = frozenset({"action", "question", "missing"})
ABSTAIN_FIELDS = frozenset({"action", "reason"})
CELL_FIELDS = frozenset({"kind", "evidence_id", "row_index", "column_index", "value", "note"})
FIELD_CLAIM_FIELDS = frozenset({"kind", "evidence_id", "path", "value", "note"})


FIELD_ERROR_CODES = frozenset(
    {
        "missing_required_field",
        "wrong_type",
        "incompatible_selector",
        "unknown_claim_field",
        "invalid_evidence_id",
        "schema_error",
    }
)
_LOCATION = re.compile(
    r"^(claims(\[(?:[0-9]|[12][0-9]|3[0-2])\])?(\.(kind|evidence_id|value|row_index|column_index|path|note))?|limitations|action|catalog_evidence_ids|profile_evidence_ids|metric_evidence_id|proposals(\[(?:[0-7])\])?)$"
)


class ActionError(Exception):
    def __init__(
        self,
        safe_message: str = "malformed_action",
        code: str | None = None,
        location: str | None = None,
    ) -> None:
        super().__init__(safe_message)
        self.code = code or safe_message
        self.safe_message = safe_message
        self.location = location if isinstance(location, str) and _LOCATION.fullmatch(location) else None


def sanitize_field_error(value: Any) -> dict[str, str] | None:
    """Keep an allowlisted code and location. Drop every other key and value."""

    if not isinstance(value, dict):
        return None
    code = value.get("code")
    if code not in FIELD_ERROR_CODES:
        return None
    detail = {"code": code}
    location = value.get("location")
    if isinstance(location, str) and _LOCATION.fullmatch(location):
        detail["location"] = location
    return detail


def field_error(exc: ActionError) -> dict[str, str] | None:
    """Allowlisted code and location. Never includes a provider value or unknown key."""

    return sanitize_field_error({"code": exc.code, "location": exc.location})


def _fail(code: str, location: str | None = None) -> None:
    raise ActionError(code, code=code, location=location)


@dataclass(frozen=True)
class ClaimSpec:
    kind: str
    evidence_id: str
    value: Any
    row_index: int | None = None
    column_index: int | None = None
    path: str | None = None
    note: str | None = None


@dataclass(frozen=True)
class CallTool:
    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class LoadSkill:
    skill_id: str


@dataclass(frozen=True)
class Finish:
    claims: tuple[ClaimSpec, ...]
    limitations: tuple[str, ...]
    catalog_evidence_ids: tuple[str, ...] = ()
    profile_evidence_ids: tuple[str, ...] = ()
    proposals: tuple[dict[str, Any], ...] = ()
    metric_evidence_id: str | None = None


@dataclass(frozen=True)
class Clarify:
    question: str
    missing: tuple[str, ...]


@dataclass(frozen=True)
class Abstain:
    reason: str


Action = CallTool | LoadSkill | Finish | Clarify | Abstain


def _claim_item_schema() -> dict[str, Any]:
    # Flat claim object. Kind-dependent selectors are enforced by the parser
    # because a single JSON Schema oneOf is not assumed for every provider.
    # cell_value requires row_index and column_index. registry_field and
    # profile_field require path. value is required and may be JSON null.
    # Omitting value is not the same as null. note is optional and is not a fact.
    return {
        "type": "object",
        "additionalProperties": False,
        "description": (
            "Conditional fields by kind, in addition to the required keys. "
            "cell_value requires row_index and column_index and must not include path. "
            "registry_field and profile_field require path and must not include row_index or column_index. "
            "cell_value example: "
            '{"kind":"cell_value","evidence_id":"ev-example0001","row_index":0,"column_index":0,"value":null}. '
            "registry_field example: "
            '{"kind":"registry_field","evidence_id":"ev-example0001","path":"assets.0.name","value":"example"}. '
            "profile_field example: "
            '{"kind":"profile_field","evidence_id":"ev-example0001","path":"columns.0.distinct_count","value":"example"}.'
        ),
        "properties": {
            "kind": {"type": "string", "enum": list(CLAIM_KINDS)},
            "evidence_id": {"type": "string", "pattern": _EVIDENCE_ID.pattern},
            "value": {
                "description": (
                    "Required scalar or JSON null: string, number, boolean, or null. "
                    f"A string is at most {_MAX_VALUE_TEXT} characters. "
                    "A missing key is rejected and is not the same as null."
                )
            },
            "row_index": {"type": "integer", "minimum": 0, "maximum": _MAX_INDEX},
            "column_index": {"type": "integer", "minimum": 0, "maximum": _MAX_INDEX},
            "path": {"type": "string", "maxLength": _MAX_PATH, "pattern": _PATH.pattern},
            "note": {"type": "string", "maxLength": _MAX_NOTE},
        },
        "required": ["kind", "evidence_id", "value"],
    }


def meta_tool_schemas(acceptance: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    claim_item = _claim_item_schema()
    finish = {
        "name": "finish",
        "description": (
            "Submit structured claims. Each claim requires kind, evidence_id, and value. "
            "value may be JSON null; omitting value is invalid. "
            "cell_value also requires row_index and column_index. "
            "registry_field and profile_field also require path. "
            "note is optional and is not a fact. Unknown keys are rejected. "
            "For discovery, claims may be an empty array and catalog_evidence_ids "
            "names the untruncated list and describe evidence ids that cover every listed asset."
        ),
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "claims": {
                    "type": "array",
                    "maxItems": _MAX_CLAIMS,
                    "items": claim_item,
                },
                "limitations": {
                    "type": "array",
                    "maxItems": _MAX_LIMITATIONS,
                    "items": {"type": "string", "maxLength": _MAX_LIMITATION},
                },
                "catalog_evidence_ids": {
                    "type": "array",
                    "maxItems": _MAX_CLAIMS,
                    "items": {"type": "string", "pattern": _EVIDENCE_ID.pattern},
                },
            },
            "required": ["claims"],
        },
    }
    _extend_finish_schema(finish, acceptance or {})
    return [
        {
            "name": "load_skill",
            "description": "Read one bundled skill body by id. A skill grants no permission.",
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {"skill_id": {"type": "string"}},
                "required": ["skill_id"],
            },
        },
        finish,
        {
            "name": "clarify",
            "description": "Stop and ask for a missing definition. Do not guess a metric.",
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "question": {"type": "string"},
                    "missing": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["question", "missing"],
            },
        },
        {
            "name": "abstain",
            "description": "Stop without a factual claim when the request cannot be grounded.",
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {"reason": {"type": "string"}},
                "required": ["reason"],
            },
        },
    ]


def _proposal_item_schema() -> dict[str, Any]:
    """Flat proposal object. Kind-dependent fields are enforced by the parser.

    A provider schema does not use oneOf. The description states which fields
    each candidate_kind requires, with placeholder examples only.
    """

    return {
        "type": "object",
        "additionalProperties": False,
        "description": (
            "Required keys are proposal_id, candidate_kind, subject, definition, evidence_refs, and limitations. "
            "candidate_kind key requires subject.asset_id and definition.column, uniqueness, nulls. "
            "candidate_kind grain requires subject.asset_id and definition.certainty unverified plus hypothesis. "
            "candidate_kind relationship requires subject left_asset_id, left_column, right_asset_id, right_column "
            "and definition.cardinality, orphans. "
            "status is not a field and cannot be confirmed. "
            "key example: "
            '{"proposal_id":"prop-example0001","candidate_kind":"key","subject":{"asset_id":"example.asset"},'
            '"definition":{"column":"example","uniqueness":"unknown","nulls":"unknown"},'
            '"evidence_refs":["ev-example0001"],"limitations":["not a confirmed key"]}. '
            "grain example: "
            '{"proposal_id":"prop-example0002","candidate_kind":"grain","subject":{"asset_id":"example.asset"},'
            '"definition":{"certainty":"unverified","hypothesis":"one observed row is one record"},'
            '"evidence_refs":["ev-example0001"],"limitations":["hypothesis is unverified"]}. '
            "relationship example: "
            '{"proposal_id":"prop-example0003","candidate_kind":"relationship",'
            '"subject":{"left_asset_id":"example.left","left_column":"example","right_asset_id":"example.right","right_column":"example"},'
            '"definition":{"cardinality":"unknown","orphans":"unknown"},'
            '"evidence_refs":["ev-example0001"],"limitations":["not a confirmed relationship"]}.'
        ),
        "properties": {
            "proposal_id": {"type": "string", "pattern": _PROPOSAL_ID.pattern},
            "candidate_kind": {"type": "string", "enum": ["key", "grain", "relationship"]},
            "subject": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "asset_id": {"type": "string"},
                    "left_asset_id": {"type": "string"},
                    "left_column": {"type": "string"},
                    "right_asset_id": {"type": "string"},
                    "right_column": {"type": "string"},
                },
            },
            "definition": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "column": {"type": "string"},
                    "uniqueness": {"type": "string", "enum": ["unique", "nonunique", "unknown"]},
                    "nulls": {"type": "string", "enum": ["none", "present", "unknown"]},
                    "certainty": {"type": "string", "enum": ["unverified"]},
                    "hypothesis": {"type": "string", "maxLength": 200},
                    "cardinality": {
                        "type": "string",
                        "enum": ["one_to_one", "one_to_many", "many_to_one", "many_to_many", "unknown"],
                    },
                    "orphans": {"type": "string", "enum": ["none", "present", "unknown"]},
                },
            },
            "evidence_refs": {
                "type": "array",
                "minItems": 1,
                "maxItems": 8,
                "items": {"type": "string", "pattern": _EVIDENCE_ID.pattern},
            },
            "limitations": {
                "type": "array",
                "minItems": 1,
                "maxItems": 4,
                "items": {"type": "string", "maxLength": 200},
            },
        },
        "required": [
            "proposal_id",
            "candidate_kind",
            "subject",
            "definition",
            "evidence_refs",
            "limitations",
        ],
    }


def _argument_properties(names: list[str]) -> dict[str, Any]:
    allowed = set(names)
    properties: dict[str, Any] = {}
    if allowed & {"describe_asset", "profile_asset"}:
        properties["asset_id"] = {"type": "string"}
    if "profile_asset" in allowed:
        properties["columns"] = {"type": "array", "items": {"type": "string"}}
    if "execute_query" in allowed:
        properties["sql"] = {"type": "string"}
    if "inspect_relationship" in allowed:
        properties["left_asset_id"] = {"type": "string"}
        properties["left_column"] = {"type": "string"}
        properties["right_asset_id"] = {"type": "string"}
        properties["right_column"] = {"type": "string"}
    if allowed & {"get_semantics", "compute_metric"}:
        properties["metric_id"] = {"type": "string"}
    if "compute_metric" in allowed:
        properties["version"] = {"type": "string"}
    return properties


def _extend_finish_schema(finish: dict[str, Any], acceptance: dict[str, Any]) -> None:
    kind = acceptance.get("kind")
    properties = finish["parameters"]["properties"]
    if kind == "profile" and acceptance.get("delivery") == "compact":
        properties["profile_evidence_ids"] = {
            "type": "array",
            "maxItems": _MAX_CLAIMS,
            "items": {"type": "string", "pattern": _EVIDENCE_ID.pattern},
        }
        if "description" in finish:
            finish["description"] += (
                " Compact profile finish uses an empty claims array, catalog_evidence_ids, and profile_evidence_ids."
            )
    if kind == "candidate":
        properties["proposals"] = {
            "type": "array",
            "maxItems": 8,
            "items": _proposal_item_schema(),
        }
        if "description" in finish:
            finish["description"] += (
                " Candidate finish uses an empty claims array plus proposals. "
                "Each proposal needs proposal_id, candidate_kind, subject, definition, evidence_refs, and limitations."
            )
    if kind == "metric":
        properties["metric_evidence_id"] = {"type": "string", "pattern": _EVIDENCE_ID.pattern}
        if "description" in finish:
            finish["description"] += (
                " Metric finish uses an empty claims array plus metric_evidence_id. Do not send SQL or a value."
            )


def submit_action_schema(acceptance: dict[str, Any] | None = None) -> dict[str, Any]:
    """One named function. The action field selects the operation.

    DeepSeek documents that parallel_tool_calls is ignored, so this envelope
    is forced with a named tool_choice instead. The claim object is the same
    schema as the finish tool. The parser still rejects unknown keys.
    """

    published = acceptance or {}
    names = ["list_assets", "describe_asset", "profile_asset", "execute_query"]
    kind = published.get("kind")
    if kind in {"candidate", "metric"}:
        names.extend(["inspect_relationship", "get_semantics"])
    if kind == "metric":
        names.append("compute_metric")
    schema = {
        "name": "submit_action",
        "description": (
            "Submit exactly one action. action is call_tool, load_skill, finish, clarify, or abstain. "
            "call_tool also needs name and arguments. load_skill needs skill_id. "
            "finish needs claims, or an empty claims array plus catalog_evidence_ids for discovery. "
            "clarify needs question and missing. abstain needs reason."
        ),
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["call_tool", "load_skill", "finish", "clarify", "abstain"],
                },
                "name": {
                    "type": "string",
                    "enum": names,
                },
                "arguments": {"type": "object"},
                "skill_id": {"type": "string"},
                "claims": {
                    "type": "array",
                    "maxItems": _MAX_CLAIMS,
                    "items": _claim_item_schema(),
                },
                "limitations": {
                    "type": "array",
                    "maxItems": _MAX_LIMITATIONS,
                    "items": {"type": "string", "maxLength": _MAX_LIMITATION},
                },
                "catalog_evidence_ids": {
                    "type": "array",
                    "maxItems": _MAX_CLAIMS,
                    "items": {"type": "string", "pattern": _EVIDENCE_ID.pattern},
                },
                "question": {"type": "string"},
                "missing": {
                    "type": "array",
                    "maxItems": _MAX_MISSING,
                    "items": {"type": "string"},
                },
                "reason": {"type": "string"},
            },
            "required": ["action"],
        },
    }
    _extend_finish_schema({"parameters": schema["parameters"]}, published)
    if kind in {"candidate", "metric"} or (
        kind == "profile" and published.get("delivery") == "compact"
    ):
        schema["parameters"]["properties"]["arguments"] = {
            "type": "object",
            "additionalProperties": False,
            "description": (
                "list_assets uses an empty object. describe_asset requires asset_id. "
                "profile_asset requires asset_id and columns. execute_query requires sql. "
                "inspect_relationship requires left_asset_id, left_column, right_asset_id, and right_column. "
                "get_semantics may include metric_id. compute_metric requires metric_id and version. "
                "Send only the keys for name."
            ),
            "properties": _argument_properties(names),
        }
        if kind == "candidate":
            schema["description"] += (
                " Candidate finish uses an empty claims array plus proposals."
            )
        elif kind == "metric":
            schema["description"] += (
                " Metric finish uses an empty claims array plus metric_evidence_id."
            )
        elif kind == "profile":
            schema["description"] += (
                " Compact profile finish uses catalog_evidence_ids and profile_evidence_ids."
            )
    return schema


def parse_action(payload: Any) -> Action:
    if not isinstance(payload, dict):
        raise ActionError()
    kind = payload.get("action")
    if kind == "call_tool":
        return _call_tool(payload)
    if kind == "load_skill":
        return _load_skill(payload)
    if kind == "finish":
        return _finish(payload)
    if kind == "clarify":
        return _clarify(payload)
    if kind == "abstain":
        return _abstain(payload)
    raise ActionError()


def parse_provider_content(content: str) -> dict[str, Any]:
    try:
        payload = parse_json_strict(content)
    except CanonicalError as exc:
        raise ActionError() from exc
    if not isinstance(payload, dict):
        raise ActionError()
    parse_action(payload)
    return payload


def action_name(action: Action) -> str:
    if isinstance(action, CallTool):
        return "call_tool"
    if isinstance(action, LoadSkill):
        return "load_skill"
    if isinstance(action, Finish):
        return "finish"
    if isinstance(action, Clarify):
        return "clarify"
    return "abstain"


def _reject_unknown(payload: dict[str, Any], allowed: frozenset[str], location: str) -> None:
    if set(payload) - allowed:
        _fail("unknown_claim_field" if location.startswith("claims") else "schema_error", location)


def _call_tool(payload: dict[str, Any]) -> CallTool:
    _reject_unknown(payload, CALL_TOOL_FIELDS, "action")
    name = payload.get("name")
    arguments = payload.get("arguments")
    if name not in (*DATA_TOOL_NAMES, *P3_TOOL_NAMES) or not isinstance(arguments, dict):
        _fail("schema_error", "action")
    return CallTool(name, arguments)


def _load_skill(payload: dict[str, Any]) -> LoadSkill:
    _reject_unknown(payload, LOAD_SKILL_FIELDS, "action")
    if "skill_id" not in payload:
        _fail("missing_required_field", "action")
    skill_id = payload.get("skill_id")
    if not isinstance(skill_id, str) or not _SKILL_ID.fullmatch(skill_id):
        _fail("schema_error", "action")
    return LoadSkill(skill_id)


def _finish(payload: dict[str, Any]) -> Finish:
    _reject_unknown(payload, FINISH_FIELDS, "action")
    catalog_ids = _catalog_ids(payload)
    if "claims" not in payload and not catalog_ids:
        _fail("missing_required_field", "claims")
    raw_claims = payload.get("claims", [])
    if not isinstance(raw_claims, list):
        _fail("wrong_type", "claims")
    if len(raw_claims) > _MAX_CLAIMS:
        _fail("schema_error", "claims")
    if "limitations" in payload:
        raw_limits = payload.get("limitations")
    else:
        raw_limits = []
    if not isinstance(raw_limits, list):
        _fail("wrong_type", "limitations")
    if len(raw_limits) > _MAX_LIMITATIONS:
        _fail("schema_error", "limitations")
    limitations = tuple(_short_text(item, _MAX_LIMITATION, "limitations") for item in raw_limits)
    return Finish(
        tuple(_claim(item, index) for index, item in enumerate(raw_claims)),
        limitations,
        catalog_ids,
        _evidence_id_list(payload, "profile_evidence_ids"),
        _proposals(payload),
        _metric_evidence_id(payload),
    )


def _catalog_ids(payload: dict[str, Any]) -> tuple[str, ...]:
    if "catalog_evidence_ids" not in payload:
        return ()
    raw = payload.get("catalog_evidence_ids")
    if not isinstance(raw, list) or not raw or len(raw) > _MAX_CLAIMS:
        _fail("schema_error", "catalog_evidence_ids")
    found: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str) or not _EVIDENCE_ID.fullmatch(item):
            _fail("invalid_evidence_id", "catalog_evidence_ids")
        if item in seen:
            _fail("schema_error", "catalog_evidence_ids")
        seen.add(item)
        found.append(item)
    return tuple(found)


def _evidence_id_list(payload: dict[str, Any], key: str) -> tuple[str, ...]:
    if key not in payload:
        return ()
    raw = payload.get(key)
    if not isinstance(raw, list) or not raw or len(raw) > _MAX_CLAIMS:
        _fail("schema_error", key)
    found: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str) or not _EVIDENCE_ID.fullmatch(item):
            _fail("invalid_evidence_id", key)
        if item in seen:
            _fail("schema_error", key)
        seen.add(item)
        found.append(item)
    return tuple(found)


def _metric_evidence_id(payload: dict[str, Any]) -> str | None:
    if "metric_evidence_id" not in payload:
        return None
    value = payload.get("metric_evidence_id")
    if not isinstance(value, str) or not _EVIDENCE_ID.fullmatch(value):
        _fail("invalid_evidence_id", "metric_evidence_id")
    return value


def _proposals(payload: dict[str, Any]) -> tuple[dict[str, Any], ...]:
    if "proposals" not in payload:
        return ()
    raw = payload.get("proposals")
    if not isinstance(raw, list) or not raw or len(raw) > 8:
        _fail("schema_error", "proposals")
    return tuple(_proposal(item, index) for index, item in enumerate(raw))


_PROPOSAL_FIELDS = frozenset(
    {"proposal_id", "candidate_kind", "subject", "definition", "evidence_refs", "limitations"}
)
_PROPOSAL_ID = re.compile(r"^prop-[A-Za-z0-9_.:-]{1,64}$")
_KEY_FIELDS = frozenset({"column", "uniqueness", "nulls"})
_GRAIN_FIELDS = frozenset({"certainty", "hypothesis"})
_HYPOTHESIS = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.,:/+-]{0,199}$")
GRAIN_HYPOTHESIS_PATTERN = _HYPOTHESIS.pattern
GRAIN_HYPOTHESIS_MAX_LENGTH = 200
_RELATION_FIELDS = frozenset({"cardinality", "orphans"})
_RELATION_SUBJECT = frozenset({"left_asset_id", "left_column", "right_asset_id", "right_column"})


def grain_hypothesis_valid(value: Any) -> bool:
    """The one canonical acceptance rule for grain hypothesis text.

    Used by the canonical action parser and by the hybrid M2 reply check, so a
    hypothesis the reply check accepts can never fail later at final parsing.
    """

    return (
        isinstance(value, str)
        and _HYPOTHESIS.fullmatch(value) is not None
        and "select " not in value.lower()
        and ";" not in value
    )


def _proposal(payload: Any, index: int) -> dict[str, Any]:
    loc = f"proposals[{index}]"
    if not isinstance(payload, dict) or set(payload) != _PROPOSAL_FIELDS:
        _fail("schema_error", loc)
    proposal_id = payload.get("proposal_id")
    if not isinstance(proposal_id, str) or not _PROPOSAL_ID.fullmatch(proposal_id):
        _fail("schema_error", loc)
    kind = payload.get("candidate_kind")
    subject = payload.get("subject")
    definition = payload.get("definition")
    if kind not in {"key", "grain", "relationship"} or not isinstance(subject, dict) or not isinstance(definition, dict):
        _fail("schema_error", loc)
    if kind == "key":
        _typed_subject(subject, frozenset({"asset_id"}), loc)
        _exact_fields(definition, _KEY_FIELDS, loc)
        if definition.get("uniqueness") not in {"unique", "nonunique", "unknown"}:
            _fail("schema_error", loc)
        if definition.get("nulls") not in {"none", "present", "unknown"}:
            _fail("schema_error", loc)
        if not isinstance(definition.get("column"), str) or not _PATH.fullmatch(definition["column"]):
            _fail("schema_error", loc)
    elif kind == "grain":
        _typed_subject(subject, frozenset({"asset_id"}), loc)
        _exact_fields(definition, _GRAIN_FIELDS, loc)
        if definition.get("certainty") != "unverified":
            _fail("schema_error", loc)
        if not grain_hypothesis_valid(definition.get("hypothesis")):
            _fail("schema_error", loc)
    else:
        _typed_subject(subject, _RELATION_SUBJECT, loc)
        for key in _RELATION_SUBJECT:
            if key.endswith("_column") and not _PATH.fullmatch(str(subject.get(key))):
                _fail("schema_error", loc)
        _exact_fields(definition, _RELATION_FIELDS, loc)
        if definition.get("cardinality") not in {
            "one_to_one",
            "one_to_many",
            "many_to_one",
            "many_to_many",
            "unknown",
        }:
            _fail("schema_error", loc)
        if definition.get("orphans") not in {"none", "present", "unknown"}:
            _fail("schema_error", loc)
    return {
        "proposal_id": proposal_id,
        "candidate_kind": kind,
        "subject": dict(subject),
        "definition": dict(definition),
        "evidence_refs": _proposal_refs(payload.get("evidence_refs"), loc),
        "limitations": _proposal_limits(payload.get("limitations"), loc),
    }


def _typed_subject(subject: dict[str, Any], fields: frozenset[str], loc: str) -> None:
    if set(subject) != fields:
        _fail("schema_error", loc)
    for value in subject.values():
        if not isinstance(value, str) or not value or len(value) > 80:
            _fail("schema_error", loc)


def _exact_fields(payload: dict[str, Any], fields: frozenset[str], loc: str) -> None:
    if set(payload) != fields:
        _fail("schema_error", loc)


def _proposal_refs(value: Any, loc: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not value or len(value) > 8:
        _fail("schema_error", loc)
    found: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str) or not _EVIDENCE_ID.fullmatch(item) or item in seen:
            _fail("invalid_evidence_id", loc)
        seen.add(item)
        found.append(item)
    return tuple(found)


def _proposal_limits(value: Any, loc: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not value or len(value) > 4:
        _fail("schema_error", loc)
    return tuple(_short_text(item, 200, loc) for item in value)


def _clarify(payload: dict[str, Any]) -> Clarify:
    _reject_unknown(payload, CLARIFY_FIELDS, "action")
    if "question" not in payload or "missing" not in payload:
        _fail("missing_required_field", "action")
    question = _short_text(payload.get("question"), 500, "action")
    missing = payload.get("missing")
    if not isinstance(missing, list) or not missing or len(missing) > _MAX_MISSING:
        _fail("wrong_type", "action")
    return Clarify(question, tuple(_short_text(item, 200, "action") for item in missing))


def _abstain(payload: dict[str, Any]) -> Abstain:
    _reject_unknown(payload, ABSTAIN_FIELDS, "action")
    if "reason" not in payload:
        _fail("missing_required_field", "action")
    return Abstain(_short_text(payload.get("reason"), 500, "action"))


def _claim(payload: Any, index: int) -> ClaimSpec:
    loc = f"claims[{index}]"
    if not isinstance(payload, dict):
        _fail("wrong_type", loc)
    if set(payload) - (CELL_FIELDS | FIELD_CLAIM_FIELDS):
        _fail("unknown_claim_field", loc)
    if "kind" not in payload:
        _fail("missing_required_field", f"{loc}.kind")
    kind = payload["kind"]
    if kind not in CLAIM_KINDS:
        _fail("schema_error", f"{loc}.kind")
    if "evidence_id" not in payload:
        _fail("missing_required_field", f"{loc}.evidence_id")
    evidence_id = payload["evidence_id"]
    if not isinstance(evidence_id, str) or not _EVIDENCE_ID.fullmatch(evidence_id):
        _fail("invalid_evidence_id", f"{loc}.evidence_id")
    if "value" not in payload:
        _fail("missing_required_field", f"{loc}.value")
    value = _claim_value(payload["value"], f"{loc}.value")
    note = None
    if "note" in payload and payload["note"] is not None:
        note = _short_text(payload["note"], _MAX_NOTE, f"{loc}.note")
    if kind == "cell_value":
        if "path" in payload:
            _fail("incompatible_selector", f"{loc}.path")
        if "row_index" not in payload:
            _fail("missing_required_field", f"{loc}.row_index")
        if "column_index" not in payload:
            _fail("missing_required_field", f"{loc}.column_index")
        _reject_unknown(payload, CELL_FIELDS, loc)
        return ClaimSpec(
            kind,
            evidence_id,
            value,
            row_index=_index(payload["row_index"], f"{loc}.row_index"),
            column_index=_index(payload["column_index"], f"{loc}.column_index"),
            note=note,
        )
    if "row_index" in payload or "column_index" in payload:
        _fail("incompatible_selector", loc)
    if "path" not in payload:
        _fail("missing_required_field", f"{loc}.path")
    _reject_unknown(payload, FIELD_CLAIM_FIELDS, loc)
    path = payload["path"]
    if not isinstance(path, str) or len(path) > _MAX_PATH or not _PATH.fullmatch(path):
        _fail("schema_error", f"{loc}.path")
    return ClaimSpec(kind, evidence_id, value, path=path, note=note)


def _claim_value(value: Any, location: str) -> Any:
    if value is None or isinstance(value, str):
        if isinstance(value, str) and len(value) > _MAX_VALUE_TEXT:
            _fail("schema_error", location)
        return value
    if isinstance(value, bool) or type(value) is int:
        return value
    if type(value) is float:
        if value != value or value in (float("inf"), float("-inf")):
            _fail("wrong_type", location)
        return value
    _fail("wrong_type", location)


def _index(value: Any, location: str) -> int:
    if type(value) is not int or isinstance(value, bool) or value < 0 or value > _MAX_INDEX:
        _fail("wrong_type", location)
    return value


def _short_text(value: Any, limit: int, location: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        _fail("wrong_type", location)
    return value
