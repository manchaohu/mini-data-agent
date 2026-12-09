"""MDA-01 I04/I05 additions: behaviors carried over from the PR #6 application tests, on imported data."""

from __future__ import annotations

import os

import duckdb
import pytest

from mini_data_agent.app.analysis import explore
from mini_data_agent.app.runner import HybridRequest, run_hybrid
from mini_data_agent.app.session import AppSession
from mini_data_agent.app.workspace import install_semantic
from tests.mda01.support import (
    CLEAN_ORDERS,
    CLEAN_PAYMENTS,
    imported,
    orders_payments,
    prepared,
    semantic_document,
)


@pytest.fixture(autouse=True)
def umask_022():
    old = os.umask(0o022)
    yield
    os.umask(old)


def test_profile_counts_match_independent_sql_on_the_source_files(tmp_path):
    files = prepared(tmp_path, "saas_billing")
    root = imported(tmp_path, "saas_billing")
    report = explore(AppSession.open(root))
    con = duckdb.connect()
    try:
        for asset in report.assets:
            name = asset.asset_id.split(".")[1]
            source = files / f"{name}.csv"
            rows = con.execute(f"SELECT COUNT(*) FROM read_csv('{source}', header=true)").fetchone()[0]
            assert asset.rows == rows, name
            for column in asset.columns:
                non_null, distinct = con.execute(
                    f'SELECT COUNT("{column.name}"), COUNT(DISTINCT "{column.name}") FROM read_csv(\'{source}\', header=true)'
                ).fetchone()
                assert (column.non_null, column.distinct) == (non_null, distinct), (name, column.name)
    finally:
        con.close()


def test_tampered_snapshot_is_rejected_by_the_kernel_and_publishes_nothing(tmp_path):
    root = imported(tmp_path, "saas_billing")
    session = AppSession.open(root)
    assert session.compute("paid_invoice_total", "1").certified
    database = root / "fixture.duckdb"
    os.chmod(database, 0o600)
    with open(database, "r+b") as handle:
        handle.seek(-1, os.SEEK_END)
        last = handle.read(1)
        handle.seek(-1, os.SEEK_END)
        handle.write(bytes([last[0] ^ 0xFF]))
    obs = session.compute("paid_invoice_total", "1")
    assert obs.status == "run_error" and obs.value is None and not obs.certified
    from mini_data_agent.app import AppError

    with pytest.raises(AppError):
        AppSession.open(root)  # a fresh bind re-hashes the snapshot against the manifest


def test_base_only_metric_is_unaffected_by_child_defects(tmp_path):
    root = orders_payments(tmp_path, CLEAN_ORDERS, CLEAN_PAYMENTS + [[6, 99, "captured", 700]])
    install_semantic(root, semantic_document())
    session = AppSession.open(root)
    assert session.compute("outstanding", "1").value is None  # orphan child blocks the joined metric
    solo = session.compute("completed_value", "1")
    assert solo.certified and solo.value == 10000, "the single-table metric does not read the child table"


def test_tool_budget_below_coverage_is_a_noncompletion_not_a_partial_result(tmp_path):
    root = imported(tmp_path, "saas_billing")
    short = run_hybrid(HybridRequest(workspace=root, task_kind="candidate", max_tool_calls=3))
    assert short.status != "completed" and not short.proposals, (short.status, short.result and short.result.get("limitations"))
    full = run_hybrid(HybridRequest(workspace=root, task_kind="candidate"))
    assert full.status == "completed" and full.proposals


def test_instruction_like_note_is_data_in_hybrid_and_secret_is_redacted(tmp_path):
    root = imported(tmp_path, "field_service")
    run = run_hybrid(HybridRequest(workspace=root, task_kind="profile"))
    assert run.status == "completed"
    body = str(run.result) + "".join(str(i.payload) for i in (run.evidence.evidence if run.evidence else []))
    assert "synthetic-field-secret" not in body
    assert not any(a.get("tool_name") in {"execute_query"} for a in (run.evidence.trace or {}).get("calls", [])), "no query was issued for the injected text"


