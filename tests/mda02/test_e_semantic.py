"""MDA-02 E / V05: Semantic Assistant, MetricFlow-style import, approval, Trusted BI numbers."""

from __future__ import annotations

import json

import pytest

from mini_data_agent.app import AppError, bi
from mini_data_agent.pro import components, domains
from mini_data_agent.pro import semantic_assistant as sa
from mini_data_agent.pro.mf_import import ImportRefused, import_text, strict_documents
from mini_data_agent.pro.quality import load_scope
from mini_data_agent.semantic_model import SemanticError, validate_model
from tests.mda02.support import approve_source_and_native, child_events, copy_workspace, inject_child, process_exists, requires_pro, sha256
from tests.mda02.support import build_cached as build

pytestmark = requires_pro


@pytest.fixture()
def fixed(shared, tmp_path):
    return copy_workspace(build(shared, "retail_sales", "journey_fixed", name="sem-fixed", per_day=30), tmp_path / "ws")


@pytest.fixture()
def raw(shared, tmp_path):
    return copy_workspace(build(shared, "retail_sales", "journey", name="sem-raw", per_day=30), tmp_path / "ws")


def mf_text(built, domain="retail_sales"):
    return domains.metricflow_yaml(domain)


def approve_mf(built, domain="retail_sales"):
    session = built.session()
    draft = sa.from_metricflow(session, mf_text(built, domain), semantic_id=f"{domain}_mf")
    result = sa.approve(session, draft["draft_id"], draft_hash=draft["draft_hash"], version="1")
    return draft, result


def test_metricflow_subset_becomes_a_draft_with_losses_listed_and_nothing_installed(fixed):
    session = fixed.session()
    before = sorted(p.name for p in fixed.workspace.iterdir())
    draft = sa.from_metricflow(session, mf_text(fixed), semantic_id="retail_mf")
    assert draft["approved"] is False and draft["requires_operator_approval"] is True and draft["kernel_validation"] == {"valid": True}
    assert not (fixed.workspace / "semantic.json").exists() and "semantic.json" not in before
    # MDA-02-RF2: the derived metric has a filtered parent, so it is rejected (different meaning from the kernel's parent-grain subtraction)
    assert {m["metric_id"] for m in draft["document"]["metrics"]} == {"completed_revenue", "refund_total"}
    rejected = {r["element"]: r["reason"] for r in draft["rejected"]}
    assert list(rejected) == ["metric:revenue_after_refunds"] and "parent-grain" in rejected["metric:revenue_after_refunds"] and "separately named native metric" in rejected["metric:revenue_after_refunds"]
    assert not any("parent-grain" in item for item in draft["losses"])  # a rejection, not a loss that still installs the metric
    assert any("time dimension" in item for item in draft["losses"]) and any("agg_time_dimension" in item for item in draft["losses"])
    assert draft["engine"]["package"] == "metricflow" and draft["engine"]["version"] == components.version_of("metricflow")
    assert "no query compilation" in draft["engine"]["used"] and "node_relation" in draft["support_matrix"]["semantic_model"]
    with pytest.raises(SemanticError):  # a draft is not a loadable semantic document
        validate_model(draft, load_scope(session))
    with pytest.raises(SemanticError):
        validate_model(draft["document"], load_scope(session))  # unsealed body: no canonical hash


def test_the_real_metricflow_parser_and_validator_are_called(fixed, monkeypatch, tmp_path):
    # MDA-02-RF3: the parser runs in the isolated child; the spy sits on the real validator inside it (iso_child.py, mode spy_mf).
    log = inject_child(monkeypatch, tmp_path, "spy_mf")
    sa.from_metricflow(fixed.session(), mf_text(fixed), semantic_id="x")
    seen = [e for e in child_events(log) if e["event"] == "metricflow_validate"]
    assert len(seen) == 1 and seen[0]["manifest_type"] == "PydanticSemanticManifest"
    assert seen[0]["models"] == ["orders", "refunds"] and seen[0]["metrics"] == ["completed_revenue", "refund_total", "revenue_after_refunds"]
    assert not any(process_exists(e["pid"]) for e in child_events(log))


