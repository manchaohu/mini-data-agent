"""MDA-01-R: consolidated remediation of the I07 findings (M1, M2, m1, m3, m4, m6, m7).

These tests only add coverage. The 481 earlier tests keep their assertions.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from mini_data_agent import cli
from mini_data_agent.contracts import CanonicalError, parse_json_strict
from mini_data_agent.importer import ImportRefused, SourceSpec, import_workspace, load_config_file, parse_config
from mini_data_agent.app import AppError
from mini_data_agent.app.workspace import read_document
from tests.mda01.support import config, csv_source, imported, query, semantic_document, tree_state, write_csv

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
SCRIPT = ROOT / "tools" / "verify_clean_clone.sh"
STUB = ["--mode", "stub", "--scenario", "paid_total"]
WORKFLOW = ["--execution-mode", "workflow", "--task-kind", "metric", "--metric-id", "net_paid_sales", "--metric-version", "1"]


@pytest.fixture(autouse=True)
def umask_022(monkeypatch):
    old = os.umask(0o022)
    monkeypatch.delenv("MDA_MODEL_API_KEY", raising=False)
    monkeypatch.delenv("MDA_MODEL_BASE_URL", raising=False)
    yield
    os.umask(old)


def mode(path: Path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode)


def legacy(argv: list[str], capsys) -> tuple[int, dict, str]:
    code = cli.main(argv)
    out = capsys.readouterr()
    return code, last_json(out.out), out.err


def last_json(text: str) -> dict:
    """The last JSON document on stdout (earlier helper calls may have left theirs in the buffer)."""

    decoder = json.JSONDecoder()
    index, found = 0, None
    while index < len(text):
        if text[index].isspace():
            index += 1
            continue
        found, index = decoder.raw_decode(text, index)
    return found


def make_fixture(tmp_path: Path, dataset: str = "commerce", name: str = "ws") -> Path:
    import contextlib
    import io

    workspace = tmp_path / name
    with contextlib.redirect_stdout(io.StringIO()):  # keep the success JSON out of the captured output
        assert cli.main(["fixture", "--workspace", str(workspace), "--dataset", dataset]) == 0
    return workspace


def install_semantic_private(workspace: Path) -> None:
    target = workspace / "semantic.json"
    target.write_bytes((ROOT / "examples" / "semantic" / "commerce_v1.json").read_bytes())
    os.chmod(target, 0o600)


# ------------------------------------------------------------------ M1: legacy run gate


def run_variants(workspace: Path) -> list[tuple[str, list[str]]]:
    goal = "Compute the confirmed metric net_paid_sales."
    return [
        ("stub", ["run", "--workspace", str(workspace), *STUB]),
        ("scripted", ["run", "--workspace", str(workspace), "--mode", "scripted", "--goal", "List the assets."]),
        ("workflow", ["run", "--workspace", str(workspace), *WORKFLOW, "--semantic-config", "semantic.json", "--goal", goal]),
        ("hybrid-scripted", ["run", "--workspace", str(workspace), "--execution-mode", "hybrid", "--mode", "scripted", "--task-kind", "profile", "--goal", "Profile it."]),
        ("hybrid-real", ["run", "--workspace", str(workspace), "--execution-mode", "hybrid", "--mode", "real", "--model", "m", "--task-kind", "profile", "--goal", "Profile it."]),
        ("real", ["run", "--workspace", str(workspace), "--mode", "real", "--model", "m", "--goal", "List the assets."]),
    ]


def forbid_model_work(monkeypatch):
    def boom(*_a, **_k):
        raise AssertionError("model or provider work started before the workspace check")

    monkeypatch.setattr(cli, "require_model_config", boom)
    monkeypatch.setattr(cli, "OpenAICompatibleAdapter", boom)
    monkeypatch.setattr(cli, "ScriptedModelAdapter", boom)
    monkeypatch.setattr(cli, "HybridScriptedAdapter", boom)
    monkeypatch.setattr(cli, "run_workflow", boom)
    monkeypatch.setattr(cli, "run_agent", boom)
    monkeypatch.setattr(cli, "run_hybrid_candidate", boom)
    monkeypatch.setattr(cli, "run_hybrid_profile", boom)
    monkeypatch.setattr(cli, "run_scenario", boom)
    monkeypatch.setenv("MDA_MODEL_API_KEY", "dummy-key-for-the-test")
    monkeypatch.setenv("MDA_MODEL_BASE_URL", "http://127.0.0.1:9")


BREAKERS = {
    "dir_0755": (lambda ws: os.chmod(ws, 0o755), "workspace_insecure"),
    "dir_0770": (lambda ws: os.chmod(ws, 0o770), "workspace_insecure"),
    "policy_0644": (lambda ws: os.chmod(ws / "policy.json", 0o644), "workspace_insecure"),
    "database_0664": (lambda ws: os.chmod(ws / "fixture.duckdb", 0o664), "workspace_insecure"),
    "manifest_0640": (lambda ws: os.chmod(ws / "manifest.json", 0o640), "workspace_insecure"),
    "semantic_0644": (lambda ws: (ws / "semantic.json").chmod(0o644), "workspace_insecure"),
}


@pytest.mark.parametrize("breaker", sorted(BREAKERS))
def test_m1_legacy_run_refuses_every_loose_workspace_before_any_work(tmp_path, capsys, monkeypatch, breaker):
    workspace = make_fixture(tmp_path)
    install_semantic_private(workspace)
    apply, expected = BREAKERS[breaker]
    apply(workspace)
    before = tree_state(workspace)
    forbid_model_work(monkeypatch)
    variants = run_variants(workspace)
    if breaker == "semantic_0644":  # only a config that the run binds is part of its boundary
        variants = [item for item in variants if item[0] == "workflow"]
    for label, argv in variants:
        code, payload, err = legacy(argv, capsys)
        assert code == 2, (label, breaker)
        assert payload["status"] == "run_error" and payload["limitations"][0].startswith(f"{expected}:"), (label, payload)
        assert str(tmp_path) not in json.dumps(payload) + err, "the refusal must not name a path"
        assert tree_state(workspace) == before, (label, "a refused run must not write, create or chmod anything")
    assert not (workspace / "audit.jsonl").exists() and not (workspace / "evidence").exists() and not (workspace / "traces").exists()


def test_m1_semantic_config_binding_is_checked_only_when_bound(tmp_path, capsys):
    workspace = make_fixture(tmp_path)
    install_semantic_private(workspace)
    os.chmod(workspace / "semantic.json", 0o644)
    # not bound by this run: the hybrid profile does not read it, so the workspace itself is fine
    hybrid = ["run", "--workspace", str(workspace), "--execution-mode", "hybrid", "--mode", "scripted", "--task-kind", "profile", "--goal", "Profile it."]
    assert legacy(hybrid, capsys)[0] == 0
    code, payload, _ = legacy(
        ["run", "--workspace", str(workspace), *WORKFLOW, "--semantic-config", "semantic.json", "--goal", "Compute net_paid_sales."], capsys
    )
    assert code == 2 and payload["limitations"][0].startswith("workspace_insecure:")


def test_m1_symlinks_and_loose_artifacts_are_refused(tmp_path, capsys):
    workspace = make_fixture(tmp_path, "orders")
    assert legacy(["run", "--workspace", str(workspace), *STUB], capsys)[0] == 0
    os.chmod(workspace / "evidence", 0o755)
    code, payload, _ = legacy(["run", "--workspace", str(workspace), *STUB], capsys)
    assert code == 2 and payload["limitations"][0].startswith("workspace_insecure:")
    os.chmod(workspace / "evidence", 0o700)
    os.rename(workspace / "audit.jsonl", workspace / "audit.real")
    os.symlink(workspace / "audit.real", workspace / "audit.jsonl")
    code, payload, _ = legacy(["run", "--workspace", str(workspace), *STUB], capsys)
    assert code == 2 and payload["limitations"][0].startswith("symlink_escape:")


@pytest.mark.skipif(os.geteuid() != 0, reason="a real foreign owner needs root to chown; the simulated owner test still runs")
def test_m1_really_foreign_owned_workspace_is_refused(tmp_path, capsys, monkeypatch):
    workspace = make_fixture(tmp_path)
    for path in [workspace, *workspace.rglob("*")]:
        os.chown(path, 54321, 54321, follow_symlinks=False)
    forbid_model_work(monkeypatch)
    for label, argv in run_variants(workspace):
        code, payload, err = legacy(argv, capsys)
        assert code == 2 and payload["limitations"][0].startswith("workspace_not_owned:"), label
        assert str(tmp_path) not in json.dumps(payload) + err
    assert os.lstat(workspace).st_uid == 54321 and not (workspace / "evidence").exists()


def test_m1_foreign_owner_simulated(tmp_path, capsys, monkeypatch):
    workspace = make_fixture(tmp_path)
    monkeypatch.setattr(os, "geteuid", lambda: 4242)
    code, payload, _ = legacy(["run", "--workspace", str(workspace), *STUB], capsys)
    assert code == 2 and payload["limitations"][0].startswith("workspace_not_owned:")


def test_m1_missing_workspace_is_reported_not_created(tmp_path, capsys):
    target = tmp_path / "nothing_here"
    code, payload, _ = legacy(["run", "--workspace", str(target), *STUB], capsys)
    assert code == 2 and payload["limitations"][0].startswith("workspace_missing:")
    assert not target.exists(), "run must never create a workspace directory"
    file_target = tmp_path / "a_file"
    file_target.write_text("x")
    code, payload, _ = legacy(["run", "--workspace", str(file_target), *STUB], capsys)
    assert code == 2 and payload["limitations"][0].startswith("workspace_invalid:")


def test_m1_valid_workspaces_keep_the_legacy_contract(tmp_path, capsys):
    """Exit codes of the five stub scenarios, workflow, scripted and hybrid on private workspaces are unchanged."""

    expected = {"paid_total": 0, "denied_query": 1, "connector_exception": 2, "unknown_rule": 3, "budget_exhausted": 4}
    for scenario, exit_code in expected.items():
        workspace = make_fixture(tmp_path, "orders", name=f"orders_{scenario}")
        code, payload, _ = legacy(["run", "--workspace", str(workspace), "--mode", "stub", "--scenario", scenario], capsys)
        assert code == exit_code, scenario
        assert mode(workspace) == 0o700
    workspace = make_fixture(tmp_path, "commerce", name="commerce_ok")
    install_semantic_private(workspace)
    code, payload, _ = legacy(["run", "--workspace", str(workspace), *WORKFLOW, "--semantic-config", "semantic.json", "--goal", "Compute net_paid_sales."], capsys)
    assert code == 0 and payload["status"] == "completed" and payload["execution"]["model_calls"] == 0
    code, payload, _ = legacy(["run", "--workspace", str(workspace), "--execution-mode", "hybrid", "--mode", "scripted", "--task-kind", "profile", "--goal", "Profile it."], capsys)
    assert code == 0
    # a workspace root reached through a symlink is accepted, as for the MCP server (P5-S)
    link = tmp_path / "link_to_ws"
    link.symlink_to(workspace)
    assert legacy(["run", "--workspace", str(link), *STUB], capsys)[0] in (0, 1, 2, 3, 4)
    code, payload, _ = legacy(["run", "--workspace", str(link), "--mode", "stub", "--scenario", "paid_total"], capsys)
    assert not (payload["limitations"] and payload["limitations"][0].startswith(("workspace_", "symlink_")))


def test_m1_there_is_no_bypass_flag(tmp_path, capsys):
    workspace = make_fixture(tmp_path)
    os.chmod(workspace, 0o755)
    for flag in ("--insecure", "--allow-insecure", "--no-check", "--force"):
        code, payload, _ = legacy(["run", "--workspace", str(workspace), *STUB, flag], capsys)
        assert code == 2 and payload["limitations"] == ["invalid command"]
    assert mode(workspace) == 0o755


def test_m1_the_application_and_mcp_gate_still_agree_with_the_legacy_gate(tmp_path, capsys):
    from mini_data_agent.app.workspace import check_workspace

    workspace = make_fixture(tmp_path)
    os.chmod(workspace / "manifest.json", 0o644)
    with pytest.raises(AppError) as err:
        check_workspace(workspace)
    code, payload, _ = legacy(["run", "--workspace", str(workspace), *STUB], capsys)
    assert payload["limitations"][0].split(":")[0] == err.value.code == "workspace_insecure"


# ------------------------------------------------------------------ M1: legacy fixture target policy


@pytest.mark.parametrize("dataset", ["orders", "commerce", "inventory-a"])
def test_m1_fixture_creates_new_and_empty_private_targets(tmp_path, dataset):
    fresh = tmp_path / "fresh"
    assert cli.main(["fixture", "--workspace", str(fresh), "--dataset", dataset]) == 0
    assert mode(fresh) == 0o700 and mode(fresh / "fixture.duckdb") == 0o600
    empty = tmp_path / "empty"
    empty.mkdir(mode=0o700)
    assert cli.main(["fixture", "--workspace", str(empty), "--dataset", dataset]) == 0
    assert mode(empty) == 0o700 and mode(empty / "manifest.json") == 0o600
    nested = tmp_path / "a" / "b" / "ws"
    assert cli.main(["fixture", "--workspace", str(nested), "--dataset", dataset]) == 0, "creating missing parents is the existing behavior"


@pytest.mark.parametrize("dataset", ["orders", "commerce", "inventory-a"])
def test_m1_fixture_never_overwrites_an_existing_workspace(tmp_path, capsys, dataset):
    workspace = make_fixture(tmp_path, dataset)
    before = tree_state(workspace)
    code = cli.main(["fixture", "--workspace", str(workspace), "--dataset", dataset])
    out = capsys.readouterr()
    assert code == 2 and "workspace_exists" in out.out and str(tmp_path) not in out.out + out.err
    assert tree_state(workspace) == before, "snapshot, manifest and policy must be byte-identical"
    # a second dataset into the same workspace is also an overwrite and is refused
    assert cli.main(["fixture", "--workspace", str(workspace), "--dataset", "orders" if dataset != "orders" else "commerce"]) == 2
    assert tree_state(workspace) == before


def test_m1_fixture_refuses_unsafe_existing_targets_untouched(tmp_path, capsys):
    cases: dict[str, tuple[Path, str]] = {}
    loose = tmp_path / "loose"
    loose.mkdir()
    os.chmod(loose, 0o755)
    cases["loose_empty"] = (loose, "workspace_insecure")
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir(mode=0o700)
    (unrelated / "notes.txt").write_text("keep me")
    cases["non_empty_unrelated"] = (unrelated, "workspace_exists")
    hidden = tmp_path / "hidden_only"
    hidden.mkdir(mode=0o700)
    (hidden / ".dotfile").write_text("x")
    cases["dotfile_only"] = (hidden, "workspace_exists")
    real = tmp_path / "real_dir"
    real.mkdir(mode=0o700)
    link = tmp_path / "link_dir"
    link.symlink_to(real)
    cases["symlink_to_dir"] = (link, "symlink_escape")
    dangling = tmp_path / "dangling"
    dangling.symlink_to(tmp_path / "nowhere")
    cases["dangling_symlink"] = (dangling, "symlink_escape")
    a_file = tmp_path / "plain_file"
    a_file.write_text("x")
    cases["regular_file"] = (a_file, "workspace_invalid")
    for name, (target, code_expected) in cases.items():
        before = tree_state(tmp_path)
        code = cli.main(["fixture", "--workspace", str(target)])
        out = capsys.readouterr()
        assert code == 2 and f"{code_expected}:" in out.out, (name, out.out[-200:])
        assert str(tmp_path) not in out.out + out.err, name
        assert tree_state(tmp_path) == before, f"{name}: a refusal must change nothing"
    assert mode(loose) == 0o755 and list(real.iterdir()) == []
    assert not [p for p in tmp_path.rglob(".build-*")]


@pytest.mark.skipif(os.geteuid() != 0, reason="a real foreign owner needs root to chown")
def test_m1_fixture_refuses_a_foreign_owned_empty_directory(tmp_path, capsys):
    target = tmp_path / "foreign"
    target.mkdir(mode=0o700)
    os.chown(target, 54321, 54321)
    code = cli.main(["fixture", "--workspace", str(target)])
    out = capsys.readouterr()
    assert code == 2 and "workspace_not_owned:" in out.out
    assert list(target.iterdir()) == [] and os.lstat(target).st_uid == 54321


def test_m1_python_fixture_api_keeps_its_rebuild_contract(tmp_path):
    """The gate is a CLI policy. The library function is unchanged (the kernel tests rebuild with it)."""

    from mini_data_agent.fixtures import create_fixture

    create_fixture(tmp_path / "ws")
    first = (tmp_path / "ws" / "manifest.json").read_bytes()
    create_fixture(tmp_path / "ws")
    assert (tmp_path / "ws" / "manifest.json").exists() and first


# ------------------------------------------------------------------ M2: strict CSV records


def csv_import(tmp_path: Path, body: str, name: str = "t", **limits) -> Path:
    source = tmp_path / f"{name}.csv"
    with open(source, "w", encoding="utf-8", newline="") as handle:
        handle.write(body)
    from mini_data_agent.importer import ImportLimits

    cfg = config([csv_source(source, "t")], limits=ImportLimits(**limits) if limits else None)
    return import_workspace(cfg, tmp_path / f"ws_{name}").workspace


REPORT_6 = {
    # the three silent-truncation examples of the I07 report, section 6
    "tail_after_10_rows": "id,amount\n" + "".join(f"{i},{i}0\n" for i in range(1, 11)) + "11,110,x\n",
    "tail_7_after_3_rows": "id,amount\n1,10\n2,20\n3,30\n" + "".join(f"{i},{i}0,x\n" for i in range(4, 11)),
    "leading_note_line": "this is an explanation\nid,amount\n" + "".join(f"{i},{i}0\n" for i in range(1, 11)),
    # the cases that were already refused
    "middle_wide": "id,amount\n1,10\n2,20,x\n3,30\n",
    "middle_narrow": "id,amount\n1,10\n2\n3,30\n",
    "unclosed_quote": 'id,amount\n1,10\n2,"20\n3,30\n',
    # more shapes of the same defect
    "single_wide_tail": "id,amount\n1,10\n2,20\n3,30,x\n",
    "all_rows_wide": "id,amount\n1,10,a\n2,20,b\n",
    "header_wider_than_rows": "id,amount,extra\n1,10\n2,20\n",
    "blank_line_between_records": "id,amount\n1,10\n\n3,30\n",
    "junk_after_closing_quote": 'id,note\n1,"abc"def\n',
    "empty_file": "",
    "only_a_blank_line": "\n",
}


@pytest.mark.parametrize("name", sorted(REPORT_6))
def test_m2_malformed_csv_is_refused_without_side_effects(tmp_path, name):
    body = REPORT_6[name]
    source = tmp_path / "bad.csv"
    with open(source, "w", encoding="utf-8", newline="") as handle:
        handle.write(body)
    before = source.read_bytes()
    target = tmp_path / "ws"
    with pytest.raises(ImportRefused) as err:
        import_workspace(config([csv_source(source, "t")]), target)
    assert err.value.code == "source_parse_error", (name, err.value.code)
    assert str(tmp_path) not in err.value.safe_message
    assert not target.exists(), "no workspace and no manifest may exist after a refusal"
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".mda-import-")]
    assert source.read_bytes() == before, "the source is never modified"


def test_m2_reviewer_minimal_reproduction_via_the_cli(tmp_path, capsys):
    from mini_data_agent.app.cli import main

    source = tmp_path / "a.csv"
    source.write_text("id,amount\n1,10\n2,20\n3,30\n4,40,x\n5,50,x\n6,60,x\n7,70,x\n8,80,x\n9,90,x\n10,100,x\n")
    code = main(["import", "--workspace", str(tmp_path / "ws"), "--source", f"csv:a={source}", "--scope-id", "s", "--dataset-id", "d"])
    out = json.loads(capsys.readouterr().out)
    assert code == 2 and out["status"] == "refused" and out["code"] == "source_parse_error"
    assert not (tmp_path / "ws").exists()


VALID = {
    "plain": ("id,amount\n1,10\n2,20\n", 2),
    "crlf": ("id,amount\r\n1,10\r\n2,20\r\n", 2),
    "no_final_newline": ("id,amount\n1,10\n2,20", 2),
    "trailing_blank_lines": ("id,amount\n1,10\n2,20\n\n\n", 2),
    "bom": ("\ufeffid,amount\n1,10\n", 1),
    "quoted_delimiter": ('id,note\n1,"a,b,c"\n2,"x"\n', 2),
    "quoted_newline_lf": ('id,note\n1,"line one\nline two"\n2,"x"\n', 2),
    "quoted_newline_crlf": ('id,note\r\n1,"line one\r\nline two"\r\n2,"x"\r\n', 2),
    "escaped_quote": ('id,note\n1,"say ""hi"""\n', 1),
    "header_only": ("id,amount\n", 0),
    "unicode": ("编号,说明\n1,你好\n", 1),
    "header_with_blanks": ("Order ID , amount\n1,10\n", 1),
    "duplicate_and_empty_header_names": ("id,id,\n1,2,3\n", 1),
}


