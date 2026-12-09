"""MDA-02-R R05: one absolute deadline per application operation.

Reproduces the reviewer's two-batch case in real time, then covers a batch that runs past the deadline, the statistics
stage, a slow third-party computation, a model call near the deadline and a normal control. No real model call is made.

MDA-02-RF3: third-party work runs in an isolated child process, so the former in-process monkeypatches (a slow ``run_gx_asset``
or SciPy call in a daemon thread) are replaced by faults injected into the real library call INSIDE the child
(``iso_child.py``), with process-level evidence: the child pid is gone and reaped, its private directory is removed, the
parent's stdout/stderr are untouched, no worker accumulates and no late value is accepted.
"""

from __future__ import annotations

import fcntl
import json
import os
import sys
import tempfile
import threading
import time

import pytest

from mini_data_agent.app import isolated as isolated_module
from mini_data_agent.app.deadline import Deadline, DeadlineExpired
from mini_data_agent.app.isolated import IsolatedError, IsolatedWorker, active_workers
from mini_data_agent.app.ledger import AttemptLedger
from mini_data_agent.app.session import AppSession
from mini_data_agent.pro import analysis_def, diagnosis, domains, quality, sql_advisor
from mini_data_agent.pro import model as pro_model
from mini_data_agent.pro import query as query_module
from mini_data_agent.pro.query import GovernedQuery, Statement
from mini_data_agent.pro.quality import load_scope
from tests.mda02.support import child_events, inject_child, modes, process_exists, requires_pro, tree_hashes
from tests.mda02.variant import build_variant

pytestmark = requires_pro

SELECT = "SELECT COUNT(*) AS n FROM main.orders"


@pytest.fixture(scope="module")
def v(shared):
    return build_variant(shared / "variant-deadline")


def test_the_reviewer_two_batch_case_second_batch_is_refused_after_the_shared_deadline(v):
    session = AppSession.open(v.workspace, budget={"max_rows": 1000, "run_deadline_s": 2.5, "query_timeout_ms": 100})
    query = GovernedQuery(session)
    first = query.run_one(Statement(SELECT, label="first"))
    time.sleep(2.6)  # the operation deadline (2.5 s) has passed
    second = query.run_one(Statement(SELECT, label="second"))
    assert first.status in ("ok", "budget_exhausted")  # the first batch may itself be refused on a very slow machine
    assert second.status == "budget_exhausted" and second.code == "deadline"
    assert query.tasks and len(query.tasks) <= 1  # no second kernel task was started
    ledger = query.ledger()
    assert ledger["deadline"]["expired"] is True and ledger["deadline"]["limit_s"] == 2.5


def test_a_fresh_governed_query_does_not_reset_a_shared_deadline(v):
    session = v.session()
    deadline = Deadline(30.0)
    first = GovernedQuery(session, deadline=deadline)
    assert first.run_one(Statement(SELECT)).status == "ok"
    deadline._end = time.monotonic() - 1  # the operation's time is over
    second = GovernedQuery(session, deadline=deadline)  # a new query object for the same operation
    out = second.run_one(Statement(SELECT))
    assert out.status == "budget_exhausted" and out.code == "deadline" and second.tasks == []


@pytest.mark.parametrize("pause,exhausted", [(2.2, True), (0.3, False)])
def test_a_batch_that_outlasts_the_deadline_stops_the_remaining_statements(v, monkeypatch, pause, exhausted):
    """Same-batch exhaustion (pause 2.2 s per statement against a 6 s deadline) and the normal control (0.3 s)."""

    session = AppSession.open(v.workspace, budget={"max_rows": 1000, "run_deadline_s": 6.0})
    query = GovernedQuery(session)
    real = query_module.dispatch_tool

    def slow(state, call_id, tool, arguments):
        out = real(state, call_id, tool, arguments)
        time.sleep(pause)
        return out

    monkeypatch.setattr(query_module, "dispatch_tool", slow)
    started = time.monotonic()
    outcomes = query.run([Statement(SELECT, label=f"s{i}") for i in range(5)])
    elapsed = time.monotonic() - started
    monkeypatch.undo()
    if exhausted:
        # The kernel stops the task at its deadline: nothing from the unfinished batch is evidence, and later statements never start.
        assert not any(o.status == "ok" for o in outcomes)
        assert any(o.status == "budget_exhausted" for o in outcomes) and {o.code for o in outcomes if o.status == "run_error"} <= {"task_not_published"}
        assert elapsed < 6.0 + 3.0  # bounded by the operation deadline plus the kernel's cleanup allowance, not 5 x 2.2 s of work
        assert query.deadline.as_dict()["expired"] is True
        after = query.run_one(Statement(SELECT, label="after"))
        assert after.status == "budget_exhausted" and after.code == "deadline"
    else:
        assert [o.status for o in outcomes] == ["ok"] * 5 and query.deadline.as_dict()["expired"] is False


