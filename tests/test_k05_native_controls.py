from pathlib import Path

import duckdb

from mini_data_agent.fixtures import create_fixture
from mini_data_agent.preflight import native_config


def _failing(connection, sql: str) -> str:
    try:
        connection.execute(sql).fetchall()
    except Exception as exc:
        return type(exc).__name__
    raise AssertionError(f"native connection accepted: {sql}")


def test_native_read_only_and_external_access_block_without_ast(tmp_path: Path):
    workspace = tmp_path / "workspace"
    create_fixture(workspace)
    database = workspace / "fixture.duckdb"
    external = tmp_path / "external.csv"
    external.write_text("a\n1\n", encoding="utf-8")
    other = tmp_path / "other.duckdb"
    writer = duckdb.connect(str(other))
    writer.execute("CREATE TABLE t(i INTEGER)")
    writer.close()
    connection = duckdb.connect(
        str(database),
        read_only=True,
        config=native_config(2000),
    )
    try:
        assert connection.execute(
            "SELECT SUM(amount_cents) FROM orders WHERE status = 'paid'"
        ).fetchall() == [(3500,)]
        assert _failing(connection, "INSERT INTO orders VALUES (4, 1, 'paid')")
        assert _failing(connection, "CREATE TABLE extra(id INTEGER)")
        assert _failing(connection, "UPDATE orders SET status = 'x'")
        assert _failing(connection, "DELETE FROM orders")
        assert _failing(connection, f"COPY (SELECT 1) TO '{(tmp_path / 'out.csv').as_posix()}'")
        assert _failing(connection, f"SELECT * FROM read_csv('{external.as_posix()}')")
        assert _failing(connection, f"SELECT * FROM '{external.as_posix()}'")
        assert _failing(connection, f"ATTACH '{other.as_posix()}' AS otherdb")
        assert _failing(connection, "INSTALL httpfs")
        assert _failing(connection, "LOAD httpfs")
        assert _failing(connection, "SET enable_external_access = true")
        assert connection.execute("SELECT current_setting('enable_external_access')").fetchone()[0] is False
        assert connection.execute("SELECT current_setting('lock_configuration')").fetchone()[0] is True
    finally:
        connection.close()
    assert external.read_text(encoding="utf-8") == "a\n1\n"