@pytest.mark.parametrize("name", sorted(VALID))
def test_m2_valid_csv_variants_import_with_the_logical_record_count(tmp_path, name):
    body, records = VALID[name]
    root = csv_import(tmp_path, body, name)
    from tests.mda01.support import query as q

    rows = q(root / "fixture.duckdb", "SELECT COUNT(*) FROM t")[0][0]
    assert rows == records, (name, rows)
    import csv as csv_module
    import io

    expected = list(csv_module.reader(io.StringIO(body.lstrip("\ufeff"), newline="")))
    expected = [r for r in expected if r]
    assert max(len(expected) - 1, 0) == records, "logical records, not physical lines"


def test_m2_quoted_multiline_fields_survive_exactly(tmp_path):
    root = csv_import(tmp_path, 'id,note\n1,"first\nsecond, with comma"\n2,"say ""hi"""\n', "multi")
    assert query(root / "fixture.duckdb", "SELECT note FROM t ORDER BY id") == [("first\nsecond, with comma",), ('say "hi"',)]


def test_m2_header_row_is_the_first_record_and_the_manifest_matches_the_source(tmp_path):
    body = "id,amount\n" + "".join(f"{i},{i * 10}\n" for i in range(1, 11))
    root = csv_import(tmp_path, body, "ok")
    manifest = json.loads((root / "manifest.json").read_text())
    source = manifest["import"]["sources"][0]
    assert source["row_count"] == 10 and [c["name"] for c in source["columns"]] == ["id", "amount"]
    assert source["columns"][0]["renamed"] is False


