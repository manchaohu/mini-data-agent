import os
from pathlib import Path

import duckdb

from mini_data_agent.contracts import sha256_file
from mini_data_agent.fixtures import (
    NOTE_ROWS,
    ORDER_ROWS,
    FixtureError,
    create_fixture,
    load_sealed_workspace,
    paid_amount_cents,
    workspace_file,
)

SPEC_ORDERS = (
    (1, 1000, "paid"),
    (2, 2500, "paid"),
    (3, 900, "cancelled"),
)


def test_fixture_matches_spec_and_independent_oracle(tmp_path: Path):
    workspace = tmp_path / "workspace"
    manifest = create_fixture(workspace)
    assert [(row["order_id"], row["amount_cents"], row["status"]) for row in ORDER_ROWS] == list(
        SPEC_ORDERS
    )
    expected = sum(amount for _order_id, amount, status in SPEC_ORDERS if status == "paid")
    assert expected == 3500
    assert paid_amount_cents(manifest) == expected
    database, loaded, _policy = load_sealed_workspace(workspace)
    assert loaded["snapshot_sha256"] == sha256_file(database)
    assert loaded["snapshot_id"] == f"snap-{loaded['snapshot_sha256']}"
    connection = duckdb.connect(str(database), read_only=True)
    try:
        rows = connection.execute(
            "SELECT order_id, amount_cents, status FROM orders ORDER BY order_id"
        ).fetchall()
    finally:
        connection.close()
    assert rows == list(SPEC_ORDERS)


def test_fixture_logical_contents_are_reproducible(tmp_path: Path):
    first = create_fixture(tmp_path / "one")
    second = create_fixture(tmp_path / "two")
    assert first["logical_rows"] == second["logical_rows"]
    assert first["logical_rows"]["orders"] == [dict(row) for row in ORDER_ROWS]
    assert first["logical_rows"]["internal_notes"] == [
        {"note_id": row["note_id"]} for row in NOTE_ROWS
    ]
    assert first["unauthorized_assets"] == ["internal_notes"]
    left, left_manifest, _policy = load_sealed_workspace(tmp_path / "one")
    right, right_manifest, _policy = load_sealed_workspace(tmp_path / "two")
    assert left_manifest["snapshot_sha256"] == sha256_file(left)
    assert right_manifest["snapshot_sha256"] == sha256_file(right)


def test_tampered_database_fails_snapshot_check(tmp_path: Path):
    workspace = tmp_path / "workspace"
    create_fixture(workspace)
    database = workspace / "fixture.duckdb"
    data = bytearray(database.read_bytes())
    data[-1] ^= 0xFF
    database.write_bytes(data)
    try:
        load_sealed_workspace(workspace)
    except FixtureError as exc:
        assert exc.code == "snapshot_mismatch"
    else:
        raise AssertionError("tampered snapshot was accepted")


def test_symlink_database_is_rejected(tmp_path: Path):
    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside.duckdb"
    outside.write_bytes(b"not a database")
    workspace.mkdir()
    (workspace / "fixture.duckdb").symlink_to(outside)
    try:
        create_fixture(workspace)
    except FixtureError as exc:
        assert exc.code == "symlink_escape"
    else:
        raise AssertionError("symlink database was accepted")
    assert not outside.read_bytes().startswith(b"not") or outside.read_bytes() == b"not a database"


def test_workspace_file_rejects_escape(tmp_path: Path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    try:
        workspace_file(workspace, "../outside.txt")
    except FixtureError as exc:
        assert exc.code == "path_escape"
    else:
        raise AssertionError("path escape was accepted")