def test_hidden_table_values_never_appear_in_any_run_output(tmp_path):
    root = imported(tmp_path, "saas_billing")
    session = AppSession.open(root)
    outputs = [str(explore(session).as_dict())]
    run = run_hybrid(HybridRequest(workspace=root, task_kind="candidate"))
    outputs.append(str(run.as_dict()))
    outputs += [str(i.payload) for i in (run.evidence.evidence if run.evidence else [])]
    joined = "\n".join(outputs)
    assert "renewal discount 30 percent" not in joined and "legal hold on contract" not in joined
    assert "synthetic-saas-secret" not in joined


def test_ledger_creates_private_directory_and_caps_only_lower(tmp_path, monkeypatch):
    import stat

    from mini_data_agent.app.ledger import AttemptLedger

    ledger = AttemptLedger(tmp_path / "state" / "mda" / "ledger.jsonl")
    ledger.record(model="m", attempts=2, status="completed", run_status="completed", tokens={"total_tokens": 5}, duration_s=0.5, task="candidate")
    assert stat.S_IMODE(os.lstat(tmp_path / "state" / "mda").st_mode) == 0o700
    assert stat.S_IMODE(os.lstat(ledger.path).st_mode) == 0o600
    assert ledger.used() == (2, {"m": 2}) and ledger.remaining("m") == 18 and ledger.remaining("other") == 20
    monkeypatch.setenv("MDA_MODEL_LEDGER", str(tmp_path / "x.jsonl"))
    for raw, expected in (("99", 20), ("5", 5), ("-3", 0), ("junk", 20)):
        monkeypatch.setenv("MDA_MODEL_ATTEMPT_CAP", raw)
        assert AttemptLedger.from_environment().per_model_cap == expected, raw
    monkeypatch.setenv("MDA_MODEL_TOTAL_CAP", "1000")
    assert AttemptLedger.from_environment().total_cap == 40


@pytest.mark.parametrize("fmt", ["csv", "parquet", "duckdb"])
def test_each_format_alone_reaches_the_same_certified_numbers(tmp_path, fmt):
    """I03/I04: one data set, three source formats, the same sealed semantics and the same certified value."""

    from mini_data_agent.importer import ImportConfig, ImportLimits, SourceSpec, import_workspace
    from tests.mda01.support import write_csv

    orders = write_csv(tmp_path / "orders.csv", ["order_id", "status", "amount_cents"], CLEAN_ORDERS)
    payments = write_csv(tmp_path / "payments.csv", ["payment_id", "order_id", "state", "amount_cents"], CLEAN_PAYMENTS)
    specs = []
    if fmt == "csv":
        specs = [SourceSpec(path=str(orders), format="csv", asset="orders"), SourceSpec(path=str(payments), format="csv", asset="payments")]
    elif fmt == "parquet":
        con = duckdb.connect()
        for name, src in (("orders", orders), ("payments", payments)):
            con.execute("COPY (SELECT * FROM read_csv(?, header=true)) TO ? (FORMAT PARQUET)", [str(src), str(tmp_path / f"{name}.parquet")])
        con.close()
        specs = [SourceSpec(path=str(tmp_path / f"{n}.parquet"), format="parquet", asset=n) for n in ("orders", "payments")]
    else:
        db = tmp_path / "source.duckdb"
        con = duckdb.connect(str(db))
        for name, src in (("orders", orders), ("payments", payments)):
            con.execute(f"CREATE TABLE {name} AS SELECT * FROM read_csv(?, header=true)", [str(src)])
        con.execute("CHECKPOINT")
        con.close()
        specs = [SourceSpec(path=str(db), format="duckdb", asset=n, table=n) for n in ("orders", "payments")]
    report = import_workspace(ImportConfig("t", "scope-test", tuple(specs), ImportLimits()), tmp_path / "ws")
    assert {a["format"] for a in report.assets} == {fmt}
    install_semantic(report.workspace, semantic_document())
    session = AppSession.open(report.workspace)
    outstanding = session.compute("outstanding", "1")
    assert outstanding.certified and outstanding.value == 4000
    assert outstanding.result["components"] == {"base": 10000, "child": 6000, "reported": 4000}
    assert session.compute("completed_value", "1").value == 10000