def test_control_normal_operations_use_the_clock_without_expiring(v):
    session = v.session()
    query = GovernedQuery(session)
    for _ in range(4):
        assert query.run_one(Statement(SELECT)).status == "ok"
    assert query.ledger()["deadline"]["expired"] is False and query.deadline.limit_s == float(session.config.budget.run_deadline_s) <= 90.0


def test_the_deadline_never_exceeds_the_session_ceiling(v):
    assert Deadline.for_session(v.session()).limit_s <= 90.0


# ------------------------------------------------------------------ RF3: terminable, reaped third-party execution


def kill_evidence(events):
    """Every child the run started: pid gone (killed and reaped, not a zombie) and its private tmp directory removed."""

    pids = {e["pid"] for e in events} | {e["grandchild"] for e in events if "grandchild" in e}
    tmps = {e["tmp"] for e in events if e.get("tmp")}
    return {pid for pid in pids if process_exists(pid)}, {t for t in tmps if os.path.exists(t)}


def quality_run(shared, name, deadline):
    from tests.mda02.support import build

    built = build(shared, "retail_sales", "dq", name=name, per_day=30)
    session = built.session()
    ruleset = quality.ruleset_from_document(session, domains.quality_rules("retail_sales"))
    return built, ruleset, deadline


def test_rf3_an_actual_great_expectations_stall_is_killed_reaped_and_leaves_the_parent_streams_alone(shared, monkeypatch, tmp_path, capfd):
    """The reviewer's counterexample: GX validation stalls at the deadline. The parent's stdout/stderr must stay its own."""

    built, ruleset, _ = quality_run(shared, "rf3-gx", None)
    ok = quality.run_quality(built.session(), ruleset, persist=False)  # warm control: real GX, real result
    assert ok["status"] == "completed" and ok["third_party"]["main.orders"]["status"] == "completed" and ok["deadline"]["expired"] is False
    log = inject_child(monkeypatch, tmp_path, "stall_gx")
    out_before, err_before = sys.stdout, sys.stderr
    capfd.readouterr()
    started = time.monotonic()
    report = quality.run_quality(built.session(), ruleset, persist=False, deadline=Deadline(9.0))
    elapsed = time.monotonic() - started
    print("PARENT_OUTPUT_AFTER_TIMEOUT")
    print("PARENT_ERROR_AFTER_TIMEOUT", file=sys.stderr)
    seen = capfd.readouterr()
    # the parent's streams are untouched: its own marker reaches its own fd, and no child text reached it
    assert sys.stdout is out_before and sys.stderr is err_before
    assert "PARENT_OUTPUT_AFTER_TIMEOUT" in seen.out and "PARENT_ERROR_AFTER_TIMEOUT" in seen.err
    assert report["status"] == "budget_exhausted" and report["verdict"] in ("rule_failed", "incomplete") and report["deadline"]["expired"] is True
    assert report["third_party"]["main.orders"]["status"] == "incomplete" and "terminated" in report["third_party"]["main.orders"]["reason"]
    assert elapsed < 9.0 + 3.0  # bounded by the deadline plus the reaping
    events = child_events(log)
    assert any(e["event"] == "in_validate" for e in events)  # it really was inside Batch.validate
    assert kill_evidence(events) == (set(), set()) and active_workers() == 0
    after_run = (tree_hashes(built.workspace), modes(built.workspace))
    time.sleep(2.0)  # whatever the stalled work might still have written would land now
    assert (tree_hashes(built.workspace), modes(built.workspace)) == after_run  # no late evidence, file or permission change in the workspace