def test_m2_row_limit_is_enforced_on_logical_records_before_loading(tmp_path):
    body = "id\n" + "".join(f"{i}\n" for i in range(50))
    source = tmp_path / "many.csv"
    source.write_text(body)
    from mini_data_agent.importer import ImportLimits

    with pytest.raises(ImportRefused) as err:
        import_workspace(config([csv_source(source, "t")], limits=ImportLimits(max_rows=10)), tmp_path / "ws")
    assert err.value.code == "too_many_rows" and not (tmp_path / "ws").exists()


def test_m2_scan_memory_is_bounded_by_one_record(tmp_path):
    """A giant unclosed quote cannot make the scan hold the file: the field limit stops it."""

    source = tmp_path / "huge.csv"
    source.write_text('id,note\n1,"' + "x" * 3_000_000 + "\n")
    with pytest.raises(ImportRefused) as err:
        import_workspace(config([csv_source(source, "t")]), tmp_path / "ws")
    assert err.value.code == "source_parse_error" and not (tmp_path / "ws").exists()


def test_m2_other_formats_and_options_are_unchanged(tmp_path):
    # exclude_columns and column_types still work on top of the strict scan
    src = write_csv(tmp_path / "p.csv", ["id", "code", "secret"], [[1, "007", "s1"], [2, "010", "s2"]])
    report = import_workspace(
        config([csv_source(src, "p", exclude_columns=("secret",), column_types=(("code", "VARCHAR"),))]), tmp_path / "ws"
    )
    assert query(report.workspace / "fixture.duckdb", "SELECT code FROM p ORDER BY id") == [("007",), ("010",)]
    # a semicolon-delimited file with the delimiter configured
    semi = tmp_path / "semi.csv"
    semi.write_text("id;note\n1;a,b\n2;c\n")
    ok = import_workspace(config([csv_source(semi, "s", delimiter=";")]), tmp_path / "ws2")
    assert query(ok.workspace / "fixture.duckdb", "SELECT note FROM s ORDER BY id") == [("a,b",), ("c",)]
    # a ragged semicolon file is refused as well
    bad = tmp_path / "semi_bad.csv"
    bad.write_text("id;note\n1;a\n2;c;d\n")
    with pytest.raises(ImportRefused) as err:
        import_workspace(config([csv_source(bad, "s", delimiter=";")]), tmp_path / "ws3")
    assert err.value.code == "source_parse_error"


