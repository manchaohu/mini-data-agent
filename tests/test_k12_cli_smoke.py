import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_cli_preflight_and_rejected_input(tmp_path: Path):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT / "src")
    preflight = subprocess.run(
        [sys.executable, "-m", "mini_data_agent", "preflight"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert preflight.returncode == 0, preflight.stderr
    report = json.loads(preflight.stdout)
    assert report["duckdb_version"]
    assert report["sqlglot_version"]
    assert report["controls"]["external_read_blocked"] is True
    missing = subprocess.run(
        [sys.executable, "-m", "mini_data_agent", "run", "--workspace", str(tmp_path)],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert missing.returncode == 2
    assert json.loads(missing.stdout)["status"] == "run_error"