def test_approved_metrics_match_independent_numbers_single_table_and_join(fixed):
    draft, names = approve_source_and_native(fixed)
    orders, refunds = fixed.csv("orders"), fixed.csv("refunds")
    completed = {r["order_id"]: int(r["amount_cents"]) for r in orders if r["status"] == "completed"}
    session = fixed.session()
    revenue = bi.compute_metric(session, "completed_revenue", "1")
    assert revenue.certified and revenue.value == sum(completed.values())
    refund_total = bi.compute_metric(session, "refund_total", "1")
    assert refund_total.certified and refund_total.value == sum(int(r["refund_cents"]) for r in refunds)
    net = bi.compute_metric(session, names["native_metric"], "1")
    assert net.certified and net.value == sum(completed.values()) - sum(int(r["refund_cents"]) for r in refunds if r["order_id"] in completed)
    assert net.evidence is not None and net.evidence.all_verified and net.status == "completed"
    # the source name is not installed and cannot be certified, whatever the numbers happen to be
    source = bi.compute_metric(session, names["source_metric"], "1")
    assert source.certified is False and source.value is None


def test_second_domain_numbers_match_independent_computation(shared, tmp_path):
    built = copy_workspace(build(shared, "logistics", "journey_fixed", name="sem-log", per_day=20), tmp_path / "ws")
    _draft, names = approve_source_and_native(built, "logistics")
    shipments, incidents = built.csv("shipments"), built.csv("incidents")
    delivered = {r["shipment_id"]: int(r["fee_cents"]) for r in shipments if r["status"] == "delivered"}
    session = built.session()
    assert bi.compute_metric(session, "delivered_fees", "1").value == sum(delivered.values())
    assert bi.compute_metric(session, "incident_cost_total", "1").value == sum(int(r["cost_cents"]) for r in incidents)
    after = bi.compute_metric(session, names["native_metric"], "1")
    all_costs = sum(int(r["cost_cents"]) for r in incidents)
    on_delivered = sum(int(r["cost_cents"]) for r in incidents if r["shipment_id"] in delivered)
    assert on_delivered > 0 and on_delivered < all_costs  # the join metric really subtracts something, and not everything
    assert after.certified and after.value == sum(delivered.values()) - on_delivered  # native parent grain
    # the MetricFlow expression (independent child total) is a different number, and its name is not certifiable
    assert sum(delivered.values()) - all_costs != after.value
    assert bi.compute_metric(session, names["source_metric"], "1").certified is False


def test_nothing_is_computable_before_the_operator_approves(fixed):
    session = fixed.session()
    draft = sa.propose(session, "total completed revenue of orders")
    assert draft["approved"] is False and draft["kernel_validation"]["valid"] is True
    observation = bi.compute_metric(fixed.session(), "completed_orders_amount_cents_total", "1")
    assert observation.status == "needs_verification" and not observation.certified and observation.value is None


def test_proposal_from_description_selects_the_matching_metric_and_value_is_exact_after_approval(fixed):
    session = fixed.session()
    draft = sa.propose(session, "total completed revenue of orders")
    assert [m["metric_id"] for m in draft["document"]["metrics"]] == ["completed_orders_amount_cents_total"]
    assert any(p["kind"] == "metric_filter" and "completed" in p["subject"] for p in draft["proposals"])
    sa.approve(session, draft["draft_id"], draft_hash=draft["draft_hash"], version="1")
    value = bi.compute_metric(fixed.session(), "completed_orders_amount_cents_total", "1")
    assert value.certified and value.value == sum(int(r["amount_cents"]) for r in fixed.csv("orders") if r["status"] == "completed")


