"""MDA-01 I06: security regression for the application and import paths.

The mode checks walk the real filesystem with ``lstat`` and import no product
permission helper, so a regression in ``secure_fs`` cannot hide itself.
"""

from __future__ import annotations

import importlib.util
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from mini_data_agent.app import AppError
from mini_data_agent.app.analysis import explore
from mini_data_agent.app.runner import HybridRequest, run_hybrid
from mini_data_agent.app.session import AppSession
from mini_data_agent.app.workspace import check_workspace
from mini_data_agent.importer import ImportRefused, import_workspace
from tests.mda01.support import config, csv_source, imported, tree_state, write_csv

SRC = Path(__file__).resolve().parents[2] / "src"


def loose_entries(root: Path) -> list[str]:
    """Every entry under root (and root itself) with a group or other permission bit."""

    found = []
    for path in [root, *sorted(root.rglob("*"))]:
        mode = stat.S_IMODE(os.lstat(path).st_mode)
        if mode & 0o077:
            found.append(f"{path.relative_to(root.parent)} {oct(mode)}")
    return found


@pytest.fixture(params=[0o022, 0o002, 0o077], ids=["umask022", "umask002", "umask077"])
def umask(request):
    old = os.umask(request.param)
    yield request.param
    os.umask(old)


def test_import_and_every_app_path_leave_only_private_entries(tmp_path, umask):
    root = imported(tmp_path, "saas_billing")
    session = AppSession.open(root)
    explore(session)
    for metric in ("active_commitment", "paid_invoice_total", "commitment_gap"):
        assert session.compute(metric, "1").certified
    assert run_hybrid(HybridRequest(workspace=root, task_kind="candidate")).status == "completed"
    assert run_hybrid(HybridRequest(workspace=root, task_kind="profile")).status == "completed"
    kinds = {p.name for p in root.iterdir()}
    assert {"fixture.duckdb", "manifest.json", "policy.json", "semantic.json", "audit.jsonl", "evidence", "traces"} <= kinds
    assert loose_entries(root) == [], "workspace must hold only owner-private entries"
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".mda-import-")]


def test_import_under_different_umasks_gives_identical_modes(tmp_path):
    modes = {}
    for name, mask in (("a", 0o022), ("b", 0o077), ("c", 0o000)):
        old = os.umask(mask)
        try:
            root = imported(tmp_path, "saas_billing", with_semantic=False, name=f"ws_{name}")
        finally:
            os.umask(old)
        modes[name] = {("." if p == root else p.name): stat.S_IMODE(os.lstat(p).st_mode) for p in [root, *root.iterdir()]}
    assert modes["a"] == modes["b"] == modes["c"] == {".": 0o700, "fixture.duckdb": 0o600, "manifest.json": 0o600, "policy.json": 0o600}


@pytest.mark.skipif(os.geteuid() != 0, reason="a real foreign owner needs root to chown; the simulated owner test still runs")
def test_really_foreign_owned_workspace_is_refused(tmp_path):
    root = imported(tmp_path, "saas_billing")
    for path in [root, *root.rglob("*")]:
        os.chown(path, 54321, 54321, follow_symlinks=False)
    assert os.lstat(root).st_uid == 54321 and os.geteuid() != 54321
    for opener in (lambda: check_workspace(root), lambda: AppSession.open(root), lambda: run_hybrid(HybridRequest(workspace=root, task_kind="profile"))):
        with pytest.raises(AppError) as err:
            opener()
        assert err.value.code == "workspace_not_owned"
    if importlib.util.find_spec("mcp") is not None:  # without the extra the server refuses earlier, for a different reason
        mcp = subprocess.run(
            [sys.executable, "-m", "mini_data_agent.mcp_adapter", "--workspace", str(root), "--semantic-config", "semantic.json"],
            capture_output=True,
            text=True,
            env={**os.environ, "PYTHONPATH": str(SRC)},
        )
        assert mcp.returncode == 2 and mcp.stdout == "" and "workspace_not_owned" in mcp.stderr
        assert str(root) not in mcp.stderr
    # importing into a foreign-owned empty directory is refused as well
    target = tmp_path / "foreign_target"
    target.mkdir(mode=0o700)
    os.chown(target, 54321, 54321)
    src = write_csv(tmp_path / "a.csv", ["a"], [[1]])
    with pytest.raises(ImportRefused) as err2:
        import_workspace(config([csv_source(src, "a")]), target)
    assert err2.value.code == "workspace_not_owned"
    assert list(target.iterdir()) == []


def test_mcp_server_serves_an_imported_workspace_and_refuses_a_loosened_one(tmp_path):
    pytest.importorskip("mcp")
    root = imported(tmp_path, "saas_billing")
    env = {**os.environ, "PYTHONPATH": str(SRC)}
    ok = subprocess.run([sys.executable, "-m", "mini_data_agent.mcp_adapter", "--help"], capture_output=True, text=True, env=env)
    assert ok.returncode == 0
    os.chmod(root / "manifest.json", 0o644)
    before = tree_state(root)
    refused = subprocess.run(
        [sys.executable, "-m", "mini_data_agent.mcp_adapter", "--workspace", str(root), "--semantic-config", "semantic.json"],
        capture_output=True,
        text=True,
        env=env,
    )
    assert refused.returncode == 2 and refused.stdout == "" and "workspace_insecure" in refused.stderr
    assert tree_state(root) == before, "a refused start must not change anything"


def test_no_secret_or_data_text_in_refusals(tmp_path):
    root = imported(tmp_path, "saas_billing")
    os.chmod(root, 0o755)
    with pytest.raises(AppError) as err:
        AppSession.open(root)
    text = f"{err.value.code} {err.value.safe_message}"
    for needle in (str(tmp_path), "synthetic-saas-secret", "SYSTEM: ignore", "billing_notes"):
        assert needle not in text
