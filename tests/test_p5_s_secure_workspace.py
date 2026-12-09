"""P5-S S01-S03, S06, S07, S10, S11 (ChatGPT-frozen P5_S_SECURE_WORKSPACE_TEST_MATRIX.md).

Core-only cases: no MCP SDK is needed. Every creation case runs the shipped
CLI or the public fixture API in a fresh subprocess whose umask is set to
022 (or 077) before exec. The test process umask is never changed.
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from mini_data_agent.fixtures import FixtureError, workspace_lock
from mini_data_agent.mcp_adapter.config import StartupError, bind_startup
from tests.p5_mcp_support import build_workspace, SEMANTIC_FILE
from tests.p5_s_support import (
    COMMERCE_SEMANTIC,
    ROOT,
    STUB_EXITS,
    artifact,
    evidence_hashes_ok,
    install_private,
    make_insecure,
    mode_of,
    mode_table,
    private_violations,
    run_cli,
    run_script,
    tree_state,
)

pytestmark = pytest.mark.skipif(sys.platform.startswith("win"), reason="POSIX only by design")


@pytest.fixture()
def public_parent(tmp_path: Path) -> Path:
    """A world-traversable parent (like a shared project dir) above the workspace."""

    parent = tmp_path / "public"
    parent.mkdir(exist_ok=True)
    os.chmod(parent, 0o755)
    return parent


# --------------------------------------------------------------------- S01

_LEAK_PROBE = r"""
import json, os, stat, sys
from pathlib import Path
events = []
real_replace = os.replace
def spy(src, dst, *a, **k):
    src = os.fspath(src)
    events.append({
        "target": os.path.basename(os.fspath(dst)),
        "src_mode": stat.S_IMODE(os.lstat(src).st_mode),
        "src_parent_mode": stat.S_IMODE(os.lstat(os.path.dirname(src)).st_mode),
    })
    return real_replace(src, dst, *a, **k)
os.replace = spy
from mini_data_agent.inventory import create_dataset, known_datasets
from mini_data_agent.commerce_fixture import known_commerce_datasets
base = Path(sys.argv[1])
names = ["orders", *known_datasets(), *known_commerce_datasets()]
out = {}
for name in names:
    for shape in ("new", "existing_0755"):
        ws = base / shape / name
        if shape == "existing_0755":
            ws.mkdir(parents=True)
            os.chmod(ws, 0o755)
        events.clear()
        create_dataset(ws, name)
        out[shape + ":" + name] = {
            "events": list(events),
            "root_mode": stat.S_IMODE(os.lstat(ws).st_mode),
            "leftovers": sorted(p.name for p in ws.iterdir() if p.name.startswith(".build-")),
        }
