"""MDA-01 B: Streamlit pages render, show mode/status/evidence, and agree with the CLI (I04, I05)."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

pytest.importorskip("streamlit", reason="the optional [ui] extra is not installed (BLOCKED, not failed)")
from streamlit.testing.v1 import AppTest  # noqa: E402

from mini_data_agent.app.session import AppSession  # noqa: E402
from tests.mda01.support import imported  # noqa: E402

PAGES = Path(__file__).resolve().parents[2] / "src" / "mini_data_agent" / "app" / "ui"


@pytest.fixture(autouse=True)
def umask_022():
    old = os.umask(0o022)
    yield
    os.umask(old)


def page(name: str, workspace: Path, monkeypatch) -> AppTest:
    monkeypatch.setattr(sys, "argv", [name, "--workspace", str(workspace)])
    return AppTest.from_file(str(PAGES / name), default_timeout=60)


def texts(at: AppTest) -> str:
    parts = [e.value for e in at.markdown] + [e.value for e in at.caption] + [e.value for e in at.success] + [e.value for e in at.warning]
    parts += [e.value for e in at.info] + [e.value for e in at.error] + [str(m.value) for m in at.metric] + [e.value for e in at.text]
    return "\n".join(str(p) for p in parts)


def test_bi_page_value_matches_cli_and_shows_mode_and_evidence(tmp_path, monkeypatch):
    root = imported(tmp_path, "saas_billing")
    api = AppSession.open(root).compute("commitment_gap", "1")
    at = page("bi_page.py", root, monkeypatch).run()
    assert not at.exception, at.exception
    assert any("Trusted BI" in t.value for t in at.title)
    at.selectbox[0].select("commitment_gap v1")
    at.button[0].click().run()
    assert not at.exception, at.exception
    body = texts(at)
    assert f"{api.value} cents" in body and "220000" in body
    assert "workflow (deterministic, zero model calls)" in body
    assert any("completed" in s.value for s in at.success)
    assert any("Evidence" in e.label for e in at.expander)


def test_bi_page_withholds_value_on_defect(tmp_path, monkeypatch):
    from tests.mda01.support import CLEAN_ORDERS, CLEAN_PAYMENTS, orders_payments, semantic_document
    from mini_data_agent.app.workspace import install_semantic

    root = orders_payments(tmp_path, CLEAN_ORDERS, CLEAN_PAYMENTS + [[6, 99, "captured", 700]])
    install_semantic(root, semantic_document())
    at = page("bi_page.py", root, monkeypatch).run()
    at.selectbox[0].select("outstanding v1")
    at.button[0].click().run()
    assert not at.exception, at.exception
    body = texts(at)
    assert "No value published" in body and not at.metric
    assert any("needs_verification" in w.value for w in at.warning)


def test_explorer_page_runs_observations_and_labels_scripted_candidates(tmp_path, monkeypatch):
    root = imported(tmp_path, "saas_billing")
    at = page("explorer_page.py", root, monkeypatch).run()
    assert not at.exception, at.exception
    next(b for b in at.button if "exploration" in b.label).click().run()
    assert not at.exception, at.exception
    body = texts(at)
    assert "zero model calls" in body
    # the hidden asset name appears only in the operator's workspace caption, never in observations
    assert body.count("billing_notes") == 1 and "Stored outside the authorized scope: billing_notes" in body
    assert not any("billing_notes" in str(t.value) for t in at.table)
    next(b for b in at.button if "candidate task" in b.label).click().run()
    assert not at.exception, at.exception
    body = texts(at)
    assert "not a model" in body and "Needs operator verification" in body


def test_explorer_real_mode_is_blocked_not_simulated(tmp_path, monkeypatch):
    monkeypatch.delenv("MDA_MODEL_API_KEY", raising=False)
    monkeypatch.delenv("MDA_MODEL_BASE_URL", raising=False)
    root = imported(tmp_path, "saas_billing")
    at = page("explorer_page.py", root, monkeypatch).run()
    at.checkbox[0].check().run()  # use a real model
    at.checkbox[1].check().run()  # egress opt-in
    next(b for b in at.button if "candidate task" in b.label).click().run()
    body = texts(at)
    assert "BLOCKED" in body and "No scripted result was substituted" in body
    assert "scripted adapter" not in body.split("Mode:")[-1]


def test_page_refuses_insecure_workspace(tmp_path, monkeypatch):
    root = imported(tmp_path, "saas_billing")
    os.chmod(root / "policy.json", 0o644)
    at = page("bi_page.py", root, monkeypatch).run()
    assert any("workspace_insecure" in e.value for e in at.error)
    assert not at.metric
