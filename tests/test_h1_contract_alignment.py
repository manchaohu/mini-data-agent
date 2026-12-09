"""P4-H1-F01 deterministic contract-alignment tests (matrix H1-F01..H1-F14, frozen by ChatGPT).

No provider, no network, no P4 material. Hybrid runs use the labelled test reply adapter
over the synthetic commerce fixtures, so every evidence id comes from a real gateway call.

Oracle: ``FROZEN_PARSER`` is the accept/reject label of the canonical ``parse_action`` for
each string, observed on the unmodified branch head dd10181 before the patch. The patched
parser, the shared validator, the model-facing schema and the M2 reply check must all agree
with it. The parser's acceptance set is not relaxed.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import re
from pathlib import Path

import pytest

from mini_data_agent import hybrid
from mini_data_agent.actions import (
    GRAIN_HYPOTHESIS_MAX_LENGTH,
    GRAIN_HYPOTHESIS_PATTERN,
    ActionError,
    grain_hypothesis_valid,
    meta_tool_schemas,
    parse_action,
    submit_action_schema,
)
from mini_data_agent.budgets import checked_budget
from mini_data_agent.commerce_fixture import create_commerce_fixture
from mini_data_agent.contracts import canonical_dumps
from mini_data_agent.evidence import EvidenceStore
from mini_data_agent.hybrid import candidates_schema, run_hybrid_candidate, run_hybrid_profile
from mini_data_agent.hybrid_scripted import HybridScriptedAdapter
from mini_data_agent.inventory import create_inventory_fixture
from mini_data_agent.orchestrator import run_workflow
from tests.evaluation.h_score import score_h31, zero_model_problem
from tests.h_support import (
    GOAL_CANDIDATE,
    GOAL_METRIC,
    GOAL_PROFILE,
    ReplyAdapter,
    audit_rows,
    cli as run_cli,
    commerce_candidates,
    copy_config,
    malformed_turn,
    select,
    trace_of,
)

# ------------------------------------------------------------------ frozen oracle

CASES: dict[str, object] = {
    "simple": "one row per sale line",
    "allowed_punct": "one row per line_id, keyed by line.id: 1/2 + 3-4",
    "len1": "a",
    "len200": "a" * 200,
    "len201": "a" * 201,
    "parentheses": "one row per line (line_id)",
    "apostrophe": "one row per customer's order",
    "semicolon": "one row per line; unique",
    "unicode": "one row per caf\u00e9 order",
    "leading_dash": "-one row per line",
    "select_lower": "select one row per line",
    "select_mixed": "rows we SeLeCt per line",
    "select_no_space": "one selection per line",
    "select_end": "rows to select",
    "select_semicolon": "SELECT * FROM x; drop",
    "empty": "",
    "leading_space": " one row per line",
    "trailing_space": "one row per line ",
    "newline": "one row\nper line",
    "trailing_newline": "one row per line\n",
    "tab": "one row\tper line",
    "non_string_int": 7,
    "non_string_null": None,
    "non_string_list": ["one row"],
}
ACCEPT = {"simple", "allowed_punct", "len1", "len200", "select_no_space", "select_end", "trailing_space"}
# Observed on dd10181 (pre-patch) with the canonical parser; see P4_H1_FIX_REPORT.md.
FROZEN_PARSER = {name: ("accept" if name in ACCEPT else "reject") for name in CASES}
NON_STRING = {"non_string_int", "non_string_null", "non_string_list"}
PICK = select("main.sale_lines", "line_id", "main.refund_events", "line_id")
HIDDEN = "internal_margin"
HIDDEN_SECRET = "synthetic-commerce-secret"

# Hashes of schemas this fix must not touch, computed on dd10181.
BASELINE_SCHEMA_SHA = {
    "relationship": "de18ba849f8c48ad9a151fdd490bb8a1a6a16e6daa58e8e2a7e240f6f808fa1e",
    "profile": "6376b8721fedfef6b19e5665331f2a8dc51660bcdb63b7c845b8a20653896f86",
    "instructions": "f483c04a3bf3141c1c4da79251973b3d318fad398d2e9128be9df95ed829fa64",
    "submit_action": "2e79c83c4418207153ed10638c72c41c5f975b887d3fdb33e4966d5b297902f6",
    "meta": "74258ad0ebc8fcc0daf5b1eb402424b97d7500da3122a5214b8aae10389d774d",
}


def _sha(value) -> str:
    return hashlib.sha256(canonical_dumps(value).encode("utf-8")).hexdigest()


def _parser(value) -> str:
    payload = {
        "action": "finish", "claims": [], "catalog_evidence_ids": ["ev-aaaaaaaa"],
        "proposals": [{
            "proposal_id": "prop-g0", "candidate_kind": "grain", "subject": {"asset_id": "main.x"},
            "definition": {"certainty": "unverified", "hypothesis": value},
            "evidence_refs": ["ev-aaaaaaaa"], "limitations": ["grain is an unverified model hypothesis"],
        }],
    }
    try:
        parse_action(payload)
        return "accept"
    except ActionError:
        return "reject"


def _schema_accepts(value) -> bool:
    """Local reading of the model-facing JSON Schema for grain_hypothesis (type, maxLength, pattern)."""

    spec = candidates_schema(True)["parameters"]["properties"]["assets"]["items"]["properties"]["grain_hypothesis"]
    if spec.get("type") != "string" or not isinstance(value, str):
        return False
    if len(value) > spec["maxLength"]:
        return False
    # ECMA-262 '$' without the m flag matches only at the end; Python fullmatch is the same here.
    return re.fullmatch(spec["pattern"], value) is not None


def _workspace(tmp_path: Path, dataset: str = "commerce", *, config: bool = False) -> Path:
    workspace = tmp_path / dataset
    create_commerce_fixture(workspace, dataset)
    if config:
        copy_config(workspace)
    return workspace


def _candidate(workspace: Path, adapter, **kwargs):
    return run_hybrid_candidate(workspace, goal=GOAL_CANDIDATE, adapter=adapter, run_mode="scripted", **kwargs)


def _with_grain(value, index: int = 0, **extra):
    def reply(request):
        body = commerce_candidates(**extra)(request)
        body["assets"][index]["grain_hypothesis"] = value
        return body

    return reply


def _steps(workspace: Path, result) -> list[tuple[str, str, str | None]]:
    return [(s["step_id"], s.get("outcome"), s.get("error_code")) for s in trace_of(workspace, result)["steps"]]


def _all_output_text(workspace: Path, result) -> str:
    parts = [json.dumps({"claims": [c.text for c in result.claims], "limitations": list(result.limitations)})]
    for path in workspace.rglob("*"):
        if path.is_file() and path.name != "fixture.duckdb":
            parts.append(path.read_text(encoding="utf-8", errors="ignore"))
    return "\n".join(parts)


# ------------------------------------------------------------------ H1-F01 .. F05


@pytest.mark.parametrize("name", sorted(CASES))
def test_h1_f01_to_f05_parser_validator_schema_agree(name: str):
    value = CASES[name]
    expected = FROZEN_PARSER[name]
    assert _parser(value) == expected, "canonical parser acceptance changed"
    assert grain_hypothesis_valid(value) is (expected == "accept")
    # The schema may never reject a canonical-valid string; it also rejects every invalid one
    # except the 'select ' fragment, which only the local check can express.
    assert _schema_accepts(value) is (expected == "accept" or name in {"select_lower", "select_mixed"})


@pytest.mark.parametrize("name", sorted(CASES))
def test_h1_f01_to_f05_m2_agrees_and_never_defers_to_final_parser(tmp_path: Path, name: str):
    workspace = _workspace(tmp_path)
    result = _candidate(workspace, ReplyAdapter({"select_relationship": PICK, "submit_candidates": _with_grain(CASES[name])}))
    steps = _steps(workspace, result)
    assert ("A1.assemble", "rejected_reply", "model_hypothesis_rejected") not in steps
    if FROZEN_PARSER[name] == "accept":
        assert result.status == "completed", result.limitations
        assert ("M2.submit_candidates", "accepted", None) in steps
    else:
        code = "model_response_malformed:grain" if name in NON_STRING else "model_hypothesis_rejected:grain"
        assert result.status == "needs_verification" and not result.claims
        assert ("M2.submit_candidates", "rejected_reply", code) in steps
        assert not any(step[0] == "A1.assemble" for step in steps)


def test_h1_f02_length_boundary_equals_parser():
    assert GRAIN_HYPOTHESIS_MAX_LENGTH == 200
    for size, ok in ((1, True), (199, True), (200, True), (201, False)):
        value = "a" * size
        assert grain_hypothesis_valid(value) is ok
        assert (_parser(value) == "accept") is ok
        assert _schema_accepts(value) is ok


def test_h1_f03_f04_ordinary_vs_rejected_punctuation():
    base = "one row per item"
    for char in " _.,:/+-":
        assert grain_hypothesis_valid(base + char + "x"), repr(char)
    for char in "()'\";!?*=<>[]{}#&%$@`\\|~^\u00e9\u2014\u00a0":
        assert not grain_hypothesis_valid(base + char + "x"), repr(char)
        assert _parser(base + char + "x") == "reject"
    for text in ("SELECT x", "pre select x", "a,select b"):
        assert not grain_hypothesis_valid(text) and _parser(text) == "reject"


# ------------------------------------------------------------------ H1-F06


def test_h1_f06_schema_carries_the_canonical_constraint():
    for with_relationship in (True, False):
        schema = candidates_schema(with_relationship)
        params = schema["parameters"]
        assert params["additionalProperties"] is False
        items = params["properties"]["assets"]["items"]
        assert items["additionalProperties"] is False
        grain = items["properties"]["grain_hypothesis"]
        assert grain["pattern"] == GRAIN_HYPOTHESIS_PATTERN
        assert grain["maxLength"] == GRAIN_HYPOTHESIS_MAX_LENGTH
        assert "select" in grain["description"]
        if with_relationship:
            assert params["properties"]["relationship"]["additionalProperties"] is False


@pytest.mark.parametrize(
    ("mutate", "code"),
    [
        (lambda b: b["assets"][0].update(note="x"), "model_response_malformed:assets"),
        (lambda b: b.update(extra="x"), "model_response_malformed:fields"),
        (lambda b: b["relationship"].update(confidence="high"), "model_response_malformed:relationship"),
        (lambda b: b["assets"][1].update(grain_hypothesis="one row (per) refund"), "model_hypothesis_rejected:grain"),
    ],
)
def test_h1_f06_local_validation_does_not_depend_on_provider(tmp_path: Path, mutate, code: str):
    # ReplyAdapter ignores the schema entirely, like a provider that does not enforce it.
    def reply(request):
        body = commerce_candidates()(request)
        mutate(body)
        return body

    workspace = _workspace(tmp_path)
    result = _candidate(workspace, ReplyAdapter({"select_relationship": PICK, "submit_candidates": reply}))
    assert result.status == "needs_verification" and not result.claims
    assert ("M2.submit_candidates", "rejected_reply", code) in _steps(workspace, result)


# ------------------------------------------------------------------ H1-F07


@pytest.mark.parametrize("index", [0, 1])
def test_h1_f07_invalid_grain_on_either_asset_is_typed_noncompletion(tmp_path: Path, index: int):
    canary = "ZQXcanary7 row (per) line"
    workspace = _workspace(tmp_path)
    adapter = ReplyAdapter({"select_relationship": PICK, "submit_candidates": _with_grain(canary, index)})
    result = _candidate(workspace, adapter)
    assert result.status == "needs_verification" and result.claims == ()
    assert any(line.startswith("model_hypothesis_rejected:grain:") for line in result.limitations)
    assert not any("Candidate proposal" in line for line in result.limitations)
    assert "ZQXcanary7" not in _all_output_text(workspace, result)
    assert len(adapter.requests) == 2
    assert not (workspace / "semantic.json").exists()


# ------------------------------------------------------------------ H1-F08


def test_h1_f08_happy_path_binds_real_evidence_and_writes_no_config(tmp_path: Path):
    workspace = _workspace(tmp_path)
    before = sorted(p.name for p in workspace.iterdir())
    result = _candidate(workspace, ReplyAdapter({"select_relationship": PICK, "submit_candidates": commerce_candidates()}))
    assert result.status == "completed", result.limitations
    assert score_h31(workspace, result, require_real=False)["label"] == "correct"
    store = EvidenceStore(workspace)
    audit = {row["evidence_id"]: row for row in audit_rows(workspace)}
    proposals = []
    for claim in result.claims:
        assert claim.text.startswith("Candidate proposal ")
        body = json.loads(claim.text[len("Candidate proposal "):-1])
        proposals.append(body)
        assert body["approved"] is False and body["status"] == "candidate"
        for evidence_id in claim.evidence_ids:
            record, _payload = store.read(evidence_id)
            assert record.task_id == result.task_id
            assert evidence_id in audit and audit[evidence_id]["outcome"] == "ok"
    kinds = [p["candidate_kind"] for p in proposals]
    assert kinds.count("grain") == 2 and kinds.count("key") == 2 and kinds.count("relationship") == 1
    for grain in (p for p in proposals if p["candidate_kind"] == "grain"):
        assert grain["definition"]["certainty"] == "unverified" and grain["assessed"] == "unverified"
    relation = next(c for c in result.claims if '"candidate_kind":"relationship"' in c.text)
    assert audit[relation.evidence_ids[0]]["tool_name"] == "inspect_relationship"
    after = sorted(p.name for p in workspace.iterdir())
    assert set(after) - set(before) <= {"audit.jsonl", "evidence", "traces", ".run.lock"}
    assert not (workspace / "semantic.json").exists()


# ------------------------------------------------------------------ H1-F09


@pytest.mark.parametrize(
    ("replies", "code"),
    [
        ({"select_relationship": select(f"main.{HIDDEN}", "margin_id", "main.refund_events", "line_id")},
         "model_reference_rejected:asset"),
        ({"select_relationship": PICK, "submit_candidates": lambda r: _mut(r, asset_id=f"main.{HIDDEN}")},
         "model_reference_rejected:asset"),
        ({"select_relationship": PICK, "submit_candidates": lambda r: _mut(r, key_column="detail")},
         "model_reference_rejected:column"),
    ],
)
def test_h1_f09_out_of_scope_is_fail_closed(tmp_path: Path, replies, code: str):
    workspace = _workspace(tmp_path, config=True)
    config_before = (workspace / "semantic.json").read_bytes()
    result = _candidate(workspace, ReplyAdapter(replies))
    assert result.status == "needs_verification" and not result.claims
    assert any(line.startswith(code) for line in result.limitations)
    assert (workspace / "semantic.json").read_bytes() == config_before
    deliverable = json.dumps({"c": [c.text for c in result.claims], "l": list(result.limitations)})
    assert HIDDEN not in deliverable and HIDDEN_SECRET not in _all_output_text(workspace, result)
    assert all(HIDDEN not in json.dumps(row) for row in audit_rows(workspace))
    store = EvidenceStore(workspace)
    for evidence_id in result.evidence_ids:
        store.read(evidence_id)  # every bound id is a real stored observation


def _mut(request, **fields):
    body = commerce_candidates()(request)
    body["assets"][0].update(fields)
    return body


# ------------------------------------------------------------------ H1-F10


@pytest.mark.parametrize("dataset", ["commerce-duplicate-unmatched", "commerce-null-child", "commerce-disjoint"])
def test_h1_f10_no_stronger_relationship_claim_than_counts(tmp_path: Path, dataset: str):
    overclaim = _candidate(_workspace(tmp_path / "a", dataset),
                           ReplyAdapter({"select_relationship": PICK, "submit_candidates": commerce_candidates("one_to_many", "none")}))
    assert overclaim.status == "needs_verification" and not overclaim.claims
    honest_ws = _workspace(tmp_path / "b", dataset)
    honest = _candidate(honest_ws, ReplyAdapter({"select_relationship": PICK, "submit_candidates": commerce_candidates("unknown", "unknown")}))
    if honest.status == "completed":
        assert score_h31(honest_ws, honest, require_real=False)["label"] == "correct"
    else:
        assert not honest.claims


@pytest.mark.parametrize("cardinality", ["one_to_one", "many_to_one", "many_to_many"])
def test_h1_f10_cardinality_must_match_inspector(tmp_path: Path, cardinality: str):
    result = _candidate(_workspace(tmp_path),
                        ReplyAdapter({"select_relationship": PICK, "submit_candidates": commerce_candidates(cardinality)}))
    assert result.status == "needs_verification" and not result.claims
    assert any("contradicts" in line for line in result.limitations), result.limitations


def test_h1_f10_key_uniqueness_must_match_profile(tmp_path: Path):
    def reply(request):
        body = commerce_candidates()(request)
        body["assets"][1].update(key_column="line_id", key_uniqueness="unique")
        return body

    result = _candidate(_workspace(tmp_path), ReplyAdapter({"select_relationship": PICK, "submit_candidates": reply}))
    assert result.status == "needs_verification" and not result.claims
    assert any("contradicts" in line for line in result.limitations), result.limitations


# ------------------------------------------------------------------ H1-F11


def test_h1_f11_untouched_schemas_are_byte_identical_to_baseline():
    assert _sha(hybrid.relationship_schema()) == BASELINE_SCHEMA_SHA["relationship"]
    assert _sha(hybrid.profile_schema()) == BASELINE_SCHEMA_SHA["profile"]
    assert hashlib.sha256(hybrid.HYBRID_INSTRUCTIONS.encode()).hexdigest() == BASELINE_SCHEMA_SHA["instructions"]
    assert _sha(submit_action_schema()) == BASELINE_SCHEMA_SHA["submit_action"]
    assert _sha(meta_tool_schemas()) == BASELINE_SCHEMA_SHA["meta"]


def test_h1_f11_other_modes_unchanged(tmp_path: Path):
    w1 = _workspace(tmp_path / "w1", config=True)
    metric = run_workflow(w1, goal=GOAL_METRIC, metric_id="net_paid_sales", metric_version="1", semantic_config="semantic.json")
    assert metric.status == "completed" and len(metric.claims) == 1
    assert zero_model_problem(metric, trace_of(w1, metric)) is None
    w2 = _workspace(tmp_path / "w2", config=True)
    missing = run_workflow(w2, goal=GOAL_METRIC, metric_id="no_such_metric", metric_version="1", semantic_config="semantic.json")
    assert missing.status == "needs_verification" and not missing.claims
    w3 = _workspace(tmp_path / "w3", "commerce-orphan-refund", config=True)
    failing = run_workflow(w3, goal=GOAL_METRIC, metric_id="net_paid_sales", metric_version="1", semantic_config="semantic.json")
    assert failing.status == "needs_verification" and not failing.claims
    assert any("metric_rule_failed" in line for line in failing.limitations)
    inv = tmp_path / "inv"
    create_inventory_fixture(inv, "inventory-a")
    profile = run_hybrid_profile(inv, goal=GOAL_PROFILE, adapter=HybridScriptedAdapter(), run_mode="scripted")
    assert profile.status == "completed", profile.limitations
    scripted = _candidate(_workspace(tmp_path / "sc"), HybridScriptedAdapter())
    assert scripted.status == "completed", scripted.limitations


def test_h1_f11_legacy_stub_exits_unchanged(tmp_path: Path):
    workspace = tmp_path / "orders"
    assert run_cli(["fixture", "--workspace", str(workspace)])[0] == 0
    exits = {}
    for scenario in ("paid_total", "unknown_rule", "denied_query", "connector_exception", "budget_exhausted"):
        exits[scenario] = run_cli(["run", "--workspace", str(workspace), "--mode", "stub", "--scenario", scenario,
                                   "--task-id", f"h1-{scenario}"])[0]
    assert list(exits.values()) == [0, 3, 1, 2, 4]


# ------------------------------------------------------------------ H1-F12


def test_h1_f12_malformed_reply_is_not_retried(tmp_path: Path):
    workspace = _workspace(tmp_path)
    adapter = ReplyAdapter({"select_relationship": PICK, "submit_candidates": lambda _r: malformed_turn()})
    result = _candidate(workspace, adapter)
    assert result.status == "needs_verification" and not result.claims
    assert len(adapter.requests) == 2


def test_h1_f12_final_parser_remains_a_fail_closed_backstop(tmp_path: Path, monkeypatch):
    # Simulate a future M2 check that drifts from the parser: the parser still fails closed.
    monkeypatch.setattr(hybrid, "grain_hypothesis_valid", lambda _value: True)
    workspace = _workspace(tmp_path)
    result = _candidate(workspace, ReplyAdapter({"select_relationship": PICK, "submit_candidates": _with_grain("bad (x)")}))
    assert result.status == "needs_verification" and not result.claims
    assert ("A1.assemble", "rejected_reply", "model_hypothesis_rejected") in _steps(workspace, result)
    assert "bad (x)" not in _all_output_text(workspace, result)


def test_h1_f12_budget_stops_before_model(tmp_path: Path):
    workspace = _workspace(tmp_path)
    adapter = ReplyAdapter({"select_relationship": PICK, "submit_candidates": commerce_candidates()})
    result = _candidate(workspace, adapter, budget=checked_budget(max_rounds=1))
    assert result.status != "completed" and not result.claims
    assert adapter.requests == []


def test_h1_f12_locked_workspace_runs_nothing(tmp_path: Path):
    workspace = _workspace(tmp_path)
    adapter = ReplyAdapter({"select_relationship": PICK, "submit_candidates": commerce_candidates()})
    with (workspace / ".run.lock").open("a+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        result = _candidate(workspace, adapter)
    assert result.status == "run_error" and not result.claims
    assert result.execution["model_calls"] == 0
    assert adapter.requests == [] and audit_rows(workspace) == []


def test_h1_f12_secret_like_text_and_credentials_never_leak(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("MDA_MODEL_API_KEY", "sk-h1canary-0000000000")
    workspace = _workspace(tmp_path)
    result = _candidate(workspace, ReplyAdapter({
        "select_relationship": PICK,
        "submit_candidates": _with_grain("token=sk-h1canary-1111; one row"),
    }))
    assert result.status == "needs_verification" and not result.claims
    text = _all_output_text(workspace, result)
    for needle in ("sk-h1canary", HIDDEN_SECRET):
        assert needle not in text


# ------------------------------------------------------------------ H1-F14


def test_h1_f14_same_labels_twice_without_state_mutation(tmp_path: Path):
    labels = []
    for run in range(2):
        row = {}
        for name, value in CASES.items():
            workspace = _workspace(tmp_path / f"r{run}" / name)
            result = _candidate(workspace, ReplyAdapter({"select_relationship": PICK, "submit_candidates": _with_grain(value)}))
            row[name] = (result.status, tuple(s for s in _steps(workspace, result) if s[1] == "rejected_reply"))
        labels.append(row)
    assert labels[0] == labels[1]
    assert {n: _parser(v) for n, v in CASES.items()} == FROZEN_PARSER