def test_rf3_the_stalled_work_cannot_publish_late_even_if_it_would_have_finished(shared, monkeypatch, tmp_path):
    built, ruleset, _ = quality_run(shared, "rf3-gx-late", None)
    inject_child(monkeypatch, tmp_path, "stall_gx")
    report = quality.run_quality(built.session(), ruleset, persist=True, deadline=Deadline(9.0))
    stored = sorted((built.workspace / "pro" / "reports").glob("*.json")) if (built.workspace / "pro" / "reports").exists() else []
    time.sleep(1.5)  # a late result, had there been one, would land now
    assert sorted((built.workspace / "pro" / "reports").glob("*.json")) == stored and report["status"] == "budget_exhausted"
    assert [p.name for p in stored] == [f"{report['report_name']}.json"]  # exactly the one partial report; nothing else was written


def test_rf3_twelve_consecutive_faults_leave_no_worker_thread_or_file_behind(monkeypatch, tmp_path):
    from mini_data_agent.app.isolated import IsolatedError  # noqa: F401

    log = inject_child(monkeypatch, tmp_path, "stall_start")
    threads_before = threading.active_count()
    for index in range(12):
        with pytest.raises(DeadlineExpired):
            with IsolatedWorker(Deadline(0.4), "statistics") as worker:
                worker.call("stats.rate_change", {"bad_ref": 1, "n_ref": 10, "bad_tgt": 2, "n_tgt": 10})
        assert active_workers() == 0, f"worker alive after fault {index + 1}"
    events = [e for e in child_events(log) if e["event"] == "start"]
    assert len(events) == 12 and len({e["pid"] for e in events}) == 12  # twelve distinct children were really started
    assert kill_evidence(events) == (set(), set())
    assert threading.active_count() <= threads_before  # nothing accumulates in the parent either


def test_rf3_the_whole_process_group_is_killed_including_grandchildren(shared, monkeypatch, tmp_path):
    built, ruleset, _ = quality_run(shared, "rf3-hog", None)
    log = inject_child(monkeypatch, tmp_path, "hog")
    report = quality.run_quality(built.session(), ruleset, persist=False, deadline=Deadline(9.0))
    events = child_events(log)
    assert any("grandchild" in e for e in events) and report["status"] == "budget_exhausted"
    assert kill_evidence(events) == (set(), set())


def test_rf3_a_statistics_stall_gives_a_partial_diagnosis_and_a_dead_child(shared, monkeypatch, tmp_path):
    from tests.mda02.support import build

    built = build(shared, "retail_sales", "volume_drop", name="rf3-volume")
    definition = analysis_def.parse_analysis(domains.analysis_definition("retail_sales"), load_scope(built.session()))
    ref, tgt = analysis_def.parse_window("2026-03-01:2026-03-14"), analysis_def.parse_window("2026-03-15:2026-03-28")
    ok = diagnosis.run_diagnosis(built.session(), definition, ref, tgt, persist=False)  # control: the same run completes
    assert ok["status"] == "completed" and ok["deadline"]["expired"] is False and ok["facts"]["change"] < 0
    log = inject_child(monkeypatch, tmp_path, "stall_stats")
    started = time.monotonic()
    report = diagnosis.run_diagnosis(built.session(), definition, ref, tgt, persist=False, deadline=Deadline(8.0))
    assert time.monotonic() - started < 8.0 + 3.0
    assert report["status"] == "budget_exhausted" and report["verdict"] == "not_completed" and report.get("partial") is True
    assert not report.get("hypotheses") and not report.get("statistics")
    assert kill_evidence(child_events(log)) == (set(), set()) and active_workers() == 0


def test_rf3_a_value_that_completes_after_the_absolute_deadline_is_rejected(monkeypatch):
    """Completion race: the child answers, but the clock is past the deadline when the parent would accept the value."""

    class Clock:
        now = 0.0

        def __call__(self):
            return self.now

    clock = Clock()
    deadline = Deadline(1.0, clock=clock)
    real = IsolatedWorker._exchange

    def late(self, line):
        raw = real(self, line)
        clock.now = 2.0  # the value arrived, and the absolute deadline passed in the meantime
        return raw

    monkeypatch.setattr(IsolatedWorker, "_exchange", late)
    with IsolatedWorker(deadline, "statistics") as worker:
        with pytest.raises(DeadlineExpired):
            worker.call("stats.rate_change", {"bad_ref": 1, "n_ref": 100, "bad_tgt": 9, "n_tgt": 100})
    assert deadline.expired_at == "statistics" and deadline.as_dict()["expired"] is True and active_workers() == 0
    # control: the same call with time left returns the value
    monkeypatch.undo()
    with IsolatedWorker(Deadline(20.0), "statistics") as worker:
        value = worker.call("stats.rate_change", {"bad_ref": 1, "n_ref": 100, "bad_tgt": 9, "n_tgt": 100})
    assert value["applicable"] is True and value["p_value"] == pytest.approx(0.018487679877476362)