def test_m7_empty_strings_become_null_and_this_is_documented(tmp_path):
    root = csv_import(tmp_path, 'id,note\n1,\n2,""\n3," "\n4,x\n', "nulls")
    assert query(root / "fixture.duckdb", "SELECT id, note IS NULL FROM t ORDER BY id") == [(1, True), (2, True), (3, False), (4, False)]
    text = (ROOT / "docs" / "guides" / "USER_DATA.md").read_text()
    assert "empty string" in text.lower() and "NULL" in text and "null_base_amount" in text


# ------------------------------------------------------------------ m1: duplicate JSON keys


def test_m1_default_parser_is_unchanged_and_the_opt_in_rejects_nested_duplicates():
    assert parse_json_strict('{"a": 1, "a": 2}') == {"a": 2}, "kernel and model-reply call sites keep their behavior"
    for text in ('{"a": 1, "a": 2}', '{"x": {"b": 1, "b": 2}}', '{"x": [{"c": 1, "c": 1}]}', '[{"k": 1}, {"z": {"q": 1, "q": 2}}]'):
        with pytest.raises(CanonicalError):
            parse_json_strict(text, reject_duplicate_keys=True)
    assert parse_json_strict('{"a": {"b": 1}, "c": [{"b": 2}]}', reject_duplicate_keys=True) == {"a": {"b": 1}, "c": [{"b": 2}]}


