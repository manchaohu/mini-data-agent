"""MDA-02-R R03: semantic import keeps the business meaning or rejects the element.

Each reviewer mutation runs import -> approve -> compute on the synthetic variant. Expected numbers come from the generated rows:
orders sum 39760, refunds 175 (damaged 150, late 25), so net 39585 and net of damaged refunds only 39610.
"""

from __future__ import annotations

import json

import pytest

from mini_data_agent.app import AppError, bi
from mini_data_agent.app.session import AppSession
from mini_data_agent.app.workspace import install_semantic
from mini_data_agent.pro import domains, mf_import
from mini_data_agent.pro import semantic_assistant as sa
from tests.mda02.support import requires_pro
from tests.mda02.variant import build_variant

pytestmark = requires_pro

TEXT = domains.metricflow_yaml("retail_sales")
DAMAGED = "{{ Dimension('refund__reason') }} = 'damaged'"


@pytest.fixture()
def v(tmp_path):
    return build_variant(tmp_path / "variant")


def installed_hash(v) -> str:
    return json.loads((v.workspace / "semantic.json").read_text())["canonical_hash"]


def install_baseline(v):
    session = v.session()
    draft = sa.from_metricflow(session, TEXT, semantic_id="baseline")
    sa.approve(session, draft["draft_id"], draft_hash=draft["draft_hash"], version="1")
    return draft


def value(v, metric):
    return bi.compute_metric(AppSession.open(v.workspace, budget={"max_rows": 1000}), metric, "1")


def sums(v):
    orders = sum(r[6] for r in v.orders)
    refunds = sum(r[3] for r in v.refunds)
    damaged = sum(r[3] for r in v.refunds if r[4] == "damaged")
    return orders, refunds, damaged


MUTATIONS = {
    "derived_filter": TEXT.replace("  type: derived\n", "  type: derived\n  filter: \"{{ Dimension('order__status') }} = 'pending'\"\n"),
    "input_metric_filter": TEXT.replace("      - name: refund_total\n", f"      - name: refund_total\n        filter: \"{DAMAGED}\"\n"),
    "offset_window": TEXT.replace("      - name: refund_total\n", "      - name: refund_total\n        offset_window: 7 days\n"),
    "offset_to_grain": TEXT.replace("      - name: refund_total\n", "      - name: refund_total\n        offset_to_grain: month\n"),
    "input_alias": TEXT.replace("      - name: refund_total\n", "      - name: refund_total\n        alias: rt\n"),
}


def test_the_baseline_numbers_match_the_generated_rows_and_stay_certified(v):
    orders, refunds, _ = sums(v)
    draft = install_baseline(v)
    # RF2: the derived metric has a filtered parent, so only the two simple metrics are imported; the derived one is rejected
    assert [r["element"] for r in draft["rejected"]] == ["metric:revenue_after_refunds"] and draft["kernel_validation"] == {"valid": True}
    assert (orders, refunds, orders - refunds) == (39760, 175, 39585)
    results = {m: value(v, m) for m in ("completed_revenue", "refund_total")}
    assert [(r.certified, r.value) for r in results.values()] == [(True, 39760), (True, 175)]
    # the retail data happens to make both definitions equal (39585); equality on a snapshot is not a permit: the source name stays rejected
    source = value(v, "revenue_after_refunds")
    assert source.certified is False and source.value is None