def test_approval_binds_hash_version_scope_snapshot_and_the_stored_draft(fixed, shared, tmp_path):
    session = fixed.session()
    draft = sa.from_metricflow(session, mf_text(fixed), semantic_id="retail_mf")
    for kwargs, code in (
        ({"draft_hash": "0" * 64, "version": "1"}, "draft_hash_mismatch"),
        ({"draft_hash": draft["draft_hash"], "version": "2"}, "draft_version_mismatch"),
    ):
        with pytest.raises(AppError) as err:
            sa.approve(session, draft["draft_id"], **kwargs)
        assert err.value.code == code
    assert not (fixed.workspace / "semantic.json").exists()
    # a different snapshot (other data, same scope id) must refuse the old draft
    other = copy_workspace(build(shared, "retail_sales", "journey", name="sem-other-snapshot", per_day=30), tmp_path / "other")
    target = other.session()
    stored = (fixed.workspace / "pro" / "drafts" / f"{draft['draft_id']}.json")
    copy = other.workspace / "pro" / "drafts"
    copy.mkdir(parents=True, mode=0o700, exist_ok=True)
    (copy / stored.name).write_bytes(stored.read_bytes())
    (copy / stored.name).chmod(0o600)
    other.workspace.joinpath("pro").chmod(0o700)
    with pytest.raises(AppError) as err:
        sa.approve(target, draft["draft_id"], draft_hash=draft["draft_hash"], version="1")
    assert err.value.code == "snapshot_mismatch"
    # a tampered draft file is detected before anything is installed
    text = stored.read_text()
    stored.write_text(text.replace('"approved": false', '"approved": true'))
    stored.chmod(0o600)
    with pytest.raises(AppError) as err:
        sa.approve(session, draft["draft_id"], draft_hash=draft["draft_hash"], version="1")
    assert err.value.code == "store_tampered"
    assert not (fixed.workspace / "semantic.json").exists()


def test_a_draft_for_another_scope_is_refused(shared, fixed, tmp_path):
    other = copy_workspace(build(shared, "logistics", "journey_fixed", name="sem-scope-b", per_day=20), tmp_path / "scope_b")
    draft = sa.from_metricflow(other.session(), mf_text(other, "logistics"), semantic_id="log")
    stored = other.workspace / "pro" / "drafts" / f"{draft['draft_id']}.json"
    (fixed.workspace / "pro" / "drafts").mkdir(parents=True, mode=0o700, exist_ok=True)
    (fixed.workspace / "pro").chmod(0o700)
    target = fixed.workspace / "pro" / "drafts" / stored.name
    target.write_bytes(stored.read_bytes())
    target.chmod(0o600)
    with pytest.raises(AppError) as err:
        sa.approve(fixed.session(), draft["draft_id"], draft_hash=draft["draft_hash"], version="1")
    assert err.value.code == "scope_mismatch"


def test_a_confirmed_document_is_never_overwritten_by_a_candidate(fixed):
    approve_mf(fixed)
    path = fixed.workspace / "semantic.json"
    before = sha256(path)
    installed_hash = json.loads(path.read_text())["canonical_hash"]
    session = fixed.session()
    sa.propose(session, "refund total")  # drafts and proposals do not touch the installed file
    again = sa.from_metricflow(session, mf_text(fixed), semantic_id="retail_mf_v2")
    assert sha256(path) == before
    for replace_hash in (None, "f" * 64):
        with pytest.raises(AppError) as err:
            sa.approve(session, again["draft_id"], draft_hash=again["draft_hash"], version="1", replace_hash=replace_hash)
        assert err.value.code == "semantic_exists"
        assert sha256(path) == before
    result = sa.approve(session, again["draft_id"], draft_hash=again["draft_hash"], version="1", replace_hash=installed_hash)
    assert result["replaced"] is True and sha256(path) != before
    approval = json.loads((fixed.workspace / "pro" / "approvals" / f"{result['approval']}.json").read_text())
    assert approval["replaced_hash"] == installed_hash and approval["draft_hash"] == again["draft_hash"]


def test_the_application_surface_cannot_install_anything(fixed):
    """No call of the six kernel tools, no UI import path and no draft function writes semantic.json."""

    import inspect

    from mini_data_agent.pro import quality, diagnosis, semantic_assistant, sql_advisor

    session = fixed.session()
    sa.from_metricflow(session, mf_text(fixed), semantic_id="x")
    sa.propose(session, "")
    assert not (fixed.workspace / "semantic.json").exists()
    callers = [name for name, mod in (("quality", quality), ("diagnosis", diagnosis), ("sql_advisor", sql_advisor)) if "install_semantic" in inspect.getsource(mod)]
    assert callers == []
    source = inspect.getsource(semantic_assistant)
    assert source.count("install_semantic(") == 1 and "def approve" in source