def valid_config_text() -> str:
    return json.dumps(
        {"schema": "mda.import.1", "dataset_id": "d", "scope_id": "scope-x", "sources": [{"path": "a.csv", "format": "csv", "asset": "t"}]}
    )


def test_m1_import_config_rejects_duplicate_keys_at_every_level(tmp_path):
    ok = tmp_path / "ok.json"
    ok.write_text(valid_config_text())
    assert load_config_file(ok).sources[0].asset == "t"
    cases = {
        "top_level": valid_config_text()[:-1] + ', "dataset_id": "other"}',
        "in_source": valid_config_text().replace('"asset": "t"', '"asset": "t", "asset": "u"'),
        "in_limits": valid_config_text()[:-1] + ', "limits": {"max_rows": 5, "max_rows": 6}}',
        "same_value_duplicate": valid_config_text().replace('"format": "csv"', '"format": "csv", "format": "csv"'),
    }
    for name, text in cases.items():
        path = tmp_path / f"{name}.json"
        path.write_text(text)
        with pytest.raises(ImportRefused) as err:
            load_config_file(path)
        assert err.value.code == "config_invalid", name


def test_m1_semantic_document_rejects_duplicate_keys_and_installs_nothing(tmp_path):
    from tests.mda01.support import orders_payments, CLEAN_ORDERS, CLEAN_PAYMENTS

    root = orders_payments(tmp_path, CLEAN_ORDERS, CLEAN_PAYMENTS)
    text = json.dumps(semantic_document())
    cases = {
        "top": text[:-1] + ', "version": "2"}',
        "nested_metric": text.replace('"operation": "sum"', '"operation": "sum", "operation": "difference"', 1),
        "nested_filter": text.replace('"op": "eq"', '"op": "eq", "op": "eq"', 1),
    }
    before = tree_state(root)
    for name, body in cases.items():
        path = tmp_path / f"{name}.json"
        path.write_text(body)
        with pytest.raises(AppError) as err:
            read_document(path)
        assert err.value.code == "document_invalid", name
    from mini_data_agent.app.cli import main

    assert main(["semantic", "install", "--workspace", str(root), "--document", str(tmp_path / "nested_metric.json")]) == 2
    assert tree_state(root) == before and not (root / "semantic.json").exists()