@pytest.mark.parametrize("name", sorted(MUTATIONS))
def test_r03_unsupported_derived_conditions_are_rejected_and_never_certify_the_old_number(v, name):
    install_baseline(v)
    before = installed_hash(v)
    session = v.session()
    draft = sa.from_metricflow(session, MUTATIONS[name], semantic_id=f"mutant-{name}")
    assert installed_hash(v) == before  # importing never rewrites the confirmed configuration
    rejected = {r["element"]: r["reason"] for r in draft["rejected"]}
    assert "metric:revenue_after_refunds" in rejected and "not ignored" in rejected["metric:revenue_after_refunds"]
    assert [m["metric_id"] for m in draft["document"]["metrics"]] == ["completed_revenue", "refund_total"]
    assert draft["kernel_validation"] == {"valid": True}
    # the operator approves the (reduced) draft explicitly: the rejected metric is not installed, so it cannot certify anything
    approved = sa.approve(session, draft["draft_id"], draft_hash=draft["draft_hash"], version="1", replace_hash=before)
    assert "metric:revenue_after_refunds" in json.dumps(json.loads((v.workspace / "pro" / "approvals" / f"{approved['approval']}.json").read_text())["rejected_elements"])
    try:
        outcome = value(v, "revenue_after_refunds")
        assert not outcome.certified and outcome.value is None
    except AppError:
        pass  # an unknown metric is refused outright
    assert value(v, "completed_revenue").value == 39760 and value(v, "refund_total").value == 175  # the supported parts still work


def test_r03_the_damaged_input_filter_is_either_computed_exactly_or_rejected_never_39585(v):
    """The counterexample: the filter on the derived input was dropped and 39585 was certified; 39610 is the independent truth."""

    orders, refunds, damaged = sums(v)
    assert orders - damaged == 39610 and orders - refunds == 39585
    install_baseline(v)
    session = v.session()
    mutated = sa.from_metricflow(session, MUTATIONS["input_metric_filter"], semantic_id="damaged")
    approved = sa.approve(session, mutated["draft_id"], draft_hash=mutated["draft_hash"], version="1", replace_hash=installed_hash(v))
    assert approved["replaced"] is True
    try:
        outcome = value(v, "revenue_after_refunds")
        assert not (outcome.certified and outcome.value == 39585)
    except AppError:
        pass


def test_r03_control_a_supported_equality_filter_on_a_simple_metric_and_a_native_metric_give_the_exact_filtered_number(v):
    """Supported route to 'net of damaged refunds': filter the refund metric, then the operator defines the native difference."""

    text = TEXT.replace("  type_params:\n    measure: refund_amount\n", f"  type_params:\n    measure: refund_amount\n  filter: \"{DAMAGED}\"\n")
    session = v.session()
    draft = sa.from_metricflow(session, text, semantic_id="damaged-simple")
    assert [r["element"] for r in draft["rejected"]] == ["metric:revenue_after_refunds"] and draft["kernel_validation"] == {"valid": True}
    sa.approve(session, draft["draft_id"], draft_hash=draft["draft_hash"], version="1")
    _orders, _refunds, damaged = sums(v)
    refund = value(v, "refund_total")
    assert (refund.certified, refund.value) == (True, damaged) and damaged == 150
    installed = json.loads((v.workspace / "semantic.json").read_text())
    native = sa.with_native_difference(installed, metric_id="net_of_damaged_parent_grain", source_metric="revenue_after_refunds", label="Net of damaged refunds parent grain", definition="Native operator definition: completed revenue minus only the damaged refunds of those orders", parent_metric="completed_revenue", child_metric="refund_total")
    install_semantic(v.workspace, native, replace=True)
    net = value(v, "net_of_damaged_parent_grain")
    assert (net.certified, net.value) == (True, 39760 - 150)  # independent truth: 39610
    assert value(v, "revenue_after_refunds").certified is False


def test_r03_a_filter_dimension_reached_through_another_entity_is_rejected(v):
    text = TEXT.replace("  type_params:\n    measure: refund_amount\n", "  type_params:\n    measure: refund_amount\n  filter: \"{{ Dimension('order__reason') }} = 'damaged'\"\n")
    draft = sa.from_metricflow(v.session(), text, semantic_id="foreign-prefix", store=False)
    rejected = {r["element"]: r["reason"] for r in draft["rejected"]}
    assert "primary entity" in rejected["metric:refund_total"]
    assert "refund_total" not in [m["metric_id"] for m in draft["document"]["metrics"]]
    assert "revenue_after_refunds" in " ".join(rejected)  # the dependent derived metric is blocked too


