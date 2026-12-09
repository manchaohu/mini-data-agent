"""MDA-02 test support. Oracles here use only the standard library on the generated CSV files,
never the product code, so a number is checked against an independent computation."""

from __future__ import annotations

import csv
import hashlib
import json
import math
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from mini_data_agent.app import demo
from mini_data_agent.app.session import AppSession
from mini_data_agent.importer import import_workspace, load_config_file

BUDGET = {"max_rows": 1000}


def professional_available() -> list[str]:
    missing = []
    for module in ("great_expectations", "scipy", "ruptures", "metricflow_semantic_interfaces", "yaml", "pandas"):
        try:
            __import__(module)
        except Exception:  # noqa: BLE001
            missing.append(module)
    return missing


requires_pro = pytest.mark.skipif(bool(professional_available()), reason=f"BLOCKED: optional [professional] extra missing: {professional_available()}")


@dataclass
class Built:
    files: Path
    workspace: Path
    truth: dict[str, Any]

    def session(self) -> AppSession:
        return AppSession.open(self.workspace, budget=dict(BUDGET))

    def csv(self, name: str) -> list[dict[str, str]]:
        return read_csv(self.files / f"{name}.csv")


def build(root: Path, domain: str, variant: str, *, name: str | None = None, events: int = 0, per_day: int | None = None) -> Built:
    label = name or f"{domain}-{variant}"
    files = root / f"files-{label}"
    info = demo.prepare_pro(domain, files, variant, events_per_order=events, per_day=per_day)
    report = import_workspace(load_config_file(Path(info["directory"]) / "import.json"), root / f"ws-{label}")
    truth = json.loads((files / "truth.json").read_text())
    return Built(files, report.workspace, truth)


_CACHE: dict[tuple, Built] = {}


def build_cached(root: Path, domain: str, variant: str, *, name: str, events: int = 0, per_day: int | None = None) -> Built:
    key = (str(root), name)
    if key not in _CACHE:
        _CACHE[key] = build(root, domain, variant, name=name, events=events, per_day=per_day)
    return _CACHE[key]


def copy_workspace(built: Built, dest: Path) -> Built:
    """A private writable copy of a cached workspace (the cached one stays pristine)."""

    import shutil
    from dataclasses import replace

    shutil.copytree(built.workspace, dest, symlinks=True)
    return replace(built, workspace=dest)


def read_csv(path: Path) -> list[dict[str, str]]:
    with open(path, newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def sha256(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def tree_hashes(root: Path) -> dict[str, str]:
    return {str(p.relative_to(root)): sha256(p) for p in sorted(Path(root).rglob("*")) if p.is_file()}


def modes(root: Path) -> dict[str, int]:
    return {str(p.relative_to(root)): os.lstat(p).st_mode & 0o777 for p in sorted(Path(root).rglob("*"))}


# ---------------------------------------------------------------- independent oracles (stdlib only)


def int_or_none(text: str) -> int | None:
    return None if text == "" else int(text)


def dup_stats(rows: list[dict[str, str]], column: str) -> tuple[int, int]:
    """(duplicate groups, rows inside duplicate groups) over non-empty values."""

    counts: dict[str, int] = {}
    for row in rows:
        if row[column] != "":
            counts[row[column]] = counts.get(row[column], 0) + 1
    groups = [c for c in counts.values() if c > 1]
    return len(groups), sum(groups)


def window_total(rows: list[dict[str, str]], day: str, value: str, start: str, end: str, where: dict[str, str] | None = None) -> int:
    total = 0
    for row in rows:
        if where and any(row[k] != v for k, v in where.items()):
            continue
        if start <= row[day] <= end and row[value] != "":
            total += int(row[value])
    return total


def daily_series(rows: list[dict[str, str]], day: str, value: str, start: str, end: str, where: dict[str, str] | None = None) -> dict[str, int]:
    out: dict[str, int] = {}
    for row in rows:
        if where and any(row[k] != v for k, v in where.items()):
            continue
        if start <= row[day] <= end:
            out[row[day]] = out.get(row[day], 0) + (int(row[value]) if row[value] != "" else 0)
    return out


def welch_t(a: list[float], b: list[float]) -> float:
    """Welch t statistic of (b - a), computed by hand."""

    ma, mb = sum(a) / len(a), sum(b) / len(b)
    va = sum((x - ma) ** 2 for x in a) / (len(a) - 1)
    vb = sum((x - mb) ** 2 for x in b) / (len(b) - 1)
    return (mb - ma) / math.sqrt(va / len(a) + vb / len(b))


def approve_source_and_native(built: Built, domain: str = "retail_sales"):
    """MetricFlow import and approval (the parent-filtered derived metric is rejected), then the operator's native metric.

    Returns (draft, names) where names comes from ``domains.parent_grain_metric``. The native metric has its own identity.
    """

    import json

    from mini_data_agent.app.workspace import install_semantic
    from mini_data_agent.pro import domains
    from mini_data_agent.pro import semantic_assistant as sa

    session = built.session()
    draft = sa.from_metricflow(session, domains.metricflow_yaml(domain), semantic_id=f"{domain}_mf")
    sa.approve(session, draft["draft_id"], draft_hash=draft["draft_hash"], version="1")
    names = domains.parent_grain_metric(domain)
    installed = json.loads((built.workspace / "semantic.json").read_text(encoding="utf-8"))
    document = sa.with_native_difference(
        installed,
        metric_id=names["native_metric"],
        source_metric=names["source_metric"],
        label="Native parent grain difference",
        definition=f"Native operator definition: {names['parent']} minus only the {names['child_scope']}",
        parent_metric=names["parent"],
        child_metric=names["child"],
    )
    install_semantic(built.workspace, document, replace=True)
    return draft, names


def inject_child(monkeypatch, tmp_path: Path, mode: str, **env: str) -> Path:
    """Point the isolated child at the fault-injecting wrapper (``iso_child.py``). Returns the JSON-lines event log."""

    import sys

    from mini_data_agent.app import isolated

    log = tmp_path / f"child-{mode}.log"
    monkeypatch.setattr(isolated, "CHILD_ARGV", [sys.executable, str(Path(__file__).with_name("iso_child.py"))])
    monkeypatch.setenv("MDA_TEST_CHILD_MODE", mode)
    monkeypatch.setenv("MDA_TEST_CHILD_LOG", str(log))
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    return log


def child_events(log: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def process_exists(pid: int) -> bool:
    """True while the pid is alive or an unreaped zombie (``kill -0`` succeeds for both)."""

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True
