"""P5 MCP matrix MCP-22..MCP-24: baseline, packaging, reproducibility.

These cases build real sdist/wheel artifacts and create clean virtual
environments with ``uv`` (or ``venv``+``pip`` when uv is absent). Package
downloads use the local resolver cache or the network. MCP-24 needs a clean
git tree because it re-runs MCP-01..23 from ``git archive HEAD``.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path
from typing import Any

import pytest

from tests.p5_mcp_support import ROOT, SEMANTIC_FILE, artifact_dir, build_workspace, code_sha, record_case

UV = shutil.which("uv")
COPY_IGNORE = shutil.ignore_patterns(".git", "__pycache__", "*.egg-info", "build", "dist", ".pytest_cache", "*.pyc")
EXIT_SCENARIOS = {
    "paid_total": 0,
    "denied_query": 1,
    "connector_exception": 2,
    "unknown_rule": 3,
    "budget_exhausted": 4,
}


def run(cmd: list[str], *, cwd: Path | None = None, env: dict[str, str] | None = None, timeout: int = 900) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout, check=False)


def ok(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
    done = run(cmd, **kw)
    assert done.returncode == 0, f"{cmd[:4]} failed:\n{done.stdout[-3000:]}\n{done.stderr[-3000:]}"
    return done


def make_venv(path: Path) -> Path:
    if UV:
        ok([UV, "venv", "-q", "-p", sys.executable, str(path)])
    else:
        ok([sys.executable, "-m", "venv", str(path)])
    return path / "bin" / "python"


def install(python: Path, *specs: str) -> None:
    if UV:
        ok([UV, "pip", "install", "-q", "--python", str(python), *specs])
    else:
        ok([str(python), "-m", "pip", "install", "-q", *specs])


def freeze(python: Path) -> list[str]:
    if UV:
        out = ok([UV, "pip", "freeze", "--python", str(python)]).stdout
    else:
        out = ok([str(python), "-m", "pip", "freeze"]).stdout
    return sorted(line for line in out.splitlines() if line and not line.startswith("-e"))


def copy_source(target: Path) -> Path:
    target.mkdir(parents=True)
    for name in ("src", "tests", "examples"):
        shutil.copytree(ROOT / name, target / name, ignore=COPY_IGNORE)
    for name in ("pyproject.toml", "README.md", "requirements.lock"):
        shutil.copy2(ROOT / name, target / name)
    return target


def build(source: Path, out: Path) -> tuple[Path, Path]:
    if UV:
        # Explicit interpreter: no dependency on PATH shims or a managed-Python download.
        ok([UV, "build", "-q", "--python", sys.executable, "--sdist", "--wheel", "--out-dir", str(out), str(source)])
    else:  # pragma: no cover - uv is the documented tool
        ok([sys.executable, "-m", "build", "--sdist", "--wheel", "--outdir", str(out), str(source)])
    wheels = sorted(out.glob("mini_data_agent-*.whl"))
    sdists = sorted(out.glob("mini_data_agent-*.tar.gz"))
    assert len(wheels) == 1 and len(sdists) == 1, list(out.iterdir())
    return sdists[0], wheels[0]


@pytest.fixture(scope="module")
def packaged(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    root = tmp_path_factory.mktemp("p5pkg")
    source = copy_source(root / "source")
    sdist, wheel = build(source, root / "dist")
    core = make_venv(root / "venv-core")
    install(core, str(sdist))
    extra = make_venv(root / "venv-mcp")
    install(extra, f"{wheel}[mcp]")
    return {"root": root, "source": source, "sdist": sdist, "wheel": wheel, "core": core, "mcp": extra}


# ------------------------------------------------------------------ MCP-22


def test_mcp_22_baseline_cli_and_legacy_suite_without_mcp(packaged: dict[str, Any], tmp_path: Path) -> None:
    core: Path = packaged["core"]
    probe = ok(
        [
            str(core),
            "-c",
            "import importlib.util, mini_data_agent, mini_data_agent.cli, mini_data_agent.mcp_adapter.service as s;"
            "print(importlib.util.find_spec('mcp') is None, len(s.TOOLS), mini_data_agent.__file__)",
        ],
        cwd=tmp_path,
    ).stdout.split()
    assert probe[0] == "True" and probe[1] == "6" and "site-packages" in probe[2]
    preflight = ok([str(core), "-m", "mini_data_agent", "preflight"], cwd=tmp_path)
    assert json.loads(preflight.stdout)["duckdb_version"]
    exits: dict[str, int] = {}
    for scenario, expected in EXIT_SCENARIOS.items():
        workspace = tmp_path / f"ws_{scenario}"
        ok([str(core), "-m", "mini_data_agent", "fixture", "--workspace", str(workspace)], cwd=tmp_path)
        done = run([str(core), "-m", "mini_data_agent", "run", "--workspace", str(workspace), "--mode", "stub", "--scenario", scenario], cwd=tmp_path)
        exits[scenario] = done.returncode
        assert done.returncode == expected, (scenario, done.stdout, done.stderr)
        json.loads(done.stdout)
    script = core.parent / "mini-data-agent-mcp"
    refused = run([str(script), "--workspace", str(tmp_path / "ws_paid_total")], cwd=tmp_path)
    assert refused.returncode == 2 and refused.stdout == ""
    assert "optional MCP extra is not installed" in refused.stderr

    install(core, "pytest==9.2.0")
    tree = copy_source(tmp_path / "legacy_tree")
    suite = run(
        [
            str(core), "-m", "pytest", "tests", "-q", "-p", "no:cacheprovider", "-o", "pythonpath=",
            "--ignore=tests/test_p5_mcp_adapter.py", "--ignore=tests/test_p5_mcp_packaging.py",
            # P5-S tests are post-P5 additions, not part of the 314 legacy suite.
            "--ignore=tests/test_p5_s_secure_workspace.py", "--ignore=tests/test_p5_s_mcp_startup.py",
            # MDA-01 tests are post-P5 additions as well.
            "--ignore=tests/mda01",
            # MDA-02 tests are post-P5 additions too; most need the optional [professional] extra.
            "--ignore=tests/mda02",
        ],
        cwd=tree,
        timeout=1800,
    )
    tail = suite.stdout.strip().splitlines()[-1] if suite.stdout.strip() else suite.stderr[-500:]
    assert suite.returncode == 0, suite.stdout[-4000:]
    assert tail.startswith("314 passed"), tail
    record_case(
        "MCP-22",
        "pass",
        cli_exits=exits,
        legacy_suite_without_mcp=tail,
        functional={"exits": exits, "legacy": "314 passed", "mcp_absent": True},
    )


# ------------------------------------------------------------------ MCP-23


def test_mcp_23_packaging_sdist_wheel_extras_entry_point(packaged: dict[str, Any], tmp_path: Path) -> None:
    wheel: Path = packaged["wheel"]
    sdist: Path = packaged["sdist"]
    with zipfile.ZipFile(wheel) as archive:
        names = set(archive.namelist())
        metadata_name = next(n for n in names if n.endswith(".dist-info/METADATA"))
        entry_name = next(n for n in names if n.endswith(".dist-info/entry_points.txt"))
        metadata = archive.read(metadata_name).decode("utf-8")
        entry_points = archive.read(entry_name).decode("utf-8")
    for module in ("__init__", "cli", "config", "service", "server", "__main__"):
        assert f"mini_data_agent/mcp_adapter/{module}.py" in names
    for data in ("bounded_analysis.md", "data_discovery.md", "manifest.json"):
        assert f"mini_data_agent/bundled_skills/{data}" in names
    assert not any(name.startswith("tests/") for name in names)
    assert "Provides-Extra: mcp" in metadata
    assert 'Requires-Dist: mcp==2.3.0; extra == "mcp"' in metadata
    assert "Requires-Dist: duckdb==2.0.1" in metadata and "Requires-Dist: sqlglot==30.35.0" in metadata
    assert "mini-data-agent-mcp = mini_data_agent.mcp_adapter.cli:main" in entry_points
    with tarfile.open(sdist) as archive:
        sdist_names = archive.getnames()
    assert any(name.endswith("src/mini_data_agent/mcp_adapter/server.py") for name in sdist_names)

    core_freeze = freeze(packaged["core"])
    mcp_freeze = freeze(packaged["mcp"])
    assert not any(line.lower().startswith(("mcp==", "mcp-types==")) for line in core_freeze)
    assert "mcp==2.3.0" in mcp_freeze and "mcp-types==2.3.0" in mcp_freeze

    extra: Path = packaged["mcp"]
    workspace = build_workspace(tmp_path, "clean")
    client_script = tmp_path / "client.py"
    client_script.write_text(
        "import json, sys, anyio\n"
        "from mcp import Client, StdioServerParameters\n"
        "async def main():\n"
        "    params = StdioServerParameters(command=sys.argv[1], args=['--workspace', sys.argv[2], '--semantic-config', sys.argv[3]])\n"
        "    async with Client(params) as client:\n"
        "        tools = (await client.list_tools()).tools\n"
        "        result = await client.call_tool('data_agent_compute_metric', {'metric_id': 'net_delivered_freight', 'version': '1'})\n"
        "        s = result.structured_content\n"
        "        print(json.dumps({'protocol': client.protocol_version, 'tools': len(tools), 'status': s['status'], 'value': s['result']['value']}))\n"
        "anyio.run(main)\n",
        encoding="utf-8",
    )
    script = extra.parent / "mini-data-agent-mcp"
    assert script.exists()
    done = ok([str(extra), str(client_script), str(script), str(workspace), SEMANTIC_FILE], cwd=tmp_path)
    observed = json.loads(done.stdout.strip().splitlines()[-1])
    assert observed == {"protocol": "2026-07-28", "tools": 6, "status": "completed", "value": 10150}
    record_case(
        "MCP-23",
        "pass",
        wheel=wheel.name,
        sdist=sdist.name,
        mcp_env_freeze=mcp_freeze,
        core_env_freeze=core_freeze,
        installed_client_run=observed,
        functional={"wheel_contents_ok": True, "extra_pin": "mcp==2.3.0", "installed_run": observed},
    )


# ------------------------------------------------------------------ MCP-24


def test_mcp_24_reproducible_clean_environment_rerun(tmp_path: Path) -> None:
    if os.environ.get("P5_INNER_REPRO") == "1":
        pytest.skip("inner reproduction run does not recurse into MCP-24")
    status = run(["git", "status", "--porcelain"], cwd=ROOT)
    if status.returncode != 0:
        pytest.skip("MCP-24 needs a git checkout to pin the code SHA")
    if status.stdout.strip():
        pytest.skip("MCP-24 needs a committed fixed SHA; the working tree has uncommitted changes")
    sha = code_sha()
    tree = tmp_path / "tree"
    tree.mkdir()
    tar_path = tmp_path / "head.tar"
    subprocess.run(["git", "archive", "--format=tar", "-o", str(tar_path), "HEAD"], cwd=ROOT, check=True)
    with tarfile.open(tar_path) as handle:
        handle.extractall(tree, filter="data")
    _sdist, wheel = build(tree, tmp_path / "dist")
    python = make_venv(tmp_path / "venv-repro")
    install(python, f"{wheel}[mcp]", "pytest==9.2.0")
    inner_artifacts = tmp_path / "artifacts"
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", "/tmp"),
        "LANG": "C.UTF-8",
        "P5_ARTIFACT_DIR": str(inner_artifacts),
        "P5_CODE_SHA": sha,
        "P5_INNER_REPRO": "1",
    }
    junit = tmp_path / "junit.xml"
    done = run(
        [
            str(python), "-m", "pytest", "tests/test_p5_mcp_adapter.py", "tests/test_p5_mcp_packaging.py",
            "-q", "-p", "no:cacheprovider", "-o", "pythonpath=", "-k", "not test_mcp_24", f"--junitxml={junit}",
        ],
        cwd=tree,
        env=env,
        timeout=3000,
    )
    assert done.returncode == 0, done.stdout[-4000:] + done.stderr[-2000:]
    summary = done.stdout.strip().splitlines()[-1]
    assert "failed" not in summary and "error" not in summary and "skipped" not in summary, summary
    cases = [f"MCP-{index:02d}" for index in range(1, 24)]
    inner = {case: json.loads((inner_artifacts / f"{case}.json").read_text(encoding="utf-8")) for case in cases}
    assert all(item["verdict"] == "pass" and item["code_sha"] == sha for item in inner.values())
    assert all(item["versions"]["mcp"] == "2.3.0" for item in inner.values())
    outer_dir = artifact_dir()
    compared: dict[str, str] = {}
    if outer_dir is not None:
        for case in cases:
            outer_path = outer_dir / f"{case}.json"
            if not outer_path.exists():
                compared[case] = "outer_missing"
                continue
            outer = json.loads(outer_path.read_text(encoding="utf-8"))
            assert outer["verdict"] == inner[case]["verdict"], case
            assert outer["functional"] == inner[case]["functional"], case
            compared[case] = "identical"
        assert all(value == "identical" for value in compared.values()), compared
    record_case(
        "MCP-24",
        "pass",
        reproduced_sha=sha,
        inner_summary=summary,
        compared=compared,
        repro_env_freeze=freeze(python),
        functional={"inner_all_pass": True},
    )
