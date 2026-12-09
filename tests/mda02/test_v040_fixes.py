"""Regression tests for the two defects found by MDA-03 and fixed for 0.4.0a1.

F1: Great Expectations groups validation results by column, so pairing results with rules by position swapped the
counts of same-column rules that were not adjacent. Results are now paired by a tag in the expectation meta.
F2: a model hint for a measure that the deterministic pass had already drafted was skipped, and the description
ranking could then drop that measure's metric from the draft (MDA-03 case M04).
"""

from __future__ import annotations

import pytest

from mini_data_agent.pro import quality
from mini_data_agent.pro import semantic_assistant as sa
from tests.mda02.support import build_cached as build
from tests.mda02.support import copy_workspace, requires_pro

pytestmark = requires_pro


def _interleaved(narrow_max: int) -> dict:
    # Two range rules on amount_cents separated by a rule on another column: GX returns them adjacent.
    return {
        "schema": "mda.quality.1", "ruleset_id": "interleaved", "version": "1", "scope_id": "scope-retail-sales", "status": "confirmed",
        "rules": [
            {"rule_id": "amount_narrow", "type": "range", "asset": "main.orders", "column": "amount_cents", "min": 0, "max": narrow_max},
            {"rule_id": "status_values", "type": "value_set", "asset": "main.orders", "column": "status", "values": ["completed", "pending", "cancelled"]},
            {"rule_id": "amount_wide", "type": "range", "asset": "main.orders", "column": "amount_cents", "min": -10**12, "max": 10**12},
            {"rule_id": "customer_present", "type": "not_null", "asset": "main.orders", "column": "customer_id"},
        ],
    }


def test_gx_results_of_non_adjacent_same_column_rules_are_paired_by_rule(retail_dq):
    orders = retail_dq.csv("orders")
    amounts = sorted(int(r["amount_cents"]) for r in orders if r["amount_cents"] != "")
    narrow_max = amounts[len(amounts) // 2]  # about half of the rows fail the narrow rule, none fail the wide one
    session = retail_dq.session()
    report = quality.run_quality(session, quality.ruleset_from_document(session, _interleaved(narrow_max)), persist=False)
    rules = {r["rule_id"]: r for r in report["rules"]}
    expected_narrow = sum(1 for a in amounts if not 0 <= a <= narrow_max)
    assert expected_narrow > 0
    for rule_id, failed in (("amount_narrow", expected_narrow), ("amount_wide", 0)):
        entry = rules[rule_id]
        assert entry["executor"] == "great_expectations", entry
        assert entry["cross_check"]["agree"] is True
        assert entry["failed_rows"] == failed
        gx_counts = next(e for e in entry["executors"] if e["executor"] == "great_expectations")
        assert gx_counts["failed_rows"] == failed
    assert rules["amount_wide"]["status"] == "passed" and rules["amount_narrow"]["status"] == "rule_failed"
    assert rules["status_values"]["failed_rows"] == sum(1 for r in orders if r["status"] not in ("completed", "pending", "cancelled"))
    assert not any(r["status"] == "needs_verification" for r in report["rules"])


@pytest.fixture()
def fixed(shared, tmp_path):
    return copy_workspace(build(shared, "retail_sales", "journey_fixed", name="v040-fixed", per_day=30), tmp_path / "ws")


def test_a_hint_for_an_already_drafted_measure_keeps_its_metric(fixed):
    from mini_data_agent.pro import model as pro_model

    session = fixed.session()
    description = "refund amounts"
    baseline = sa.propose(session, description, store=False)
    base_ids = {m["metric_id"] for m in baseline["document"]["metrics"]}
    measure_ids = {m["measure_id"] for m in baseline["document"]["measures"]}
    # The deterministic pass drafts the orders amount measure, but the ranking for "refund amounts" drops its metric.
    assert "orders_amount_cents" in measure_ids and "orders_amount_cents_total" not in base_ids
    payload, columns = sa.hint_payload(session)
    scripted = [{"asset": "main.orders", "column": "amount_cents", "filter": None, "label": "Order amounts", "rationale": "simulated"}]
    hints = pro_model.request("semantic_hints", payload, pro_model.validate_metric_hints(columns), mode="scripted", scripted=scripted)
    assert hints.model_calls == 0 and len(hints.items) == 1
    draft = sa.propose(session, description, hints=hints, store=False)
    ids = {m["metric_id"] for m in draft["document"]["metrics"]}
    assert "orders_amount_cents_total" in ids and base_ids <= ids
    assert [m["measure_id"] for m in draft["document"]["measures"]].count("orders_amount_cents") == 1  # no duplicate definition
    assert any(p["kind"] == "model_hint" and p["outcome"] == "kept_existing" for p in draft["proposals"])
    assert draft["kernel_validation"]["valid"] is True and draft["approved"] is False


@pytest.mark.parametrize("damage", ["untagged", "duplicated", "unknown"])
def test_gx_results_that_cannot_be_paired_fail_closed_for_the_asset(monkeypatch, damage):
    """A GX result without our tag, a duplicated tag or an unknown tag is never attributed to a rule."""

    import pandas as pd
    from great_expectations.datasource.fluent.interfaces import Batch

    from mini_data_agent.pro.rules import Rule

    real_validate = Batch.validate

    def damaged_validate(self, *args, **kwargs):
        outcome = real_validate(self, *args, **kwargs)
        first = outcome.results[0].expectation_config
        if damage == "untagged":
            first.meta = {}
        elif damage == "duplicated":
            first.meta = dict(outcome.results[1].expectation_config.meta)
        else:
            first.meta = {quality.GX_RULE_TAG: "not_a_rule"}
        return outcome

    monkeypatch.setattr(Batch, "validate", damaged_validate)
    frame = pd.DataFrame({"a": pd.array([1, 2, 50], dtype="Int64"), "s": pd.array(["x", "y", "z"], dtype="string")})
    rules = [
        Rule(rule_id="r_range", type="range", asset="main.t", params={"column": "a", "min": 0, "max": 10}),
        Rule(rule_id="r_set", type="value_set", asset="main.t", params={"column": "s", "values": ["x", "y"]}),
    ]
    out = quality.run_gx_asset("main.t", rules, frame, {"a": "integer", "s": "text"})
    assert out == {"r_range": {"error": "gx_result_unpaired"}, "r_set": {"error": "gx_result_unpaired"}}