@pytest.mark.parametrize(
    "mutate,code",
    [
        (lambda t: t.replace("description: Customer orders", "description: \"{{ ''.__class__.__mro__ }}\""), "template_rejected"),
        (lambda t: t.replace("description: Customer orders", "description: \"{% for x in y %}x{% endfor %}\""), "template_rejected"),
        (lambda t: t.replace("{{ Dimension('order__status') }}", "{{ Entity('order') }}"), "template_rejected"),
        (lambda t: t.replace("agg: sum\n      expr: amount_cents", "agg: sum\n      agg: sum\n      expr: amount_cents", 1), "duplicate_key"),
        (lambda t: t.replace("name: orders\n", "name: orders\n  x: &a 1\n  y: *a\n", 1), "alias_rejected"),
        (lambda t: t.replace("expr: amount_cents", "expr: .inf", 1), "non_finite_value"),
        (lambda t: t.replace("description: Customer orders", "description: !!python/object/apply:os.system ['id']"), "template_rejected"),
        (lambda t: t.replace("description: Customer orders", "description: !custom tag"), "config_invalid"),
        (lambda t: "", "config_empty"),
        (lambda t: t + "#" + "x" * 70000, "config_too_large"),
        (lambda t: t.replace("name: orders\n", "name: orders\n  model: ref('orders')\n", 1), "metricflow_parse"),
        (lambda t: t.replace("name: refund_total", "name: completed_revenue", 1), "metricflow_parse"),  # a duplicate metric name is refused by MetricFlow itself
        (lambda t: t.replace("measure: refund_amount", "measure: ghost", 1), "metricflow_validation"),
    ],
)
def test_hostile_or_invalid_configuration_is_refused_before_a_draft_exists(fixed, mutate, code):
    session = fixed.session()
    with pytest.raises(AppError) as err:
        sa.from_metricflow(session, mutate(mf_text(fixed)), semantic_id="x")
    assert err.value.code == code
    assert not (fixed.workspace / "pro" / "drafts").exists()


@pytest.mark.parametrize(
    "replacement,element",
    [
        (("agg: sum\n      expr: refund_cents", "agg: count\n      expr: refund_cents"), "measure:refunds.refund_amount"),
        (("agg: sum\n      expr: refund_cents", "agg: average\n      expr: refund_cents"), "measure:refunds.refund_amount"),
        (("agg: sum\n      expr: refund_cents", "agg: sum\n      expr: refund_cents * 2"), "measure:refunds.refund_amount"),
        (("agg: sum\n      expr: amount_cents", "agg: sum\n      expr: order_date"), "measure:orders.order_amount"),
        (("alias: orders\n", "alias: internal_notes\n"), "semantic_model:orders"),
        (("type: simple\n  type_params:\n    measure: refund_amount", "type: ratio\n  type_params:\n    numerator: refund_amount\n    denominator: refund_amount"), "metric:refund_total"),
        (("{{ Dimension('order__status') }} = 'completed'", "{{ Dimension('order__status') }} IN ('completed')"), "metric:completed_revenue"),
    ],
)
def test_unsupported_elements_are_listed_as_rejected_and_never_mapped(fixed, replacement, element):
    old, new = replacement
    text = mf_text(fixed)
    assert old in text
    try:
        draft = sa.from_metricflow(fixed.session(), text.replace(old, new, 1), semantic_id="x")
    except AppError as err:  # MetricFlow itself may refuse the configuration; that is also a refusal
        assert err.code in ("metricflow_parse", "metricflow_validation", "template_rejected")
        return
    assert element in {item["element"] for item in draft["rejected"]}
    mapped = json.dumps(draft["document"])
    assert "internal_notes" not in mapped and "refund_cents * 2" not in mapped


