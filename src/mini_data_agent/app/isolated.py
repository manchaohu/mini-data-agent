"""Controlled, terminable execution of non-preemptible third-party computation (MDA-02-RF3).

Great Expectations, SciPy, ruptures and the MetricFlow parser cannot be interrupted from inside a process. A daemon
thread that is merely abandoned keeps running, keeps process-global state (``sys.stdout``/``sys.stderr``) and
accumulates. Here that work runs in a local child process that the parent can really stop:

* one resident child per application operation, started lazily on the first call, closed when the operation ends;
* a fixed allowlist of operations (``OPERATIONS``); input and output are one JSON line each, with hard size limits;
* the child gets no database path, no workspace path, no credentials (``MDA_MODEL*`` and every secret-looking
  variable are dropped), a private temporary directory as ``HOME``, ``TMPDIR`` and working directory, no network
  analytics, resource limits (CPU seconds, address space, file size, open files, no core files) and its own
  ``stdout``/``stderr`` pipes: the parent's streams are never touched;
* the parent waits only for the time that is left on the operation deadline. At the deadline, on an oversized or
  malformed reply, or on any failure it kills the whole process group, reaps it (``wait``), closes the pipes and removes
  the temporary directory. A reply that arrives after the deadline is discarded (completion race);
* a hard cap on live children (``MAX_ACTIVE``) fails closed (``IsolatedError("worker_limit")``): there is no queue and
  no accumulation, and at most one child per operation is ever started.

This is not a sandbox against hostile code (the child runs the project's own pinned libraries on data that already
passed the gateway). It bounds time, memory, files and shared state of that work, which is what the deadline contract needs.
"""

from __future__ import annotations

import atexit
import json
import os
import selectors
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from typing import Any

from mini_data_agent.app.deadline import Deadline, DeadlineExpired
from mini_data_agent.connector import worker_environment

OPERATIONS = frozenset(
    {
        "gx_asset",
        "stats.window_compare",
        "stats.robust_anomalies",
        "stats.change_points",
        "stats.rate_change",
        "stats.mix_change",
        "metricflow_import",
    }
)
MAX_ACTIVE = 2
MAX_REQUEST_BYTES = 16 * 1024 * 1024
MAX_REPLY_BYTES = 8 * 1024 * 1024
STDERR_TAIL_BYTES = 4096
CPU_SECONDS_MARGIN = 5
CPU_SECONDS_CEILING = 120
ADDRESS_SPACE_BYTES = 6 * 1024**3
POLL_S = 0.2
CHILD_ARGV: list[str] = [sys.executable, "-m", "mini_data_agent.pro.isolated_child"]  # tests may point this at a fault-injecting wrapper

_slots = threading.BoundedSemaphore(MAX_ACTIVE)
_live: dict[int, "IsolatedWorker"] = {}
_live_lock = threading.Lock()


