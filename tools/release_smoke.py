#!/usr/bin/env python3
"""MDA-01-R smoke checks run from an installed wheel by verify_clean_clone.sh.

    python mda01r_smoke.py <legacy_gate|fixture_no_overwrite|csv_ragged> <new work dir>

Each check uses only the installed package (``sys.executable -m ...``), creates its own new work
directory, prints what it observed and exits 0 only when every expectation holds. No model, no
network, no key. The expectations are the MDA-01-R M1 and M2 contracts.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

PY = sys.executable


def run(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run([PY, "-m", *args], capture_output=True, text=True, cwd=cwd, timeout=300)


def mode(path: Path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode)


def listing(root: Path) -> dict[str, tuple[int, int]]:
    return {str(p.relative_to(root)): (mode(p), p.stat().st_size if p.is_file() else 0) for p in sorted(root.rglob("*"))}


def legacy_gate(work: Path) -> None:
    work.mkdir(mode=0o700)
    ws = work / "ws"
    assert run("mini_data_agent", "fixture", "--workspace", str(ws), cwd=work).returncode == 0
    ok = run("mini_data_agent", "run", "--workspace", str(ws), "--mode", "stub", "--scenario", "paid_total", cwd=work)
    assert ok.returncode == 0, ("a private workspace must keep working", ok.stdout[-300:])
    before = listing(ws)
    for label, setup in (
        ("directory 0755", lambda: os.chmod(ws, 0o755)),
        ("file 0644", lambda: (os.chmod(ws, 0o700), os.chmod(ws / "policy.json", 0o644))),
    ):
        setup()
        snapshot = {**listing(ws)}
        done = run("mini_data_agent", "run", "--workspace", str(ws), "--mode", "stub", "--scenario", "paid_total", cwd=work)
        assert done.returncode == 2, (label, done.returncode)
        payload = json.loads(done.stdout)
        assert payload["status"] == "run_error" and payload["limitations"][0].startswith("workspace_insecure:"), payload
        assert str(work) not in done.stdout + done.stderr, "refusal must not name a path"
        assert listing(ws) == snapshot, "a refused run must not write or chmod anything"
        os.chmod(ws, 0o700)
        os.chmod(ws / "policy.json", 0o600)
    assert before.keys() <= listing(ws).keys()
    print("legacy run refuses loose directory and file modes with exit 2 / workspace_insecure; private workspace still exit 0")


def fixture_no_overwrite(work: Path) -> None:
    work.mkdir(mode=0o700)
    ws = work / "ws"
    assert run("mini_data_agent", "fixture", "--workspace", str(ws), cwd=work).returncode == 0
    before = listing(ws)
    again = run("mini_data_agent", "fixture", "--workspace", str(ws), cwd=work)
    assert again.returncode == 2 and "workspace_exists" in again.stdout, again.stdout
    assert listing(ws) == before, "an existing workspace must not be touched"
    loose = work / "loose"
    loose.mkdir()
    os.chmod(loose, 0o755)
    refused = run("mini_data_agent", "fixture", "--workspace", str(loose), cwd=work)
    assert refused.returncode == 2 and "workspace_insecure" in refused.stdout and mode(loose) == 0o755 and not list(loose.iterdir())
    empty = work / "empty"
    empty.mkdir(mode=0o700)
    assert run("mini_data_agent", "fixture", "--workspace", str(empty), cwd=work).returncode == 0
    assert mode(empty) == 0o700 and mode(empty / "fixture.duckdb") == 0o600
    print("fixture: new and empty private directories accepted; existing workspace and loose directory refused untouched")


def csv_ragged(work: Path) -> None:
    work.mkdir(mode=0o700)
    cases = {
        "tail_wide": "id,amount\n" + "".join(f"{i},{i}0\n" for i in range(1, 11)) + "11,110,x\n",
        "tail_wide_after3": "id,amount\n1,10\n2,20\n3,30\n" + "".join(f"{i},{i}0,x\n" for i in range(4, 11)),
        "leading_note": "note line\nid,amount\n" + "".join(f"{i},{i}0\n" for i in range(1, 11)),
        "mid_narrow": "id,amount\n1,10\n2\n3,30\n",
        "open_quote": 'id,amount\n1,10\n2,"20\n3,30\n',
    }
    for name, body in cases.items():
        source = work / f"{name}.csv"
        source.write_text(body)
        digest = source.read_bytes()
        target = work / f"ws_{name}"
        done = run("mini_data_agent.importer", "--workspace", str(target), "--source", f"csv:t={source}", "--scope-id", "s", cwd=work)
        assert done.returncode == 2, (name, done.returncode, done.stdout[-200:])
        assert json.loads(done.stdout)["code"] == "source_parse_error", (name, done.stdout)
        assert not target.exists(), name
        assert not [p for p in work.iterdir() if p.name.startswith(".mda-import-")], name
        assert source.read_bytes() == digest, name
    good = work / "good.csv"
    good.write_text('id,note\r\n1,"a,b"\r\n2,"two\r\nlines"\r\n')
    ok = run("mini_data_agent.importer", "--workspace", str(work / "ws_good"), "--source", f"csv:t={good}", "--scope-id", "s", cwd=work)
    assert ok.returncode == 0 and json.loads(ok.stdout)["assets"][0]["rows"] == 2, ok.stdout
    print("csv: five malformed variants refused with source_parse_error and no side effect; valid quoted CRLF csv imported with 2 rows")


CHECKS = {"legacy_gate": legacy_gate, "fixture_no_overwrite": fixture_no_overwrite, "csv_ragged": csv_ragged}

if __name__ == "__main__":
    name, directory = sys.argv[1], Path(sys.argv[2])
    CHECKS[name](directory)