def test_unconfirmed_untrusted_inputs_never_become_semantics_through_the_kernel_validator(fixed):
    session = fixed.session()
    scope = load_scope(session)
    for mutate, code in (
        (lambda d: d.update(proposal_id="p1"), "candidate_not_confirmed"),
        (lambda d: d["metrics"][0].update(definition="select 1 from main.orders"), "raw_sql"),
        (lambda d: d["metrics"][0].update(status="candidate"), "invalid_status"),
        (lambda d: d["entities"][0].update(asset_id="main.internal_notes"), "unauthorized_asset"),
    ):
        document = json.loads(json.dumps(sa.from_metricflow(session, mf_text(fixed), semantic_id="x", store=False)["document"]))
        mutate(document)
        from mini_data_agent.semantic_model import seal_semantic_document

        with pytest.raises(SemanticError) as err:
            validate_model(seal_semantic_document(document), scope)
        assert err.value.code == code


def test_trusted_bi_refuses_unsafe_data_after_a_valid_approval(raw):
    _draft, names = approve_source_and_native(raw)
    session = raw.session()
    revenue = bi.compute_metric(session, "completed_revenue", "1")
    assert revenue.status == "needs_verification" and revenue.certified is False and revenue.value is None
    failed = {v["rule_id"] for v in (revenue.result or {}).get("rule_verdicts", []) if v["status"] != "pass"}
    assert "duplicate_base_key" in failed
    net = bi.compute_metric(session, names["native_metric"], "1")
    assert net.certified is False and net.value is None
    failed = {v["rule_id"] for v in (net.result or {}).get("rule_verdicts", []) if v["status"] != "pass"}
    assert {"duplicate_base_key", "orphan_child"} <= failed


def test_unknown_or_stale_definitions_have_no_value(fixed):
    approve_mf(fixed)
    session = fixed.session()
    for metric, version in (("nope", "1"), ("completed_revenue", "9")):
        out = bi.compute_metric(session, metric, version)
        assert out.status == "needs_verification" and out.certified is False and out.value is None


def test_import_text_is_pure_and_reports_the_support_matrix(fixed):
    result = import_text(mf_text(fixed), load_scope(fixed.session()), semantic_id="x", version="3")
    assert result["document"]["version"] == "3" and set(result["support_matrix"]) >= {"semantic_model", "measure", "metric", "rejected"}
    assert len(strict_documents(mf_text(fixed))) == 5
    with pytest.raises(ImportRefused):
        strict_documents("a: 1\na: 2\n")


def test_model_hints_become_draft_candidates_only_after_the_same_validation(fixed):
    from mini_data_agent.pro import model as pro_model

    session = fixed.session()
    payload, columns = sa.hint_payload(session)
    assert "internal_notes" not in json.dumps(payload) and all(set(a) == {"asset", "columns"} for a in payload["assets"])  # names and types only
    scripted = [
        {"asset": "main.refunds", "column": "refund_cents", "filter": {"column": "reason", "value": "damaged"}, "label": "Damaged refunds", "rationale": "simulated"},
        {"asset": "main.refunds", "column": "reason", "filter": None},  # not an integer column: dropped by the draft builder
        {"asset": "main.internal_notes", "column": "note", "filter": None},  # not in scope: dropped by the validator
        {"asset": "main.refunds", "column": "refund_cents", "filter": {"column": "reason", "value": "x' OR '1'='1"}},  # unsafe literal: dropped
    ]
    hints = pro_model.request("semantic_hints", payload, pro_model.validate_metric_hints(columns), mode="scripted", scripted=scripted)
    assert hints.model_calls == 0 and len(hints.items) == 2 and hints.dropped == 2
    draft = sa.propose(session, "refund amounts", hints=hints)
    ids = {m["metric_id"] for m in draft["document"]["metrics"]}
    assert "refunds_refund_cents__damaged_total" in ids and draft["kernel_validation"]["valid"] is True and draft["approved"] is False
    assert any(p["kind"] == "model_hint" and p["outcome"] == "dropped" for p in draft["proposals"]) and draft["model"]["label"].startswith("scripted")
    sa.approve(session, draft["draft_id"], draft_hash=draft["draft_hash"], version="1")
    value = bi.compute_metric(fixed.session(), "refunds_refund_cents__damaged_total", "1")
    assert value.certified and value.value == sum(int(r["refund_cents"]) for r in fixed.csv("refunds") if r["reason"] == "damaged")
