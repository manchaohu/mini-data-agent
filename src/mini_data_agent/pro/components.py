"""Third-party component registry (MDA-02 A/V01).

Each adapter reports the real installed distribution, version and license from package
metadata, and whether it is importable. ``require`` raises a typed ``ComponentMissing``
that applications map to ``BLOCKED``; nothing falls back silently and no fallback is
reported as the third-party result.
"""

from __future__ import annotations

import importlib
import importlib.metadata as metadata
import os
from dataclasses import dataclass
from typing import Any

# GX and tqdm must stay local and quiet. Set before any import of those libraries.
os.environ.setdefault("GX_ANALYTICS_ENABLED", "False")
os.environ.setdefault("TQDM_DISABLE", "1")


class ComponentMissing(Exception):
    def __init__(self, component: str, hint: str) -> None:
        super().__init__(f"{component} is not installed")
        self.component = component
        self.hint = hint


@dataclass(frozen=True)
class Component:
    key: str
    distribution: str
    module: str
    role: str
    extra: str | None  # pyproject extra that installs it, None when part of the core


COMPONENTS: tuple[Component, ...] = (
    Component("duckdb", "duckdb", "duckdb", "governed SQL engine (core)", None),
    Component("sqlglot", "sqlglot", "sqlglot", "SQL parsing, optimizer rules, static analysis (core)", None),
    Component("great_expectations", "great_expectations", "great_expectations", "data-quality rule validation", "professional"),
    Component("scipy", "scipy", "scipy.stats", "statistical tests for diagnosis", "professional"),
    Component("ruptures", "ruptures", "ruptures", "offline change-point detection", "professional"),
    Component("metricflow", "metricflow", "metricflow_semantic_interfaces", "MetricFlow semantic config parser and validator", "professional"),
)
BY_KEY = {item.key: item for item in COMPONENTS}


def _license(dist: metadata.Distribution) -> str | None:
    meta = dist.metadata
    for key in ("License-Expression", "License"):
        value = meta.get(key)
        if value and len(value) < 120 and "\n" not in value:
            return value
    for classifier in meta.get_all("Classifier") or []:
        if classifier.startswith("License ::"):
            return classifier.split("::")[-1].strip()
    return None


def probe(key: str) -> dict[str, Any]:
    component = BY_KEY[key]
    info: dict[str, Any] = {"component": key, "distribution": component.distribution, "role": component.role, "extra": component.extra}
    try:
        dist = metadata.distribution(component.distribution)
    except metadata.PackageNotFoundError:
        info.update(installed=False, importable=False, version=None, license=None)
        return info
    info.update(installed=True, version=dist.version, license=_license(dist))
    try:
        importlib.import_module(component.module)
        info["importable"] = True
    except Exception as exc:  # noqa: BLE001 - report the failure, never crash the doctor
        info["importable"] = False
        info["import_error"] = type(exc).__name__
    return info


def report() -> list[dict[str, Any]]:
    return [probe(item.key) for item in COMPONENTS]


def require(key: str) -> Any:
    """Import and return the component's main module, or raise ``ComponentMissing``."""

    component = BY_KEY[key]
    try:
        return importlib.import_module(component.module)
    except Exception as exc:  # noqa: BLE001
        hint = f'pip install "mini-data-agent[{component.extra}]"' if component.extra else "reinstall mini-data-agent"
        raise ComponentMissing(key, hint) from exc


def version_of(key: str) -> str | None:
    try:
        return metadata.version(BY_KEY[key].distribution)
    except metadata.PackageNotFoundError:
        return None
