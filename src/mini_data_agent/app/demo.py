"""Two synthetic sample domains shipped with the package (MDA-01 C/E).

``prepare`` writes ordinary user-style files (CSV, plus Parquet and DuckDB
generated from CSV for the field-service domain), an import config and an
operator semantic document into a new directory. From there the normal
import and semantic-install commands apply; nothing is pre-built or hidden.
All values are invented. They contain instruction-like text and synthetic
secret canaries on purpose, to show that data is handled as data.
"""

from __future__ import annotations

import os
import shutil
from importlib import resources
from pathlib import Path
from typing import Any

from mini_data_agent.app import AppError
from mini_data_agent.secure_fs import create_private_file, make_private_dir

DOMAINS = {
    "saas_billing": "accounts and invoices (CSV), hidden internal billing notes; one-to-many account to invoice",
    "field_service": "work orders (CSV), parts used (Parquet), optional technicians (DuckDB); one-to-many order to part line",
    "retail_sales": "MDA-02 professional apps: customers, orders, refunds, order events over 90 days with planted faults (CSV)",
    "logistics": "MDA-02 professional apps: depots, shipments, incidents over 90 days with planted faults (CSV)",
}
PRO_DOMAINS = ("retail_sales", "logistics")
_GENERATED = {
    "field_service": ("parts_used.parquet", "field.duckdb"),
}


def _data_dir(domain: str):
    if domain not in DOMAINS:
        raise AppError("unknown_domain", f"domain must be one of {sorted(DOMAINS)}")
    return resources.files("mini_data_agent.app").joinpath("demo_data", domain)


def prepare_pro(domain: str, out: str | Path, variant: str = "journey", seed: int = 20261207, events_per_order: int = 20, per_day: int | None = None) -> dict[str, Any]:
    """Write a professional-app domain: CSV files, import config, truth and example operator documents."""

    import json

    from mini_data_agent.pro import domains

    if variant not in domains.VARIANTS:
        raise AppError("unknown_variant", f"variant must be one of {sorted(domains.VARIANTS)}")
    target = Path(out)
    if os.path.lexists(target):
        raise AppError("demo_exists", "output directory already exists; choose a new one")
    if not target.parent.is_dir():
        raise AppError("demo_parent_missing", "the parent of the output directory does not exist")
    files, truth = domains.render_files(domain, variant, seed, events_per_order, per_day)
    files["semantic.json"] = (json.dumps(domains.semantic_document(domain), indent=2, sort_keys=True) + "\n").encode()
    files["quality_rules.json"] = (json.dumps(domains.quality_rules(domain), indent=2) + "\n").encode()
    files["analysis.json"] = (json.dumps(domains.analysis_definition(domain), indent=2) + "\n").encode()
    files["metricflow.yml"] = (domains.metricflow_yaml(domain) + "\n").encode()
    files["advisor_examples.json"] = (json.dumps(domains.advisor_examples(domain), indent=2) + "\n").encode()
    make_private_dir(target)
    for name, data in sorted(files.items()):
        create_private_file(target / name, data)
    return {"domain": domain, "variant": variant, "directory": str(target.resolve()), "files": sorted(files), "import_config": "import.json", "truth": "truth.json"}


def prepare(domain: str, out: str | Path, variant: str | None = None) -> dict[str, Any]:
    """Write the sample files for ``domain`` into new directory ``out``."""

    if domain in PRO_DOMAINS:
        return prepare_pro(domain, out, variant or "journey")
    if variant is not None:
        raise AppError("unknown_variant", "variants exist for the professional domains retail_sales and logistics only")
    source = _data_dir(domain)
    target = Path(out)
    if os.path.lexists(target):
        raise AppError("demo_exists", "output directory already exists; choose a new one")
    if not target.parent.is_dir():
        raise AppError("demo_parent_missing", "the parent of the output directory does not exist")
    make_private_dir(target)
    written: list[str] = []
    for entry in sorted(source.iterdir(), key=lambda item: item.name):
        if entry.is_file():
            create_private_file(target / entry.name, entry.read_bytes())
            written.append(entry.name)
    if domain in _GENERATED:
        import duckdb

        parquet = target / "parts_used.parquet"
        con = duckdb.connect()
        try:
            con.execute("COPY (SELECT * FROM read_csv(?, header=true)) TO ? (FORMAT PARQUET)", [str(target / "parts_used.csv"), str(parquet)])
        finally:
            con.close()
        os.chmod(parquet, 0o600)
        database = target / "field.duckdb"
        con = duckdb.connect(str(database))
        try:
            con.execute("CREATE TABLE technicians AS SELECT * FROM read_csv(?, header=true)", [str(target / "technicians.csv")])
            con.execute("CHECKPOINT")
        finally:
            con.close()
        os.chmod(database, 0o600)
        written += ["parts_used.parquet", "field.duckdb"]
    return {"domain": domain, "directory": str(target.resolve()), "files": sorted(written), "import_config": "import.json"}


def clean(path: str | Path) -> None:
    """Remove a demo directory created by ``prepare``. Only a plain directory."""

    target = Path(path)
    if target.is_symlink() or not target.is_dir():
        raise AppError("demo_invalid", "not a demo directory")
    shutil.rmtree(target)