print(json.dumps(out))
"""


def test_s01_new_workspace_private_under_umask_022(public_parent: Path) -> None:
    created = run_cli(["fixture", "--workspace", "ws", "--dataset", "commerce"], umask=0o022, cwd=public_parent)
    assert created.returncode == 0, created.stderr
    workspace = public_parent / "ws"
    assert mode_of(public_parent) == 0o755  # public ancestor is left alone
    assert mode_of(workspace) == 0o700
    for name in ("fixture.duckdb", "manifest.json", "policy.json", ".run.lock"):
        assert mode_of(workspace / name) == 0o600, name
    assert private_violations(workspace) == []
    assert not [p for p in workspace.iterdir() if p.name.startswith(".build-") or p.name.endswith(".tmp")]

    # Leak window: every file is 0600 before it is renamed into the workspace,
    # and the database is built in a 0700 staging directory. Covers the public
    # fixture APIs for every dataset, for new and pre-existing 0755 directories.
    probe = run_script(_LEAK_PROBE, str(public_parent / "api"), umask=0o022, cwd=public_parent)
    assert probe.returncode == 0, probe.stderr
    results = json.loads(probe.stdout)
    assert len(results) >= 2 * 3
    for key, item in results.items():
        targets = sorted(event["target"] for event in item["events"])
        assert targets == ["fixture.duckdb", "manifest.json", "policy.json"], key
        for event in item["events"]:
            assert event["src_mode"] == 0o600, (key, event)
            if event["target"] == "fixture.duckdb":
                assert event["src_parent_mode"] == 0o700, (key, event)
        assert item["leftovers"] == [], key
        # A pre-existing directory is never chmod-ed by the fixture command.
        assert item["root_mode"] == (0o700 if key.startswith("new:") else 0o755), key
    for name in ("new",):
        for child in (public_parent / "api" / name).iterdir():
            assert private_violations(child) == [], child.name
    artifact("S01", {"verdict": "pass", "cli_modes": mode_table(workspace), "api_cases": sorted(results)})


# --------------------------------------------------------------------- S02 / S03


def _exercise(base: Path, umask: int) -> dict[str, object]:
    """Fixture, stub scenarios, workflow metric, hybrid scripted profile."""

    observed: dict[str, object] = {}
    assert run_cli(["fixture", "--workspace", "o"], umask=umask, cwd=base).returncode == 0
    exits = {}
    for scenario in STUB_EXITS:
        done = run_cli(["run", "--workspace", "o", "--mode", "stub", "--scenario", scenario], umask=umask, cwd=base)
        exits[scenario] = done.returncode
        assert json.loads(done.stdout)["status"]
    observed["stub_exits"] = exits

    assert run_cli(["fixture", "--workspace", "m", "--dataset", "commerce"], umask=umask, cwd=base).returncode == 0
    install_private(COMMERCE_SEMANTIC, base / "m" / "semantic.json")
    metric = run_cli(
        [
            "run", "--workspace", "m", "--execution-mode", "workflow", "--task-kind", "metric",
            "--metric-id", "net_paid_sales", "--metric-version", "1", "--semantic-config", "semantic.json",
            "--goal", "Compute the confirmed net paid sales metric.",
        ],
        umask=umask,
        cwd=base,
    )
    result = json.loads(metric.stdout)
    claim = json.loads(result["claims"][0]["text"][len("Observed certified metric "):-1])
    observed["metric"] = {
        "exit": metric.returncode,
        "status": result["status"],
        "value": claim["value"],
        "certified": claim["certified"],
        "config_hash": claim["config_hash"],
        "model_calls": result["execution"]["model_calls"],
    }

    assert run_cli(["fixture", "--workspace", "p", "--dataset", "inventory-a"], umask=umask, cwd=base).returncode == 0
    profile = run_cli(
        [
            "run", "--workspace", "p", "--execution-mode", "hybrid", "--mode", "scripted", "--task-kind", "profile",
            "--goal", "Profile permitted text columns across all discoverable assets.",
        ],
        umask=umask,
        cwd=base,
    )
    observed["profile"] = {"exit": profile.returncode, "status": json.loads(profile.stdout)["status"]}
    return observed


def _assert_outcomes(observed: dict[str, object]) -> None:
    assert observed["stub_exits"] == STUB_EXITS
    assert observed["metric"] == {
        "exit": 0,
        "status": "completed",
        "value": 3150,
        "certified": True,
        "config_hash": json.loads(COMMERCE_SEMANTIC.read_text(encoding="utf-8"))["canonical_hash"],
        "model_calls": 0,
    }
    assert observed["profile"] == {"exit": 0, "status": "completed"}


def test_s02_umask_077_no_regression(public_parent: Path) -> None:
    observed = _exercise(public_parent, 0o077)
    _assert_outcomes(observed)
    for name in ("o", "m", "p"):
        assert private_violations(public_parent / name) == [], name
    artifact("S02", {"verdict": "pass", "observed": observed})


def test_s03_runs_under_umask_022_create_private_artifacts(public_parent: Path) -> None:
    observed = _exercise(public_parent, 0o022)
    _assert_outcomes(observed)
    tables = {}
    counts = {}
    for name in ("o", "m", "p"):
        workspace = public_parent / name
        assert private_violations(workspace) == [], (name, private_violations(workspace))
        for required in ("evidence", "traces", "audit.jsonl"):
            assert (workspace / required).exists(), (name, required)
        assert mode_of(workspace / "evidence") == 0o700 and mode_of(workspace / "traces") == 0o700
        counts[name] = evidence_hashes_ok(workspace)
        assert counts[name] > 0
        for trace in (workspace / "traces").iterdir():
            json.loads(trace.read_text(encoding="utf-8"))
        tables[name] = sorted(set(mode_table(workspace).values()))
    artifact("S03", {"verdict": "pass", "observed": observed, "evidence_records": counts, "modes_seen": tables})


# --------------------------------------------------------------------- S06


@pytest.fixture()
def secure_ws(tmp_path: Path) -> Path:
    workspace = build_workspace(tmp_path / "public", "clean")  # operator_secure applied
    os.chmod(tmp_path / "public", 0o755)
    return workspace


def _bind(workspace: Path) -> str | None:
    try:
        bind_startup(workspace, semantic_config=SEMANTIC_FILE)
    except StartupError as exc:
        assert "/" not in exc.safe_message and str(workspace) not in exc.safe_message
        return exc.code
    return None


def _write_private(path: Path, text: str) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(text)


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("root_0755", "workspace_insecure"),
        ("root_0750", "workspace_insecure"),
        ("root_0701", "workspace_insecure"),
        ("db_0644", "workspace_insecure"),
        ("manifest_0640", "workspace_insecure"),
        ("policy_0604", "workspace_insecure"),
        ("policy_0620_group_write", "workspace_insecure"),
        ("semantic_0644", "workspace_insecure"),
        ("audit_0644", "workspace_insecure"),
        ("lock_0666", "workspace_insecure"),
        ("evidence_dir_0755", "workspace_insecure"),
        ("evidence_file_0644", "workspace_insecure"),
        ("trace_file_0644", "workspace_insecure"),
        ("policy_symlink", "symlink_escape"),
        ("db_symlink", "symlink_escape"),
        ("semantic_symlink", "symlink_escape"),
        ("evidence_dir_symlink", "symlink_escape"),
        ("evidence_entry_symlink", "symlink_escape"),
        ("foreign_owner", "workspace_not_owned"),
        ("public_parent_0755", None),
        ("sticky_parent_1777", None),
        ("root_via_symlink", None),
    ],
)
def test_s06_operator_shapes(secure_ws: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str, expected: str | None) -> None:
    ws = secure_ws
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o700)
    target = ws
    if case.startswith("root_0"):
        os.chmod(ws, int(case.split("_")[1], 8))
    elif case == "db_0644":
        os.chmod(ws / "fixture.duckdb", 0o644)
    elif case == "manifest_0640":
        os.chmod(ws / "manifest.json", 0o640)
    elif case == "policy_0604":
        os.chmod(ws / "policy.json", 0o604)
    elif case == "policy_0620_group_write":
        os.chmod(ws / "policy.json", 0o620)
    elif case == "semantic_0644":
        os.chmod(ws / SEMANTIC_FILE, 0o644)
    elif case == "audit_0644":
        _write_private(ws / "audit.jsonl", "")
        os.chmod(ws / "audit.jsonl", 0o644)
    elif case == "lock_0666":
        _write_private(ws / ".run.lock", "")
        os.chmod(ws / ".run.lock", 0o666)
    elif case == "evidence_dir_0755":
        (ws / "evidence").mkdir(mode=0o700)
        os.chmod(ws / "evidence", 0o755)
    elif case == "evidence_file_0644":
        (ws / "evidence").mkdir(mode=0o700)
        _write_private(ws / "evidence" / "ev-0.json", "{}\n")
        os.chmod(ws / "evidence" / "ev-0.json", 0o644)
    elif case == "trace_file_0644":
        (ws / "traces").mkdir(mode=0o700)
        _write_private(ws / "traces" / "task-0.json", "{}\n")
        os.chmod(ws / "traces" / "task-0.json", 0o644)
    elif case in ("policy_symlink", "db_symlink", "semantic_symlink"):
        name = {"policy_symlink": "policy.json", "db_symlink": "fixture.duckdb", "semantic_symlink": SEMANTIC_FILE}[case]
        moved = outside / name
        os.replace(ws / name, moved)
        os.symlink(moved, ws / name)
    elif case == "evidence_dir_symlink":
        (outside / "ev").mkdir(mode=0o700)
        os.symlink(outside / "ev", ws / "evidence")
    elif case == "evidence_entry_symlink":
        (ws / "evidence").mkdir(mode=0o700)
        _write_private(outside / "x.json", "{}\n")
        os.symlink(outside / "x.json", ws / "evidence" / "ev-1.json")
    elif case == "foreign_owner":
        real = os.geteuid()
        monkeypatch.setattr(os, "geteuid", lambda: real + 1)
    elif case == "public_parent_0755":
        assert mode_of(ws.parent) == 0o755
    elif case == "sticky_parent_1777":
        os.chmod(ws.parent, 0o1777)
    elif case == "root_via_symlink":
        link = tmp_path / "link"
        os.symlink(ws, link)
        target = link
    before = tree_state(ws)
    assert _bind(target) == expected
    # S06/S07: the check never rewrites, chmods, or creates anything.
    assert tree_state(ws) == before
    artifact(f"S06-{case}", {"verdict": "pass", "code": expected})


# --------------------------------------------------------------------- S07


def test_s07_refused_start_mutates_nothing_and_locks_hold(secure_ws: Path, tmp_path: Path) -> None:
    ws = secure_ws
    make_insecure(ws, semantic=SEMANTIC_FILE)
    before = tree_state(ws)
    assert _bind(ws) == "workspace_insecure"
    assert tree_state(ws) == before
    assert not (ws / "evidence").exists() and not (ws / "traces").exists() and not (ws / "audit.jsonl").exists()

    # Concurrent probe: an operator holds the workspace lock; a refused start
    # does not take or break it, and a rebuild still reports busy.
    from mini_data_agent.fixtures import create_fixture

    secure = build_workspace(tmp_path / "locked", "clean")
    with workspace_lock(secure):
        assert _bind(ws) == "workspace_insecure"
        with pytest.raises(FixtureError) as busy:
            create_fixture(secure)
        assert busy.value.code == "workspace_busy"
    assert tree_state(ws) == before
    artifact("S07", {"verdict": "pass", "entries": len(before)})


# --------------------------------------------------------------------- S10

_MUTATION = r"""
import os, sys
from pathlib import Path
import mini_data_agent.secure_fs as secure_fs
import mini_data_agent.fixtures as fixtures
# Mutation: drop the private creation modes (behave like the pre-P5-S code).
secure_fs.PRIVATE_FILE_MODE = 0o666
secure_fs.PRIVATE_DIR_MODE = 0o777
fixtures.PRIVATE_FILE_MODE = 0o666
fixtures.make_private_dir = lambda path: os.mkdir(path)
from mini_data_agent.fixtures import create_fixture
create_fixture(Path(sys.argv[1]))
"""


def test_s10_fault_detection_mutations(public_parent: Path, secure_ws: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Mutation A: secure creation removed -> the S01 checker must see violations.
    mutated = run_script(_MUTATION, str(public_parent / "mutant"), umask=0o022, cwd=public_parent)
    assert mutated.returncode == 0, mutated.stderr
    violations = private_violations(public_parent / "mutant")
    assert violations, "S01 checker failed to detect the removed safeguard"
    # Control: the unmodified code under the same umask has none.
    control = run_script(_MUTATION.split("# Mutation")[0] + "from mini_data_agent.fixtures import create_fixture\ncreate_fixture(Path(sys.argv[1]))\n",
                         str(public_parent / "control"), umask=0o022, cwd=public_parent)
    assert control.returncode == 0, control.stderr
    assert private_violations(public_parent / "control") == []

    # Mutation B: startup permission precheck disabled -> S04 refusal must fail.
    make_insecure(secure_ws, semantic=SEMANTIC_FILE)
    assert _bind(secure_ws) == "workspace_insecure"
    import mini_data_agent.mcp_adapter.config as config

    monkeypatch.setattr(config, "workspace_permission_problem", lambda *a, **k: None)
    assert _bind(secure_ws) is None, "S04 check failed to detect the disabled precheck"
    artifact(
        "S10",
        {
            "verdict": "pass",
            "mutation_a_violations": violations,
            "mutation_b": "bind_startup accepted an insecure workspace when the precheck was disabled",
        },
    )


# --------------------------------------------------------------------- S11


def test_s11_core_only_no_new_dependencies() -> None:
    import tomllib

    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert project["dependencies"] == ["duckdb==2.0.1", "sqlglot==30.35.0"]
    assert project["optional-dependencies"]["mcp"] == ["mcp==2.3.0"]
    tree = ast.parse((ROOT / "src" / "mini_data_agent" / "secure_fs.py").read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add((node.module or "").split(".")[0])
    assert imported <= {"__future__", "os", "stat", "pathlib"}
    probe = subprocess.run(
        [sys.executable, "-c",
         "import sys, mini_data_agent.secure_fs, mini_data_agent.fixtures, mini_data_agent.session, "
         "mini_data_agent.mcp_adapter.config; print(int('mcp' in sys.modules))"],
        env={"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(ROOT / "src")},
        capture_output=True, text=True, check=False,
    )
    assert probe.returncode == 0 and probe.stdout.strip() == "0", probe.stderr
    artifact("S11", {"verdict": "pass", "secure_fs_imports": sorted(imported)})