@pytest.mark.parametrize(
    "old,new,element,blocked_metric",
    [
        ("      expr: order_id\n  measures:\n    - name: order_amount", "      expr: order_id\n      role: buyer\n  measures:\n    - name: order_amount", "semantic_model:orders", "completed_revenue"),
        ("    - name: reason\n      type: categorical\n", "    - name: reason\n      type: categorical\n      is_partition: true\n", "dimension:refunds.reason", None),
        ("  name: refund_total\n", "  name: refund_total\n  config:\n    meta:\n      a: b\n", "metric:refund_total", "refund_total"),
        ("    measure: refund_amount\n", "    measure:\n      name: refund_amount\n      fill_nulls_with: 0\n", "metric:refund_total", "refund_total"),
    ],
)
def test_r03_a_field_outside_the_per_level_allowlist_rejects_that_element_and_its_dependents(v, old, new, element, blocked_metric):
    assert old in TEXT
    draft = sa.from_metricflow(v.session(), TEXT.replace(old, new, 1), semantic_id="levels", store=False)
    rejected = {r["element"]: r["reason"] for r in draft["rejected"]}
    assert element in rejected and "not ignored" in rejected[element]
    mapped_ids = {m["metric_id"] for m in draft["document"]["metrics"]}
    # the derived metric is rejected in every case (filtered parent); an element with an unsupported field also removes what depends on it
    assert "revenue_after_refunds" not in mapped_ids
    assert {"completed_revenue", "refund_total"} - mapped_ids == ({blocked_metric} if blocked_metric else set())


def test_r03_unknown_fields_still_fail_in_the_real_parser(v):
    text = TEXT.replace("  type: derived\n", "  type: derived\n  unknown_business_field: 1\n")
    with pytest.raises(AppError) as caught:
        sa.from_metricflow(v.session(), text, semantic_id="unknown", store=False)
    assert caught.value.code == "metricflow_parse"


def test_r03_the_screen_lists_every_level_and_reads_both_document_shapes():
    docs = mf_import.strict_documents(
        "semantic_models:\n  - name: m\n    primary_entity: e\n    entities: []\n---\nmetrics:\n  - name: d\n    type: derived\n    filter: \"{{ Dimension('a__b') }} = 'x'\"\n    type_params:\n      expr: a - b\n      metrics:\n        - name: a\n          offset_window: 1 day\n        - name: b\n"
    )
    screen = mf_import.screen_documents(docs)
    assert "m" in screen.models and "primary_entity" in screen.models["m"]
    assert "'filter'" in screen.metrics["d"] and "offset_window" in screen.metrics["d"]


def test_r03_second_domain_baseline_and_a_filtered_input_mutation(tmp_path):
    from tests.mda02.support import build

    built = build(tmp_path, "logistics", "journey_fixed", name="r03-logistics", per_day=20)
    text = (built.files / "metricflow.yml").read_text(encoding="utf-8")
    session = built.session()
    plain = sa.from_metricflow(session, text, semantic_id="log", store=False)
    assert [r["element"] for r in plain["rejected"]] == ["metric:fees_after_incidents"] and "parent-grain" in plain["rejected"][0]["reason"]
    assert [m["metric_id"] for m in plain["document"]["metrics"]] == ["delivered_fees", "incident_cost_total"]
    broken = sa.from_metricflow(session, text.replace("      - name: incident_cost_total\n", "      - name: incident_cost_total\n        offset_window: 3 days\n"), semantic_id="log-mut", store=False)
    assert [r["element"] for r in broken["rejected"]] == ["metric:fees_after_incidents"] and "offset_window" in broken["rejected"][0]["reason"]