def test_rf3_no_report_is_completed_after_the_deadline_even_when_all_work_finished(v):
    class Clock:
        now = 0.0

        def __call__(self):
            return self.now

    clock = Clock()
    deadline = Deadline(60.0, clock=clock)
    real = GovernedQuery._run_batch
    count = []

    def stepping(self, statements):
        out = real(self, statements)
        count.append(1)
        if len(count) == 2:
            clock.now = 61.0  # the clock passes the deadline after the last batch that was started in time
        return out

    GovernedQuery._run_batch = stepping
    try:
        report = sql_advisor.run_advisor(v.session(), "SELECT COUNT(*) AS n FROM main.orders", persist=False, deadline=deadline, measure=False)
    finally:
        GovernedQuery._run_batch = real
    assert report["status"] == "budget_exhausted" and report["deadline"]["expired"] is True and report["recommendation"]["action"] == "keep_original"


def test_rf3_the_child_gets_no_credentials_no_workspace_path_and_a_private_directory(shared, monkeypatch, tmp_path):
    monkeypatch.setenv("MDA_MODEL_API_KEY", "synthetic-secret-key")
    monkeypatch.setenv("MDA_MODEL_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("MDA_MODEL", "some-model")
    monkeypatch.setenv("SERVICE_PASSWORD", "synthetic-password")
    log = inject_child(monkeypatch, tmp_path, "dump_env")
    with IsolatedWorker(Deadline(30.0), "statistics") as worker:
        worker.call("stats.rate_change", {"bad_ref": 1, "n_ref": 10, "bad_tgt": 2, "n_tgt": 10})
        pid = worker.pid()
    (event,) = [e for e in child_events(log) if e["event"] == "env"]
    keys = set(event["env_keys"])
    assert not {"MDA_MODEL_API_KEY", "MDA_MODEL_BASE_URL", "MDA_MODEL", "SERVICE_PASSWORD"} & keys
    assert event["home"] == event["tmpdir"] == event["cwd"] == event["tmp"] and event["tmp"].startswith(tempfile.gettempdir())
    assert "GX_ANALYTICS_ENABLED" in keys and event["pid"] == pid and not os.path.exists(event["tmp"])


def test_rf3_a_malformed_reply_oversized_input_unknown_operation_and_the_worker_cap_fail_closed(monkeypatch, tmp_path):
    with IsolatedWorker(Deadline(20.0), "x") as worker:
        with pytest.raises(IsolatedError) as caught:
            worker.call("os.system", {"command": "id"})  # not an allowed operation: never sent
        assert caught.value.code == "operation_not_allowed" and worker.pid() is None
        with pytest.raises(IsolatedError) as caught:
            worker.call("stats.window_compare", {"reference": [0.0] * (isolated_module.MAX_REQUEST_BYTES // 2), "target": [0.0] * (isolated_module.MAX_REQUEST_BYTES // 2)})
        assert caught.value.code == "request_too_large" and worker.pid() is None
        with pytest.raises(IsolatedError) as caught:
            worker.call("stats.rate_change", {"bad_ref": float("nan"), "n_ref": 1, "bad_tgt": 1, "n_tgt": 1})
        assert caught.value.code == "request_invalid"
    inject_child(monkeypatch, tmp_path, "garbage")
    with IsolatedWorker(Deadline(20.0), "x") as worker:
        with pytest.raises(IsolatedError) as caught:
            worker.call("stats.rate_change", {"bad_ref": 1, "n_ref": 10, "bad_tgt": 2, "n_tgt": 10})
        assert caught.value.code == "reply_invalid" and worker.pid() is None  # closed on the spot
    assert active_workers() == 0
    # an error inside the child is reported as a stable code and does not kill the worker
    monkeypatch.undo()
    with IsolatedWorker(Deadline(20.0), "x") as worker:
        with pytest.raises(IsolatedError) as caught:
            worker.call("stats.rate_change", {"bad_ref": 1, "unexpected": 2})
        assert caught.value.code == "raised"
        assert worker.call("stats.rate_change", {"bad_ref": 1, "n_ref": 10, "bad_tgt": 2, "n_tgt": 10})["applicable"] is True


def test_rf3_at_most_max_active_workers_exist_and_the_next_one_fails_closed(monkeypatch):
    monkeypatch.setattr(isolated_module, "_slots", threading.BoundedSemaphore(2))
    workers = [IsolatedWorker(Deadline(30.0), "x") for _ in range(3)]
    try:
        for worker in workers[:2]:
            worker.call("stats.rate_change", {"bad_ref": 1, "n_ref": 10, "bad_tgt": 2, "n_tgt": 10})
        assert active_workers() == 2
        with pytest.raises(IsolatedError) as caught:
            workers[2].call("stats.rate_change", {"bad_ref": 1, "n_ref": 10, "bad_tgt": 2, "n_tgt": 10})
        assert caught.value.code == "worker_limit" and workers[2].pid() is None
    finally:
        for worker in workers:
            worker.close()
    assert active_workers() == 0
    with IsolatedWorker(Deadline(30.0), "x") as again:  # a slot is free again after the others closed
        assert again.call("stats.rate_change", {"bad_ref": 1, "n_ref": 10, "bad_tgt": 2, "n_tgt": 10})["applicable"] is True


def test_rf3_the_child_writes_only_to_its_private_directory_and_the_diagnostic_noise_stays_in_the_child(shared, monkeypatch, tmp_path, capfd):
    built, ruleset, _ = quality_run(shared, "rf3-noise", None)
    log = inject_child(monkeypatch, tmp_path, "noise")
    capfd.readouterr()
    report = quality.run_quality(built.session(), ruleset, persist=False)
    seen = capfd.readouterr()
    assert report["status"] == "completed" and report["third_party"]["main.orders"]["status"] == "completed"
    assert "CHILD_STDOUT_NOISE" not in seen.out + seen.err and "CHILD_STDERR_NOISE" not in seen.out + seen.err
    assert kill_evidence(child_events(log)) == (set(), set())


# ------------------------------------------------------------------ RF3: admission and completion around the model call


def test_rf3_a_ledger_lock_held_past_the_deadline_means_no_transport_call_and_no_reservation(tmp_path, monkeypatch):
    """The reviewer's counterexample: lock delayed 1.5 s, deadline 1.2 s. The fake transport must not be called."""

    monkeypatch.setenv("MDA_MODEL_API_KEY", "test-key-not-real")
    monkeypatch.setenv("MDA_MODEL_BASE_URL", "http://127.0.0.1:9/v1")
    directory = tmp_path / "state"
    directory.mkdir(mode=0o700)
    path = directory / "ledger.jsonl"
    holder = os.open(directory / "ledger.jsonl.lock", os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(holder, fcntl.LOCK_EX)

    def release():
        threading.Event().wait(1.5)
        fcntl.flock(holder, fcntl.LOCK_UN)

    thread = threading.Thread(target=release)
    calls = []

    class Fake:
        def exchange(self, **kw):
            calls.append(kw)
            return 200, b"{}"

    thread.start()
    try:
        started = time.monotonic()
        result = pro_model.request("t", {"a": 1}, lambda r: ([], 0), mode="real", model="m", accept_egress=True, ledger=AttemptLedger(path), transport=Fake(), deadline=Deadline(1.2))
        elapsed = time.monotonic() - started
    finally:
        thread.join(5)
        os.close(holder)
    assert result.status == "budget_exhausted" and "waiting for the attempt ledger" in result.reason and result.model_calls == 0
    assert calls == [] and elapsed < 1.2  # gave up at the deadline margin, not when the lock came free
    assert not path.exists() or path.read_text() == ""  # nothing was reserved
    # control: no contention, enough time: the call is made and counted once
    ok = pro_model.request("t", {"a": 1}, lambda r: ([{"x": 1}], 0), mode="real", model="m", accept_egress=True, ledger=AttemptLedger(path), transport=FakeReply(), deadline=Deadline(30.0))
    assert ok.status == "needs_verification" or ok.status == "completed"
    assert AttemptLedger(path).used() == (1, {"m": 1})


class FakeReply:
    reply = json.dumps({"choices": [{"message": {"content": json.dumps({"proposals": [{"x": 1}]})}}]}).encode()

    def __init__(self, delay: float = 0.0) -> None:
        self.delay, self.calls = delay, 0

    def exchange(self, **_kw):
        self.calls += 1
        time.sleep(self.delay)
        return 200, self.reply


def test_rf3_a_reply_that_arrives_after_the_deadline_is_discarded_but_the_attempt_stays_counted(tmp_path, monkeypatch):
    monkeypatch.setenv("MDA_MODEL_API_KEY", "test-key-not-real")
    monkeypatch.setenv("MDA_MODEL_BASE_URL", "http://127.0.0.1:9/v1")
    directory = tmp_path / "state"
    directory.mkdir(mode=0o700)
    ledger = AttemptLedger(directory / "ledger.jsonl")
    transport = FakeReply(delay=2.2)
    result = pro_model.request("t", {"a": 1}, lambda r: ([{"x": 1}], 0), mode="real", model="m", accept_egress=True, ledger=ledger, transport=transport, deadline=Deadline(2.0))
    assert transport.calls == 1 and result.status == "budget_exhausted" and result.items == [] and "after the operation deadline" in result.reason
    assert ledger.used() == (1, {"m": 1})  # started, so counted, once


def test_rf3_the_reservation_is_kept_when_time_runs_out_between_the_reservation_and_the_call(tmp_path, monkeypatch):
    monkeypatch.setenv("MDA_MODEL_API_KEY", "test-key-not-real")
    monkeypatch.setenv("MDA_MODEL_BASE_URL", "http://127.0.0.1:9/v1")
    directory = tmp_path / "state"
    directory.mkdir(mode=0o700)
    ledger = AttemptLedger(directory / "ledger.jsonl")
    clock = type("C", (), {"now": 0.0, "__call__": lambda self: self.now})()
    deadline = Deadline(10.0, clock=clock)
    real = AttemptLedger.reserve

    def slow_reserve(self, *a, **k):
        reservation = real(self, *a, **k)
        clock.now = 9.8  # the durable write took until the deadline margin
        return reservation

    monkeypatch.setattr(AttemptLedger, "reserve", slow_reserve)
    transport = FakeReply()
    result = pro_model.request("t", {"a": 1}, lambda r: ([{"x": 1}], 0), mode="real", model="m", accept_egress=True, ledger=ledger, transport=transport, deadline=deadline)
    assert transport.calls == 0 and result.status == "budget_exhausted" and "stays counted" in result.reason
    assert ledger.used() == (1, {"m": 1}) and [x["kind"] for x in map(json.loads, ledger.path.read_text().splitlines())] == ["reserve", "settle"]  # once, no double count, not released


def test_rf3_plan_query_is_clamped_by_the_operation_deadline(v):
    """The reviewer's plan-timeout case: a heavy EXPLAIN ANALYZE under run_deadline 3 s with a nominal 5 s query timeout."""

    session = AppSession.open(v.workspace, budget={"max_rows": 1000, "query_timeout_ms": 5000, "run_deadline_s": 3.0})
    query = GovernedQuery(session, kind=query_module.KIND_ADVISOR)
    sql = "SELECT SUM(a.id * b.id * c.id) AS n FROM main.checks AS a CROSS JOIN main.checks AS b CROSS JOIN main.checks AS c"
    started = time.monotonic()
    out = query.run_one(Statement(sql, tool="plan_query", mode="analyze"))
    assert time.monotonic() - started < 3.0 + 1.5
    assert out.status != "ok" and out.evidence_id is None


def test_a_model_call_is_refused_without_reserving_when_the_deadline_leaves_no_time(tmp_path, monkeypatch):
    monkeypatch.setenv("MDA_MODEL_API_KEY", "test-key-not-real")
    monkeypatch.setenv("MDA_MODEL_BASE_URL", "http://127.0.0.1:9/v1")
    from mini_data_agent.app.ledger import AttemptLedger

    directory = tmp_path / "state"
    directory.mkdir(mode=0o700)
    ledger = AttemptLedger(directory / "ledger.jsonl")

    class Boom:
        def exchange(self, **_kw):  # pragma: no cover
            raise AssertionError("no transport call may happen")

    result = pro_model.request("t", {"a": 1}, lambda r: ([], 0), mode="real", model="m", accept_egress=True, ledger=ledger, transport=Boom(), deadline=Deadline(0.3))
    assert result.status == "budget_exhausted" and "no attempt was reserved" in result.reason
    assert not (directory / "ledger.jsonl").exists()


def test_a_model_call_timeout_is_capped_by_the_remaining_operation_time(tmp_path, monkeypatch):
    monkeypatch.setenv("MDA_MODEL_API_KEY", "test-key-not-real")
    monkeypatch.setenv("MDA_MODEL_BASE_URL", "http://127.0.0.1:9/v1")
    from mini_data_agent.app.ledger import AttemptLedger

    directory = tmp_path / "state"
    directory.mkdir(mode=0o700)
    seen = {}

    class Spy:
        def exchange(self, **kw):
            seen.update(kw)
            raise TimeoutError

    result = pro_model.request("t", {"a": 1}, lambda r: ([], 0), mode="real", model="m", accept_egress=True, ledger=AttemptLedger(directory / "ledger.jsonl"), transport=Spy(), deadline=Deadline(10.0))
    assert seen["timeout_s"] <= 9.5 and result.status == "run_error" and result.reason == "provider_timeout"


def test_drafts_and_imports_refuse_to_start_after_the_deadline_and_map_to_exit_code_4(v):
    from mini_data_agent.app import AppError
    from mini_data_agent.app import cli as app_cli
    from mini_data_agent.pro import quality_draft
    from mini_data_agent.pro import semantic_assistant as sa
    from mini_data_agent.pro.cli import proposal_status_code

    spent = Deadline(0.0)
    with pytest.raises(AppError) as caught:
        sa.from_metricflow(v.session(), domains.metricflow_yaml("retail_sales"), semantic_id="late", store=False, deadline=spent)
    assert caught.value.code == "deadline_exceeded" and app_cli._fail(caught.value) == 4
    with pytest.raises(AppError) as caught:
        quality_draft.draft_rules(v.session(), "ids are unique", store=False, deadline=Deadline(0.0))
    assert caught.value.code == "deadline_exceeded"
    with pytest.raises(AppError) as caught:
        sa.propose(v.session(), "order amounts", store=False, deadline=Deadline(0.0))
    assert caught.value.code == "deadline_exceeded"
    assert proposal_status_code(pro_model.Proposals("budget_exhausted", "real model x", "real")) == 4
    assert proposal_status_code(pro_model.Proposals("completed", "real model x", "real")) is None
    # normal control: the same draft with the normal deadline works
    assert sa.from_metricflow(v.session(), domains.metricflow_yaml("retail_sales"), semantic_id="ok", store=False)["kernel_validation"] == {"valid": True}


def test_rf3_when_no_worker_slot_is_free_every_application_fails_closed_without_a_guess(shared, monkeypatch):
    """No free worker: diagnosis reports run_error without statistics, quality marks the third-party run as an error, the import is refused."""

    from mini_data_agent.app import AppError
    from mini_data_agent.pro import semantic_assistant as sa
    from tests.mda02.support import build

    built = build(shared, "retail_sales", "volume_drop", name="rf3-cap")
    definition = analysis_def.parse_analysis(domains.analysis_definition("retail_sales"), load_scope(built.session()))
    ref, tgt = analysis_def.parse_window("2026-03-01:2026-03-14"), analysis_def.parse_window("2026-03-15:2026-03-28")
    full = threading.BoundedSemaphore(1)
    full.acquire()
    monkeypatch.setattr(isolated_module, "_slots", full)  # the cap is reached: no slot left
    report = diagnosis.run_diagnosis(built.session(), definition, ref, tgt, persist=False)
    assert report["status"] == "run_error" and report["verdict"] == "not_completed" and "worker_limit" in report["reason"]
    assert not report.get("statistics") and not report.get("hypotheses")
    dq = build(shared, "retail_sales", "dq", name="rf3-cap-dq", per_day=30)
    session = dq.session()
    quality_report = quality.run_quality(session, quality.ruleset_from_document(session, domains.quality_rules("retail_sales")), persist=False)
    assert quality_report["third_party"]["main.orders"]["status"] == "error" and "worker_limit" in quality_report["third_party"]["main.orders"]["reason"]
    assert {r["executor"] for r in quality_report["rules"]} == {"duckdb_gateway"}  # the exact governed counts still decide; the third party only cross-checks
    with pytest.raises(AppError) as caught:
        sa.from_metricflow(built.session(), domains.metricflow_yaml("retail_sales"), semantic_id="x", store=False)
    assert caught.value.code == "import_unavailable"
    assert active_workers() == 0
