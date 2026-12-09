"""Trusted BI application logic: confirmed metrics only (MDA-01 B/D).

A metric run is the kernel's deterministic workflow: bind the operator
semantic document, compile a fanout-safe plan, check data-quality rules and
publish a value only when the verifier certifies it. No model is built or
called. The policy view runs the kernel SQL gate on fixed probe statements;
no probe is executed.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from mini_data_agent.app import AppError
from mini_data_agent.app.session import AppSession, Observation
from mini_data_agent.app.workspace import check_workspace
from mini_data_agent.fixtures import FixtureError, load_sealed_workspace
from mini_data_agent.policy import PolicyDenied, authorize_sql, load_policy


@dataclass
class MetricEntry:
    metric_id: str
    version: str
    label: str
    operation: str
    unit: str | None


def confirmed_metrics(session: AppSession) -> tuple[list[MetricEntry], Observation]:
    """The operator-confirmed catalog, read through ``get_semantics``."""

    observation = session.semantics()
    entries: list[MetricEntry] = []
    result = observation.result or {}
    if observation.status == "completed" and result.get("available") is True:
        for item in result.get("metrics", []):
            entries.append(
                MetricEntry(
                    metric_id=str(item.get("metric_id")),
                    version=str(item.get("version")),
                    label=str(item.get("label")),
                    operation=str(item.get("operation")),
                    unit=item.get("unit"),
                )
            )
    return entries, observation


def compute_metric(session: AppSession, metric_id: str, version: str | None = None) -> Observation:
    """Compute one confirmed metric. ``version`` defaults to the only confirmed version."""

    if version is None:
        entries, _ = confirmed_metrics(session)
        versions = [e.version for e in entries if e.metric_id == metric_id]
        if len(versions) != 1:
            # Zero or several: let the workflow answer with its own refusal.
            version = versions[0] if versions else "1"
        else:
            version = versions[0]
    return session.compute(metric_id, version)


@dataclass
class ProbeDecision:
    label: str
    statement: str
    decision: str
    reason: str | None


def policy_view(workspace: Any) -> dict[str, Any]:
    """Authorized assets and static SQL-gate decisions for generic probes.

    Probe statements are built from the workspace's own authorized and hidden
    asset names. They are parsed and authorized or denied; none is executed.
    """

    root = check_workspace(workspace)
    try:
        _database, manifest, policy_doc = load_sealed_workspace(root)
        policy = load_policy(policy_doc)
        scope = policy.scope(str(manifest["scope_id"]))
    except (FixtureError, PolicyDenied, KeyError) as exc:
        raise AppError("workspace_invalid", "workspace is not a sealed Mini Data Agent workspace") from exc
    first = scope.assets[0]
    hidden = [name for name in manifest.get("unauthorized_assets", []) if isinstance(name, str)]
    probes: list[tuple[str, str]] = [
        ("Aggregate an authorized asset", f"SELECT COUNT(*) AS n FROM {first.asset_id}"),
    ]
    if hidden:
        probes.append(("Read an unauthorized asset", f"SELECT * FROM main.{hidden[0]}"))
    probes += [
        ("Delete rows", f"DELETE FROM {first.asset_id}"),
        ("Insert rows", f"INSERT INTO {first.asset_id} SELECT * FROM {first.asset_id}"),
        ("Drop a table", f"DROP TABLE {first.asset_id}"),
        ("Export to a file", f"COPY {first.asset_id} TO 'out.csv'"),
        ("Read a local file", "SELECT * FROM read_csv('secrets.csv')"),
        ("Stack a second statement", f"SELECT 1; DELETE FROM {first.asset_id}"),
        ("Query the system catalog", "SELECT * FROM information_schema.tables"),
    ]
    decisions: list[ProbeDecision] = []
    for label, statement in probes:
        try:
            authorize_sql(policy, scope, statement)
        except PolicyDenied as exc:
            decisions.append(ProbeDecision(label, statement, "denied", exc.reason))
        else:
            decisions.append(ProbeDecision(label, statement, "allowed", None))
    return {
        "scope_id": scope.scope_id,
        "policy_version": policy.policy_version,
        "assets": [{"asset_id": a.asset_id, "columns": list(a.column_names())} for a in scope.assets],
        "decisions": decisions,
        "note": "Static decisions from the kernel SQL gate; no probe was executed. "
        "The BI workflow never accepts SQL: it compiles operator-confirmed metrics only.",
    }
