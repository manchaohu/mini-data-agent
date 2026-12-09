"""Operator-shaped helpers for P3 tests.

The semantic document is built here, not inside the runtime. Expected totals
are not stored in it.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from mini_data_agent.commerce_fixture import SCOPE_ID, create_commerce_fixture
from mini_data_agent.contracts import Budget, Task, canonical_dumps
from mini_data_agent.fixtures import load_sealed_workspace
from mini_data_agent.semantic_model import seal_semantic_document
from mini_data_agent.session import TaskSession


def commerce_document(
    scope_id: str = SCOPE_ID,
    *,
    paid_state: str = "paid",
    settled_state: str = "settled",
    sale_asset: str = "main.sale_lines",
    refund_asset: str = "main.refund_events",
    sale_key: str = "line_id",
    refund_key: str = "refund_id",
    refund_fk: str = "line_id",
    gross_unit: str = "cents",
    refund_unit: str = "cents",
) -> dict[str, Any]:
    document = {
        "schema_version": "p3.semantic.1",
        "semantic_id": "commerce",
        "version": "1",
        "scope_id": scope_id,
        "entities": [
            {
                "entity_id": "sale_line",
                "label": "Sale line",
                "asset_id": sale_asset,
                "grain": "one sale line",
                "key_columns": [sale_key],
                "status": "confirmed",
                "evidence_refs": [],
            },
            {
                "entity_id": "refund_event",
                "label": "Refund event",
                "asset_id": refund_asset,
                "grain": "one refund event",
                "key_columns": [refund_key],
                "status": "confirmed",
                "evidence_refs": [],
            },
        ],
        "relationships": [
            {
                "relationship_id": "sale_refunds",
                "left_entity": "sale_line",
                "right_entity": "refund_event",
                "left_key": sale_key,
                "right_key": refund_fk,
                "cardinality": "one_to_many",
                "null_policy": "reject",
                "orphan_policy": "reject",
                "status": "confirmed",
                "evidence_refs": [],
            }
        ],
        "measures": [
            {
                "measure_id": "gross_paid",
                "entity_id": "sale_line",
                "column": "amount_cents",
                "unit": gross_unit,
                "aggregation": "sum",
                "null_policy": "reject",
                "filters": [{"column": "state", "op": "eq", "value": paid_state}],
                "status": "confirmed",
            },
            {
                "measure_id": "settled_refund",
                "entity_id": "refund_event",
                "column": "refund_cents",
                "unit": refund_unit,
                "aggregation": "sum",
                "null_policy": "reject",
                "filters": [{"column": "state", "op": "eq", "value": settled_state}],
                "status": "confirmed",
            },
        ],
        "metrics": [
            {
                "metric_id": "gross_paid_sales",
                "version": "1",
                "label": "Gross paid sales",
                "definition": "Sum of eligible sale line amounts in minor units.",
                "base_entity": "sale_line",
                "measure_refs": ["gross_paid"],
                "operation": "sum",
                "time_scope": "snapshot",
                "status": "confirmed",
                "provenance": {"authority": "operator"},
            },
            {
                "metric_id": "settled_refund",
                "version": "1",
                "label": "Settled refund",
                "definition": "Sum of settled refunds linked to eligible sale lines.",
                "base_entity": "sale_line",
                "measure_refs": ["gross_paid", "settled_refund"],
                "operation": "sum",
                "relationship_ref": "sale_refunds",
                "time_scope": "snapshot",
                "status": "confirmed",
                "provenance": {"authority": "operator"},
            },
            {
                "metric_id": "net_paid_sales",
                "version": "1",
                "label": "Net paid sales",
                "definition": "Eligible sale amounts minus settled refunds on those lines.",
                "base_entity": "sale_line",
                "measure_refs": ["gross_paid", "settled_refund"],
                "operation": "difference",
                "relationship_ref": "sale_refunds",
                "time_scope": "snapshot",
                "status": "confirmed",
                "provenance": {"authority": "operator"},
            },
        ],
        "provenance": {"authority": "operator"},
    }
    return seal_semantic_document(document)


def write_config(workspace: Path, document: dict[str, Any], name: str = "semantic.json") -> Path:
    path = workspace / name
    path.write_text(canonical_dumps(document) + "\n", encoding="utf-8")
    return path


def commerce_workspace(
    tmp_path: Path,
    dataset: str = "commerce",
    *,
    document: dict[str, Any] | None = None,
    config_name: str = "semantic.json",
) -> Path:
    workspace = tmp_path / dataset
    create_commerce_fixture(workspace, dataset)
    if document is not None:
        write_config(workspace, document, config_name)
    return workspace


def metric_acceptance(metric_id: str = "net_paid_sales", version: str = "1") -> dict[str, Any]:
    return {
        "kind": "metric",
        "metric_id": metric_id,
        "version": version,
        "require_grounded_claim": True,
    }


def open_session(workspace: Path, acceptance: dict[str, Any], task_id: str = "task-p3") -> TaskSession:
    _database, manifest, _policy = load_sealed_workspace(workspace)
    task = Task.from_dict(
        {
            "task_id": task_id,
            "goal": "Run a P3 semantic task.",
            "scope_id": manifest["scope_id"],
            "budget": Budget(8, 100, 100_000, 5_000, 8).to_dict(),
            "acceptance": acceptance,
            "constraints": {},
        }
    )
    return TaskSession.open(workspace, task, run_mode="scripted")


def bound_session(workspace: Path, acceptance: dict[str, Any], config_name: str = "semantic.json") -> TaskSession:
    _database, manifest, _policy = load_sealed_workspace(workspace)
    task = Task.from_dict(
        {
            "task_id": "task-p3",
            "goal": "Compute the named confirmed metric.",
            "scope_id": manifest["scope_id"],
            "budget": Budget(8, 100, 100_000, 5_000, 8).to_dict(),
            "acceptance": acceptance,
            "constraints": {},
        }
    )
    session = open_session(workspace, acceptance, task.task_id)
    from mini_data_agent.semantic_model import bind_workspace_config

    model, binding, path, digest = bind_workspace_config(
        workspace, config_name, session.scope, session.context.snapshot_id
    )
    session.context.semantic_model = model
    session.context.semantic_binding = binding
    session.context.semantic_config_path = path
    session.context.semantic_config_digest = digest
    return session


def dispatch(session: TaskSession, tool_name: str, arguments: dict[str, Any], call_id: str = "c-0001"):
    return session.gateway.dispatch(
        session.context,
        {
            "call_id": call_id,
            "task_id": session.task.task_id,
            "tool_name": tool_name,
            "arguments": arguments,
        },
    )
