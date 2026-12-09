"""MDA-02-R R04: the attempt budget is reserved atomically before any model call, in both entry points.

No real provider is used: every transport here is a local fake. Real model calls in this file: 0.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import threading
from pathlib import Path

import pytest

from mini_data_agent.app import runner
from mini_data_agent.app.ledger import AttemptLedger, LedgerBlocked, LedgerError
from mini_data_agent.app.runner import HybridRequest, run_hybrid
from mini_data_agent.pro import model as pro_model
from tests.mda02.support import requires_pro
from tests.mda02.variant import build_variant

pytestmark = requires_pro

REPLY = json.dumps({"choices": [{"message": {"content": json.dumps({"proposals": [{"x": 1}]})}}], "usage": {"total_tokens": 7}}).encode()


class FakeTransport:
    def __init__(self, hook=None) -> None:
        self.calls = 0
        self.lock = threading.Lock()
        self.hook = hook

    def exchange(self, **_kw):
        with self.lock:
            self.calls += 1
        if self.hook:
            self.hook()
        return 200, REPLY


def accept_all(reply):
    return list(reply.get("proposals") or []), 0


@pytest.fixture(autouse=True)
def provider_env(monkeypatch):
    monkeypatch.setenv("MDA_MODEL_API_KEY", "test-key-not-real")
    monkeypatch.setenv("MDA_MODEL_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.delenv("MDA_MODEL_ATTEMPT_CAP", raising=False)
    monkeypatch.delenv("MDA_MODEL_TOTAL_CAP", raising=False)


def call(ledger, transport, model="m1", task="t"):
    return pro_model.request(task, {"a": 1}, accept_all, mode="real", model=model, accept_egress=True, ledger=ledger, transport=transport)


def lines(path: Path) -> list[dict]:
    return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []


def private_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "state"
    directory.mkdir(mode=0o700)
    return directory


# ------------------------------------------------------------------ order, atomicity, concurrency


def test_the_attempt_is_durably_reserved_before_the_transport_is_called(tmp_path):
    path = private_dir(tmp_path) / "ledger.jsonl"
    seen = {}

    def hook():
        seen["lines"] = lines(path)

    transport = FakeTransport(hook)
    result = call(AttemptLedger(path), transport)
    assert result.status == "completed" and transport.calls == 1
    assert [x["kind"] for x in seen["lines"]] == ["reserve"]  # already on disk while the call was in flight
    assert [x["kind"] for x in lines(path)] == ["reserve", "settle"]
    assert oct(path.stat().st_mode & 0o777) == "0o600" and oct(path.parent.stat().st_mode & 0o777) == "0o700"
    assert "test-key" not in path.read_text()


def test_the_pro_path_keeps_a_completed_attempt_counted(tmp_path):
    ledger = AttemptLedger(private_dir(tmp_path) / "ledger.jsonl", 3, 3)
    for _ in range(3):
        assert call(ledger, FakeTransport()).status == "completed"
    assert ledger.used() == (3, {"m1": 3})  # settlement does not credit a pro-path attempt back
    blocked = call(ledger, FakeTransport())
    assert blocked.status == "BLOCKED" and "no call was made" in blocked.reason


def race(ledger_factory, workers, target):
    barrier = threading.Barrier(workers)
    results = [None] * workers

    def work(i):
        barrier.wait()
        results[i] = target(i, ledger_factory())

    threads = [threading.Thread(target=work, args=(i,)) for i in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    return results


def test_concurrent_callers_with_a_cap_of_one_make_exactly_one_call(tmp_path):
    path = private_dir(tmp_path) / "ledger.jsonl"
    transport = FakeTransport(lambda: threading.Event().wait(0.05))
    results = race(lambda: AttemptLedger(path, 1, 1), 8, lambda i, ledger: call(ledger, transport))
    assert transport.calls == 1
    assert sorted(r.status for r in results) == ["BLOCKED"] * 7 + ["completed"]
    assert AttemptLedger(path, 1, 1).used() == (1, {"m1": 1})


def test_default_caps_with_a_19_plus_20_seed_never_end_above_40_total_or_20_per_model(tmp_path):
    path = private_dir(tmp_path) / "ledger.jsonl"
    seed = AttemptLedger(path)
    seed.record(model="a", attempts=19, status="seed", run_status=None, tokens=None, duration_s=0.0, task="seed")
    seed.record(model="b", attempts=20, status="seed", run_status=None, tokens=None, duration_s=0.0, task="seed")
    transport = FakeTransport(lambda: threading.Event().wait(0.05))
    results = race(lambda: AttemptLedger(path), 2, lambda i, ledger: call(ledger, transport, model="a"))
    assert transport.calls == 1 and sorted(r.status for r in results) == ["BLOCKED", "completed"]
    total, per_model = AttemptLedger(path).used()
    assert (total, per_model) == (40, {"a": 20, "b": 20})  # the reviewer's check-then-record race ended at 21 and 41


CHILD = textwrap.dedent(
    """
    import json, os, sys, time
    from pathlib import Path
    from mini_data_agent.app.ledger import AttemptLedger
    from mini_data_agent.pro import model as m

    path, marker_dir, cap, mode = Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3]), sys.argv[4]
    reply = json.dumps({"choices": [{"message": {"content": json.dumps({"proposals": [{"x": 1}]})}}]}).encode()

    class T:
        def exchange(self, **kw):
            (marker_dir / f"call-{os.getpid()}").write_text("1")
            if mode == "die":
                os._exit(9)  # hard interrupt after the call started: no settlement line can be written
            time.sleep(0.2)
            return 200, reply

    r = m.request("t", {"a": 1}, lambda x: (list(x.get("proposals") or []), 0), mode="real", model="m1", accept_egress=True,
                  ledger=AttemptLedger(path, cap, cap), transport=T())
    print(r.status)
    """
)


def child_env(tmp_path):
    env = {k: v for k, v in os.environ.items()}
    env.update(MDA_MODEL_API_KEY="test-key-not-real", MDA_MODEL_BASE_URL="http://127.0.0.1:9/v1")
    return env


def test_separate_processes_share_one_cap(tmp_path):
    path = private_dir(tmp_path) / "ledger.jsonl"
    markers = tmp_path / "markers"
    markers.mkdir()
    procs = [subprocess.Popen([sys.executable, "-c", CHILD, str(path), str(markers), "2", "ok"], stdout=subprocess.PIPE, text=True, env=child_env(tmp_path)) for _ in range(6)]
    outs = sorted(p.communicate(timeout=60)[0].strip() for p in procs)
    assert outs == ["BLOCKED"] * 4 + ["completed"] * 2
    assert len(list(markers.iterdir())) == 2
    assert AttemptLedger(path, 2, 2).used() == (2, {"m1": 2})


def test_a_hard_interrupt_after_the_call_started_stays_counted(tmp_path):
    path = private_dir(tmp_path) / "ledger.jsonl"
    markers = tmp_path / "markers"
    markers.mkdir()
    dead = subprocess.run([sys.executable, "-c", CHILD, str(path), str(markers), "1", "die"], env=child_env(tmp_path), capture_output=True, text=True, timeout=60)
    assert dead.returncode == 9 and len(list(markers.iterdir())) == 1
    assert [x["kind"] for x in lines(path)] == ["reserve"]  # reserved, never settled
    transport = FakeTransport()
    again = call(AttemptLedger(path, 1, 1), transport)
    assert again.status == "BLOCKED" and transport.calls == 0  # the interrupted attempt still counts


# ------------------------------------------------------------------ fail closed on unsafe or malformed ledgers


def good_reserve(**over):
    base = {"kind": "reserve", "id": "a" * 32, "ts": "2026-01-01T00:00:00Z", "model": "m1", "attempts": 1, "task": "t", "pid": 1}
    base.update(over)
    return base


BAD_LINES = {
    "not_json": "this is not json",
    "not_object": "[1, 2]",
    "negative_attempts": json.dumps({"model": "m1", "attempts": -5, "status": "x"}),
    "bool_attempts": json.dumps({"model": "m1", "attempts": True, "status": "x"}),
    "huge_attempts": json.dumps({"model": "m1", "attempts": 10**9, "status": "x"}),
    "unknown_field": json.dumps({"model": "m1", "attempts": 1, "surprise": 1}),
    "unknown_kind": json.dumps({"kind": "refund", "id": "a" * 32}),
    "bad_id": json.dumps(good_reserve(id="short")),
    "settle_without_reserve": json.dumps({"kind": "settle", "id": "b" * 32, "ts": "t", "actual": 0, "reliable": True, "status": "s", "run_status": None, "tokens": None, "duration_s": 0.1}),
    "reliable_actual_above_reservation": "\n".join([json.dumps(good_reserve()), json.dumps({"kind": "settle", "id": "a" * 32, "ts": "t", "actual": 5, "reliable": True, "status": "s", "run_status": None, "tokens": None, "duration_s": 0.1})]),
    "duplicate_reservation_id": "\n".join([json.dumps(good_reserve()), json.dumps(good_reserve())]),
}


@pytest.mark.parametrize("name", sorted(BAD_LINES))
def test_a_malformed_ledger_blocks_before_the_call_and_is_never_reset_or_credited(tmp_path, name):
    path = private_dir(tmp_path) / "ledger.jsonl"
    path.write_text(BAD_LINES[name] + "\n")
    os.chmod(path, 0o600)
    before = path.read_bytes()
    transport = FakeTransport()
    result = call(AttemptLedger(path), transport)
    assert result.status == "BLOCKED" and "unsafe or unusable" in result.reason and "nothing was reset" in result.reason
    assert transport.calls == 0 and path.read_bytes() == before
    with pytest.raises(LedgerError):
        AttemptLedger(path).used()


def test_unsafe_modes_symlinks_and_foreign_owners_are_refused(tmp_path, monkeypatch):
    directory = private_dir(tmp_path)
    path = directory / "ledger.jsonl"
    path.write_text(json.dumps({"model": "m1", "attempts": 1}) + "\n")
    os.chmod(path, 0o644)  # readable by others
    transport = FakeTransport()
    assert call(AttemptLedger(path), transport).status == "BLOCKED" and transport.calls == 0
    os.chmod(path, 0o600)
    assert AttemptLedger(path).used() == (1, {"m1": 1})  # fixed mode: the old legacy line is valid again
    # a symlinked ledger
    target = tmp_path / "elsewhere.jsonl"
    target.write_text("")
    os.chmod(target, 0o600)
    link = directory / "link.jsonl"
    link.symlink_to(target)
    assert call(AttemptLedger(link), transport).status == "BLOCKED" and transport.calls == 0
    # a directory open to group/other
    open_dir = tmp_path / "open"
    open_dir.mkdir()
    os.chmod(open_dir, 0o755)
    assert call(AttemptLedger(open_dir / "ledger.jsonl"), transport).status == "BLOCKED" and transport.calls == 0
    # a file that belongs to someone else
    monkeypatch.setattr("mini_data_agent.app.ledger.os.geteuid", lambda: os.stat(path).st_uid + 1)
    assert call(AttemptLedger(path), transport).status == "BLOCKED" and transport.calls == 0


def test_a_ledger_over_the_size_ceiling_is_refused(tmp_path):
    path = private_dir(tmp_path) / "ledger.jsonl"
    path.write_text("\n".join(json.dumps({"model": "m1", "attempts": 0}) for _ in range(140000)) + "\n")
    os.chmod(path, 0o600)
    assert path.stat().st_size > 4 * 1024 * 1024
    with pytest.raises(LedgerError):
        AttemptLedger(path).used()


def test_old_valid_ledgers_stay_compatible_and_caps_can_only_be_lowered(tmp_path, monkeypatch):
    path = private_dir(tmp_path) / "ledger.jsonl"
    old = [{"ts": "2026-01-01T00:00:00Z", "model": "m1", "attempts": 2, "status": "completed", "run_status": "completed", "tokens": None, "duration_s": 1.0, "task": "candidate"}]
    path.write_text("\n".join(json.dumps(x) for x in old) + "\n")
    os.chmod(path, 0o600)
    ledger = AttemptLedger(path)
    assert ledger.used() == (2, {"m1": 2}) and ledger.remaining("m1") == 18
    monkeypatch.setenv("MDA_MODEL_ATTEMPT_CAP", "1000")
    monkeypatch.setenv("MDA_MODEL_TOTAL_CAP", "1000")
    raised = AttemptLedger.from_environment()
    assert (raised.per_model_cap, raised.total_cap) == (20, 40)
    monkeypatch.setenv("MDA_MODEL_ATTEMPT_CAP", "3")
    assert AttemptLedger.from_environment().per_model_cap == 3


def test_at_most_two_models_are_used_in_a_stage(tmp_path):
    path = private_dir(tmp_path) / "ledger.jsonl"
    ledger = AttemptLedger(path)
    assert call(ledger, FakeTransport(), model="m1").status == "completed"
    assert call(ledger, FakeTransport(), model="m2").status == "completed"
    third = FakeTransport()
    blocked = call(ledger, third, model="m3")
    assert blocked.status == "BLOCKED" and "at most 2 models" in blocked.reason and third.calls == 0
    assert call(ledger, FakeTransport(), model="m2").status == "completed"  # a known model keeps working
    with pytest.raises(LedgerBlocked):
        ledger.reserve("m3", 1, task="x")


def test_settlement_never_credits_an_unreliable_or_larger_count(tmp_path):
    ledger = AttemptLedger(private_dir(tmp_path) / "ledger.jsonl", 20, 40)
    first = ledger.reserve("m1", 2, task="candidate")
    ledger.settle(first, status="run_error", run_status=None, tokens=None, duration_s=0.1)  # unknown outcome
    assert ledger.used() == (2, {"m1": 2})
    second = ledger.reserve("m1", 2, task="candidate")
    ledger.settle(second, status="completed", run_status="completed", tokens=None, duration_s=0.1, actual=1, reliable=True)
    assert ledger.used() == (3, {"m1": 3})  # a reliable smaller count gives back exactly the difference
    third = ledger.reserve("m1", 1, task="profile")
    ledger.settle(third, status="completed", run_status="completed", tokens=None, duration_s=0.1, actual=4, reliable=True)  # more than reserved: never hidden
    assert ledger.used()[0] == 3 + 1 + 3  # reserved 1, plus 3 observed beyond it


# ------------------------------------------------------------------ cross-entry (pro path and the existing app runner)


@pytest.fixture()
def workspace(tmp_path):
    return build_variant(tmp_path / "variant").workspace


def fake_kernel(monkeypatch, *, calls_reported=1, stdout=None, counter=None):
    def fake_run(*_a, **_k):
        if counter is not None:
            with counter["lock"]:
                counter["n"] += 1
            threading.Event().wait(0.05)
        out = stdout if stdout is not None else json.dumps({"status": "completed", "task_id": "t", "execution": {"model_calls": calls_reported}})
        return subprocess.CompletedProcess(args=["x"], returncode=0, stdout=out, stderr="")

    monkeypatch.setattr(runner.subprocess, "run", fake_run)


def hybrid(workspace, ledger, kind="profile"):
    return run_hybrid(HybridRequest(workspace=workspace, task_kind=kind, real=True, model="m1", accept_egress=True), ledger=ledger)


def test_runner_and_pro_path_race_on_one_ledger_for_the_last_attempt(tmp_path, workspace, monkeypatch):
    path = private_dir(tmp_path) / "ledger.jsonl"
    counter = {"n": 0, "lock": threading.Lock()}
    fake_kernel(monkeypatch, calls_reported=1, counter=counter)
    transport = FakeTransport(lambda: threading.Event().wait(0.05))

    def target(i, ledger):
        return hybrid(workspace, ledger) if i % 2 == 0 else call(ledger, transport)

    results = race(lambda: AttemptLedger(path, 1, 1), 6, target)
    started = counter["n"] + transport.calls
    assert started == 1  # exactly one real call was started across both entry points
    assert sum(1 for r in results if r.status == "BLOCKED") == 5
    assert AttemptLedger(path, 1, 1).used() == (1, {"m1": 1})


def test_runner_reserves_an_upper_bound_before_the_kernel_and_gives_back_only_a_reliable_difference(tmp_path, workspace, monkeypatch):
    ledger = AttemptLedger(private_dir(tmp_path) / "ledger.jsonl", 20, 40)
    seen = {}

    def fake_run(*_a, **_k):
        seen["during"] = ledger.used()
        return subprocess.CompletedProcess(args=["x"], returncode=0, stdout=json.dumps({"status": "completed", "execution": {"model_calls": 1}}), stderr="")

    monkeypatch.setattr(runner.subprocess, "run", fake_run)
    run = hybrid(workspace, ledger, kind="candidate")
    assert seen["during"] == (2, {"m1": 2})  # the candidate task's upper bound was already counted while the kernel ran
    assert run.status == "completed" and ledger.used() == (1, {"m1": 1})  # the kernel reported one call: one is given back
    assert [x["kind"] for x in lines(ledger.path)] == ["reserve", "settle"]


@pytest.mark.parametrize("stdout", ["not json at all", json.dumps({"status": "run_error"}), json.dumps({"status": "completed", "execution": {"model_calls": "many"}})])
def test_runner_results_that_cannot_be_trusted_keep_the_reserved_usage(tmp_path, workspace, monkeypatch, stdout):
    ledger = AttemptLedger(private_dir(tmp_path) / "ledger.jsonl", 20, 40)
    fake_kernel(monkeypatch, stdout=stdout)
    hybrid(workspace, ledger, kind="candidate")
    assert ledger.used() == (2, {"m1": 2})  # unknown actual count: nothing is released


def test_runner_interrupted_during_the_kernel_stays_counted_and_the_pro_path_sees_it(tmp_path, workspace, monkeypatch):
    ledger = AttemptLedger(private_dir(tmp_path) / "ledger.jsonl", 2, 2)

    def boom(*_a, **_k):
        raise KeyboardInterrupt

    monkeypatch.setattr(runner.subprocess, "run", boom)
    with pytest.raises(KeyboardInterrupt):
        hybrid(workspace, ledger, kind="candidate")
    assert ledger.used() == (2, {"m1": 2})
    transport = FakeTransport()
    assert call(ledger, transport).status == "BLOCKED" and transport.calls == 0


def test_runner_blocks_on_an_unsafe_ledger_without_starting_the_kernel(tmp_path, workspace, monkeypatch):
    path = private_dir(tmp_path) / "ledger.jsonl"
    path.write_text("garbage\n")
    os.chmod(path, 0o600)
    monkeypatch.setattr(runner.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(AssertionError("the kernel must not start")))
    run = hybrid(workspace, AttemptLedger(path))
    assert run.status == "BLOCKED" and "unsafe or unusable" in run.reason and path.read_text() == "garbage\n"


def test_runner_and_pro_path_use_the_same_two_model_limit(tmp_path, workspace, monkeypatch):
    ledger = AttemptLedger(private_dir(tmp_path) / "ledger.jsonl")
    fake_kernel(monkeypatch, calls_reported=1)
    assert hybrid(workspace, ledger).status == "completed"  # m1 through the runner
    assert call(ledger, FakeTransport(), model="m2").status == "completed"
    third = run_hybrid(HybridRequest(workspace=workspace, task_kind="profile", real=True, model="m3", accept_egress=True), ledger=ledger)
    assert third.status == "BLOCKED" and "models" in third.reason


def test_rf3_a_caller_whose_deadline_has_passed_reserves_nothing_and_writes_nothing(tmp_path):
    from mini_data_agent.app.ledger import LedgerDeadline

    path = private_dir(tmp_path) / "ledger.jsonl"
    ledger = AttemptLedger(path, 3, 3)
    with pytest.raises(LedgerDeadline):
        ledger.reserve("m1", 1, task="t", give_up=lambda: True)
    assert not path.exists() or path.read_text() == ""
    assert ledger.reserve("m1", 1, task="t", give_up=lambda: False).attempts == 1 and ledger.used() == (1, {"m1": 1})
    # the deadline passing while the lock is held by someone else: gives up at once, not after the 10 s lock wait
    holder = os.open(path.with_name(path.name + ".lock"), os.O_RDWR)
    import fcntl
    import time

    fcntl.flock(holder, fcntl.LOCK_EX)
    try:
        started = time.monotonic()
        with pytest.raises(LedgerDeadline):
            ledger.reserve("m1", 1, task="t", give_up=lambda: time.monotonic() - started > 0.3)
        assert time.monotonic() - started < 2.0
    finally:
        os.close(holder)
    assert ledger.used() == (1, {"m1": 1})