def test_rf2_a_pending_parent_makes_the_source_and_native_numbers_differ_and_the_source_name_is_never_certified(tmp_path):
    """The reviewer's counterexample: order 30 is pending, its refund of 25 stays. Source expression 39335, native parent grain 39360."""

    v = build_variant(tmp_path / "pending", pending_orders=(30,))
    completed = {r[0]: r[6] for r in v.orders if r[5] == "completed"}
    parent = sum(completed.values())
    child_all = sum(r[3] for r in v.refunds)
    linked = sum(r[3] for r in v.refunds if r[1] in completed)
    assert (parent, child_all, linked, parent - child_all, parent - linked) == (39510, 175, 150, 39335, 39360)
    session = v.session()
    draft = sa.from_metricflow(session, TEXT, semantic_id="source")
    assert [r["element"] for r in draft["rejected"]] == ["metric:revenue_after_refunds"]
    assert draft["document"]["metrics"] and "revenue_after_refunds" not in json.dumps(draft["document"])
    sa.approve(session, draft["draft_id"], draft_hash=draft["draft_hash"], version="1")
    assert [value(v, m).value for m in ("completed_revenue", "refund_total")] == [39510, 175]
    source = value(v, "revenue_after_refunds")
    assert source.certified is False and source.value is None  # never 39360 under the MetricFlow name
    installed = json.loads((v.workspace / "semantic.json").read_text())
    # the native definition cannot take the source name, and with its own name it certifies the native number, not the source one
    with pytest.raises(AppError) as caught:
        sa.with_native_difference(installed, metric_id="revenue_after_refunds", source_metric="revenue_after_refunds", label="x", definition="y", parent_metric="completed_revenue", child_metric="refund_total")
    assert caught.value.code == "semantic_name_taken"
    native = sa.with_native_difference(installed, metric_id="revenue_after_refunds_parent_grain", source_metric="revenue_after_refunds", label="Revenue after refunds parent grain", definition="Native operator definition: completed revenue minus only the refunds of those orders", parent_metric="completed_revenue", child_metric="refund_total")
    install_semantic(v.workspace, native, replace=True)
    result = value(v, "revenue_after_refunds_parent_grain")
    assert (result.certified, result.value) == (True, 39360) and result.value != parent - child_all


def test_rf2_the_same_derived_metric_over_an_unfiltered_parent_is_still_imported_and_certified(v):
    """Native difference over an unfiltered parent equals the independent child total (the kernel rejects orphans and null keys), so it maps."""

    text = TEXT.replace("  filter: \"{{ Dimension('order__status') }} = 'completed'\"\n", "")
    assert text != TEXT
    session = v.session()
    draft = sa.from_metricflow(session, text, semantic_id="unfiltered-parent")
    assert draft["rejected"] == [] and [m["metric_id"] for m in draft["document"]["metrics"]] == ["completed_revenue", "refund_total", "revenue_after_refunds"]
    sa.approve(session, draft["draft_id"], draft_hash=draft["draft_hash"], version="1")
    orders, refunds, _ = sums(v)
    net = value(v, "revenue_after_refunds")
    assert (net.certified, net.value) == (True, orders - refunds)  # all orders, all refunds: 39760 - 175


def test_rf2_a_workspace_approved_by_an_older_import_is_not_rewritten_by_a_new_import(v):
    """An installed configuration from before RF2 stays as it is; only an explicit approval with its hash can replace it."""

    session = v.session()
    legacy = domains.semantic_document("retail_sales")  # the native document that still carries the source name for its own, native, demo workspace
    legacy["scope_id"] = session.config.scope_id
    install_semantic(v.workspace, legacy)
    before = installed_hash(v)
    draft = sa.from_metricflow(session, TEXT, semantic_id="again")
    assert installed_hash(v) == before
    with pytest.raises(AppError) as caught:
        sa.approve(session, draft["draft_id"], draft_hash=draft["draft_hash"], version="1")
    assert caught.value.code == "semantic_exists" and installed_hash(v) == before