class IsolatedError(Exception):
    """The isolated computation failed. ``code`` is stable: worker_limit, worker_exit, reply_invalid, reply_too_large, raised, ..."""

    def __init__(self, code: str, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.details = details or {}


def active_workers() -> int:
    with _live_lock:
        return sum(1 for w in _live.values() if w.alive())


@atexit.register
def _reap_at_exit() -> None:  # pragma: no cover - process shutdown
    with _live_lock:
        workers = list(_live.values())
    for worker in workers:
        worker.close()


class _Timeout(Exception):
    pass


class IsolatedWorker:
    """One operation's resident child. Use as a context manager; ``call`` is single-threaded per worker."""

    def __init__(self, deadline: Deadline, stage: str = "third_party") -> None:
        self.deadline = deadline
        self.stage = stage
        self._proc: subprocess.Popen[bytes] | None = None
        self._tmp: str | None = None
        self._slot = False
        self._stderr_tail = b""
        self._closed = False

    # ------------------------------------------------------------ lifecycle

    def __enter__(self) -> "IsolatedWorker":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def pid(self) -> int | None:
        return None if self._proc is None else self._proc.pid

    def _start(self) -> None:
        if not _slots.acquire(blocking=False):
            raise IsolatedError("worker_limit", f"at most {MAX_ACTIVE} isolated workers may run at once; none was started")
        self._slot = True
        try:
            self._tmp = tempfile.mkdtemp(prefix="mda-iso-")
            os.chmod(self._tmp, 0o700)
            env = {k: v for k, v in worker_environment().items() if not k.startswith("MDA_MODEL")}
            env.update(
                HOME=self._tmp,
                TMPDIR=self._tmp,
                GX_ANALYTICS_ENABLED="False",
                PYTHONDONTWRITEBYTECODE="1",
                MDA_ISO_CPU_S=str(min(CPU_SECONDS_CEILING, int(self.deadline.remaining()) + CPU_SECONDS_MARGIN)),
                MDA_ISO_AS_BYTES=str(ADDRESS_SPACE_BYTES),
                MDA_ISO_TMP=self._tmp,
            )
            self._proc = subprocess.Popen(
                CHILD_ARGV,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                cwd=self._tmp,
                start_new_session=True,
                umask=0o077,
                close_fds=True,
            )
            with _live_lock:
                _live[self._proc.pid] = self
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        """Stop and reap the child, close the pipes, remove the temporary directory, free the slot. Idempotent."""

        proc, self._proc = self._proc, None
        if proc is not None:
            try:
                if proc.poll() is None:
                    try:
                        if proc.stdin is not None:
                            proc.stdin.close()  # a healthy child leaves on end of input
                    except OSError:
                        pass
                    try:
                        proc.wait(timeout=0.5)
                    except subprocess.TimeoutExpired:
                        pass
                _kill_group(proc)
            finally:
                for stream in (proc.stdin, proc.stdout, proc.stderr):
                    try:
                        if stream is not None:
                            stream.close()
                    except OSError:
                        pass
                with _live_lock:
                    _live.pop(proc.pid, None)
        if self._tmp is not None:
            shutil.rmtree(self._tmp, ignore_errors=True)
            self._tmp = None
        if self._slot:
            self._slot = False
            _slots.release()
        self._closed = True

    # ------------------------------------------------------------ the call

    def call(self, operation: str, arguments: dict[str, Any]) -> Any:
        """Run one allowed operation. Raises ``DeadlineExpired`` (work stopped, result discarded) or ``IsolatedError``."""

        if operation not in OPERATIONS:
            raise IsolatedError("operation_not_allowed", f"{operation} is not an allowed isolated operation")
        if self._closed:
            raise IsolatedError("worker_closed", "the isolated worker was closed; start a new operation")
        self.deadline.check(self.stage)
        try:
            line = json.dumps({"op": operation, "args": arguments}, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode("ascii") + b"\n"
        except (TypeError, ValueError) as exc:
            raise IsolatedError("request_invalid", "the request is not finite, plain JSON") from exc
        if len(line) > MAX_REQUEST_BYTES:
            raise IsolatedError("request_too_large", "the request exceeds the isolated input limit; nothing was started")
        if self._proc is None:
            self._start()
        try:
            raw = self._exchange(line)
        except _Timeout:
            self.deadline.note(self.stage)
            self.close()
            raise DeadlineExpired(self.stage) from None
        except IsolatedError:
            self.close()
            raise
        # Completion race: a value that arrives after the absolute deadline is never accepted or published.
        if self.deadline.expired():
            self.deadline.note(self.stage)
            self.close()
            raise DeadlineExpired(self.stage)
        try:
            reply = json.loads(raw)
        except ValueError as exc:
            self.close()
            raise IsolatedError("reply_invalid", "the isolated reply is not JSON") from exc
        if not isinstance(reply, dict) or type(reply.get("ok")) is not bool:
            self.close()
            raise IsolatedError("reply_invalid", "the isolated reply has the wrong shape")
        if reply["ok"]:
            return reply.get("value")
        error = reply.get("error") if isinstance(reply.get("error"), dict) else {}
        raise IsolatedError(str(error.get("code") or "raised"), str(error.get("type") or "error"), details={k: v for k, v in error.items() if k not in ("code",)})

    def _exchange(self, line: bytes) -> bytes:
        proc = self._proc
        assert proc is not None and proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
        selector = selectors.DefaultSelector()
        in_fd, out_fd, err_fd = proc.stdin.fileno(), proc.stdout.fileno(), proc.stderr.fileno()
        os.set_blocking(in_fd, False)
        selector.register(out_fd, selectors.EVENT_READ, "out")
        selector.register(err_fd, selectors.EVENT_READ, "err")
        selector.register(in_fd, selectors.EVENT_WRITE, "in")
        view, sent = memoryview(line), 0
        out = bytearray()
        try:
            while True:
                remaining = self.deadline.remaining()
                if remaining <= 0:
                    raise _Timeout
                for key, _mask in selector.select(timeout=min(remaining, POLL_S)):
                    if key.data == "in":
                        try:
                            sent += os.write(in_fd, view[sent : sent + 65536])
                        except BlockingIOError:
                            continue
                        except BrokenPipeError:
                            selector.unregister(in_fd)
                            continue
                        if sent >= len(line):
                            selector.unregister(in_fd)
                    elif key.data == "out":
                        chunk = os.read(out_fd, 65536)
                        if not chunk:
                            raise IsolatedError("worker_exit", "the isolated worker ended without a reply", details={"stderr_tail": self._stderr_tail.decode("utf-8", "replace")[-300:], "returncode": proc.poll()})
                        out += chunk
                        if len(out) > MAX_REPLY_BYTES:
                            raise IsolatedError("reply_too_large", "the isolated reply exceeds the output limit")
                        if out.endswith(b"\n"):
                            return bytes(out)
                    else:
                        chunk = os.read(err_fd, 65536)
                        if chunk:
                            self._stderr_tail = (self._stderr_tail + chunk)[-STDERR_TAIL_BYTES:]  # kept for diagnosis only, never forwarded
                        else:
                            selector.unregister(err_fd)
        finally:
            selector.close()


def _kill_group(proc: subprocess.Popen[bytes]) -> None:
    """SIGKILL the child's whole process group and reap it."""

    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:  # pragma: no cover - SIGKILL cannot be blocked
        proc.kill()
        proc.wait()