# ------------------------------------------------------------------ m3: verification script rules


def run_script(args: list[str], env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True, env={**os.environ, **(env or {})}, timeout=120)


def test_m3_script_fails_fast_on_a_bad_clone_or_ref(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.test", "commit", "-q", "--allow-empty", "-m", "c"], check=True)
    missing_repo = run_script([str(tmp_path / "no_such_repo"), "main", str(tmp_path / "w1")])
    assert missing_repo.returncode == 2 and "FAIL  clone" in missing_repo.stderr
    bad_ref = run_script([str(repo), "0123456789abcdef0123456789abcdef01234567", str(tmp_path / "w2")])
    assert bad_ref.returncode == 2 and "FAIL  checkout" in bad_ref.stderr
    existing = tmp_path / "w3"
    existing.mkdir()
    assert run_script([str(repo), "HEAD", str(existing)]).returncode == 2
    assert "PASS" not in missing_repo.stdout + bad_ref.stdout, "no step may run after a failed clone or checkout"


def test_m3_summary_rules_blocked_missing_and_failed_are_never_a_pass(tmp_path):
    ok = run_script(["x", "y", str(tmp_path / "a")], {"MDA_VERIFY_SELFTEST": "pass"})
    assert ok.returncode == 0 and "failed=0 blocked=0 missing=0" in ok.stdout
    blocked = run_script(["x", "y", str(tmp_path / "b")], {"MDA_VERIFY_SELFTEST": "blocked"})
    assert blocked.returncode == 3 and "blocked=1" in blocked.stdout and "inspector_demo" in blocked.stdout
    assert "not a pass" in blocked.stdout
    allowed = run_script(["x", "y", str(tmp_path / "c")], {"MDA_VERIFY_SELFTEST": "blocked", "ALLOW_BLOCKED": "inspector_demo"})
    assert allowed.returncode == 0 and "blocked=1" in allowed.stdout and "allow_blocked=inspector_demo" in allowed.stdout
    wrong_allow = run_script(["x", "y", str(tmp_path / "d")], {"MDA_VERIFY_SELFTEST": "blocked", "ALLOW_BLOCKED": "something_else"})
    assert wrong_allow.returncode == 3
    missing = run_script(["x", "y", str(tmp_path / "e")], {"MDA_VERIFY_SELFTEST": "missing"})
    assert missing.returncode == 1 and "required steps that did not pass" in missing.stdout
    failed = run_script(["x", "y", str(tmp_path / "f")], {"MDA_VERIFY_SELFTEST": "fail"})
    assert failed.returncode == 1 and "FAIL  simulated_failure" in failed.stdout


def test_m3_every_step_of_the_script_is_in_the_required_list():
    import re

    text = SCRIPT.read_text()
    required = set(re.search(r"REQUIRED=\((.*?)\)\n", text, re.S).group(1).split())
    steps = set(re.findall(r"^\s*step (\w+) ", text, re.M)) - {"inspector_demo"}  # BLOCKED is reported separately
    steps |= {f"ui_{kind}_{app}" for kind in ("health", "bind") for app in ("bi", "explorer")}
    assert steps == required, (steps - required, required - steps)


# ------------------------------------------------------------------ m4: bounded harness


def test_m4_bounded_reader_fails_a_silent_process_quickly_and_cleans_up():
    import time

    from tests.p5_mcp_support import read_json_lines_until, stop_process

    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    started = time.monotonic()
    messages, found = read_json_lines_until(process, 9, 1.5)
    elapsed = time.monotonic() - started
    stop_process(process)
    assert found is False and messages == [] and elapsed < 5
    assert process.poll() is not None, "the silent process must be terminated and reaped"


def test_m4_bounded_reader_finds_the_wanted_id_and_stops_at_eof():
    from tests.p5_mcp_support import read_json_lines_until, stop_process

    code = "import sys, json\nprint(json.dumps({'id': 1}), flush=True)\nprint(json.dumps({'id': 9, 'result': 1}), flush=True)\nimport time; time.sleep(60)"
    process = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    messages, found = read_json_lines_until(process, 9, 20.0)
    stop_process(process)
    assert found and [m["id"] for m in messages] == [1, 9]
    process = subprocess.Popen([sys.executable, "-c", "print('{\"id\": 2}')"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    messages, found = read_json_lines_until(process, 9, 20.0)
    stop_process(process)
    assert found is False and [m["id"] for m in messages] == [2]


def test_m4_raw_session_has_a_real_deadline(tmp_path, monkeypatch):
    import time

    from tests import p5_mcp_support

    monkeypatch.setattr(p5_mcp_support, "server_command", lambda: (sys.executable, ["-c", "import time; time.sleep(120)", "--"]))
    started = time.monotonic()
    with pytest.raises(AssertionError, match="deadline"):
        p5_mcp_support.raw_session(tmp_path, [{"jsonrpc": "2.0", "id": 1, "method": "ping"}], timeout=2.0)
    assert time.monotonic() - started < 15


# ------------------------------------------------------------------ m6: documentation facts


def test_m6_quickstart_states_which_commands_take_json():
    text = (ROOT / "docs" / "guides" / "QUICKSTART.md").read_text()
    assert "`mda import` has no `--json`" in text and "always prints one JSON document" in text
    assert "Add `--json` to any command" not in text
    from mini_data_agent.app.cli import main

    assert main(["import", "--json"]) == 2


def test_migration_guide_documents_the_legacy_gate():
    text = (ROOT / "docs" / "guides" / "SECURITY_AND_CONFIG.md").read_text()
    for needle in ("workspace_insecure", "chmod 700", "install -m 600", "fixture", "never overwrites"):
        assert needle in text, needle
