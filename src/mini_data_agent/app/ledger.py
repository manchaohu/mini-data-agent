"""Attempt ledger for real model runs (MDA-01 budget control, MDA-02-R atomic reservation).

Every real model attempt is recorded here: model id, attempts, status, tokens and duration. No key,
prompt, reply or data is stored. The caps are hard:

* **Reserve before the call.** ``reserve`` takes an inter-process lock (``flock`` on a private
  ``<ledger>.lock`` file), re-reads and *strictly validates* the whole ledger, checks the per-model cap,
  the total cap and the two-model limit, appends a durable reservation line (``fsync``) and only then
  returns. The transport is called after that. If the process is killed, interrupted or the call fails,
  the reservation stays: attempts that were started are counted conservatively.
* **Settle after the call.** ``settle`` appends a settlement line. The caller says whether the actual
  attempt count is *reliable*; only a reliable, not larger actual count lowers the reserved usage
  (the existing hybrid runner reserves an upper bound and knows the real count when the kernel result
  parsed). Unknown or unreliable outcomes keep the reserved usage. Nothing is ever subtracted otherwise.
* **Fail closed.** A ledger that is a symlink, not a regular file, foreign-owned, readable by group or
  other, in a directory that is not owner-private, contains a malformed line, an unknown field, a bool,
  negative or absurd attempt count, or a settlement without a reservation is refused with a stable code.
  It is never skipped, repaired, reset or credited.

Legacy MDA-01 lines (``model``, ``attempts``, ``status`` ...) stay valid and count as before.
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import re
import stat
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from mini_data_agent.secure_fs import make_private_dir

LEDGER_ENV = "MDA_MODEL_LEDGER"
PER_MODEL_CAP_ENV = "MDA_MODEL_ATTEMPT_CAP"
TOTAL_CAP_ENV = "MDA_MODEL_TOTAL_CAP"
DEFAULT_PER_MODEL_CAP = 20
DEFAULT_TOTAL_CAP = 40
MAX_MODELS = 2
MAX_LINE_ATTEMPTS = 1000
MAX_LEDGER_BYTES = 4 * 1024 * 1024
LOCK_WAIT_S = 10.0
_MODEL = re.compile(r"^[A-Za-z0-9_.:/-]{1,128}$")
_ID = re.compile(r"^[0-9a-f]{32}$")
_LEGACY_KEYS = {"ts", "model", "attempts", "status", "run_status", "tokens", "duration_s", "task"}
_RESERVE_KEYS = {"kind", "id", "ts", "model", "attempts", "task", "pid"}
_SETTLE_KEYS = {"kind", "id", "ts", "actual", "reliable", "status", "run_status", "tokens", "duration_s"}


class LedgerError(Exception):
    """The ledger cannot be used safely. ``code`` is stable; the message holds no path or data."""

    def __init__(self, code: str, safe_message: str) -> None:
        super().__init__(safe_message)
        self.code = code
        self.safe_message = safe_message


class LedgerBlocked(LedgerError):
    """A cap would be exceeded. Nothing was reserved."""


class LedgerDeadline(LedgerError):
    """The caller's operation deadline passed while waiting for the ledger lock or before the reservation was written.

    Nothing was reserved and no call may follow."""


def default_path() -> Path:
    configured = os.environ.get(LEDGER_ENV)
    if configured:
        return Path(configured)
    state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(state) / "mini-data-agent" / "model_ledger.jsonl"


def _cap(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return min(max(value, 0), default)  # an operator may lower a cap, never raise it


@dataclass(frozen=True)
class Reservation:
    id: str
    model: str
    attempts: int
    started: float


def _int(value: Any, low: int, high: int) -> bool:
    return type(value) is int and low <= value <= high


@dataclass
class AttemptLedger:
    path: Path
    per_model_cap: int = DEFAULT_PER_MODEL_CAP
    total_cap: int = DEFAULT_TOTAL_CAP

    @classmethod
    def from_environment(cls) -> "AttemptLedger":
        return cls(default_path(), _cap(PER_MODEL_CAP_ENV, DEFAULT_PER_MODEL_CAP), _cap(TOTAL_CAP_ENV, DEFAULT_TOTAL_CAP))

    # ------------------------------------------------------------ safety checks

    def _directory_ok(self, *, create: bool) -> None:
        directory = self.path.parent
        if create and not os.path.lexists(directory):
            try:
                directory.parent.mkdir(parents=True, exist_ok=True)
                make_private_dir(directory)
            except OSError as exc:
                raise LedgerError("ledger_unsafe", "the ledger directory could not be created") from exc
        try:
            info = os.lstat(directory)
        except OSError as exc:
            raise LedgerError("ledger_unsafe", "the ledger directory does not exist") from exc
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise LedgerError("ledger_unsafe", "the ledger directory is not a plain directory")
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise LedgerError("ledger_unsafe", "the ledger directory must be owned by you and closed to group and other (mode 0700)")

    def _file_ok(self, path: Path) -> None:
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            return
        except OSError as exc:
            raise LedgerError("ledger_unsafe", "the ledger file cannot be inspected") from exc
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise LedgerError("ledger_unsafe", "the ledger is not a regular file (symlinks are refused)")
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise LedgerError("ledger_unsafe", "the ledger must be owned by you with mode 0600")
        if info.st_size > MAX_LEDGER_BYTES:
            raise LedgerError("ledger_invalid", "the ledger is larger than the supported size")

    def _open_lock(self, give_up: Callable[[], bool] | None = None) -> int:
        lock = self.path.with_name(self.path.name + ".lock")
        self._file_ok(lock)
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        try:
            descriptor = os.open(lock, flags, 0o600)
        except OSError as exc:
            raise LedgerError("ledger_unsafe", "the ledger lock could not be opened safely") from exc
        deadline = time.monotonic() + LOCK_WAIT_S
        while True:
            if give_up is not None and give_up():  # the wait is bounded by the caller's operation deadline, not only by LOCK_WAIT_S
                os.close(descriptor)
                raise LedgerDeadline("ledger_deadline", "the operation deadline passed while waiting for the attempt ledger; nothing was reserved")
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return descriptor
            except OSError as exc:
                if exc.errno not in (errno.EAGAIN, errno.EACCES) or time.monotonic() > deadline:
                    os.close(descriptor)
                    raise LedgerError("ledger_busy", "the ledger lock could not be taken in time") from exc
                time.sleep(0.01)

    # ------------------------------------------------------------ strict reading

    def _read(self) -> list[dict[str, Any]]:
        self._file_ok(self.path)
        if not os.path.lexists(self.path):
            return []
        try:
            raw = self.path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            raise LedgerError("ledger_invalid", "the ledger cannot be read as text") from exc
        rows: list[dict[str, Any]] = []
        reserved: dict[str, dict[str, Any]] = {}
        settled: set[str] = set()
        lines = raw.split("\n")
        for number, line in enumerate(lines):
            if line == "" and number == len(lines) - 1:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError as exc:
                raise LedgerError("ledger_invalid", f"ledger line {number + 1} is not valid JSON") from exc
            if not isinstance(item, dict):
                raise LedgerError("ledger_invalid", f"ledger line {number + 1} is not an object")
            kind = item.get("kind")
            if kind is None:
                self._check_legacy(item, number)
            elif kind == "reserve":
                self._check_reserve(item, number)
                if item["id"] in reserved:
                    raise LedgerError("ledger_invalid", f"ledger line {number + 1} repeats a reservation id")
                reserved[item["id"]] = item
            elif kind == "settle":
                self._check_settle(item, number)
                head = reserved.get(item["id"])
                if head is None or item["id"] in settled:
                    raise LedgerError("ledger_invalid", f"ledger line {number + 1} settles an unknown or settled reservation")
                if item["reliable"] and not (item["actual"] is not None and 0 <= item["actual"] <= head["attempts"]):
                    raise LedgerError("ledger_invalid", f"ledger line {number + 1} claims a reliable count outside the reservation")
                settled.add(item["id"])
            else:
                raise LedgerError("ledger_invalid", f"ledger line {number + 1} has an unknown kind")
            rows.append(item)
        return rows

    @staticmethod
    def _check_legacy(item: dict[str, Any], number: int) -> None:
        if set(item) - _LEGACY_KEYS or not {"model", "attempts"} <= set(item):
            raise LedgerError("ledger_invalid", f"ledger line {number + 1} has unexpected fields")
        if not isinstance(item["model"], str) or not _MODEL.fullmatch(item["model"]) or not _int(item["attempts"], 0, MAX_LINE_ATTEMPTS):
            raise LedgerError("ledger_invalid", f"ledger line {number + 1} has an invalid model or attempt count")

    @staticmethod
    def _check_reserve(item: dict[str, Any], number: int) -> None:
        if set(item) != _RESERVE_KEYS or not isinstance(item["id"], str) or not _ID.fullmatch(item["id"]):
            raise LedgerError("ledger_invalid", f"ledger line {number + 1} is not a valid reservation")
        if not isinstance(item["model"], str) or not _MODEL.fullmatch(item["model"]) or not _int(item["attempts"], 1, MAX_LINE_ATTEMPTS):
            raise LedgerError("ledger_invalid", f"ledger line {number + 1} has an invalid model or attempt count")

    @staticmethod
    def _check_settle(item: dict[str, Any], number: int) -> None:
        if set(item) != _SETTLE_KEYS or not isinstance(item["id"], str) or not _ID.fullmatch(item["id"]) or type(item["reliable"]) is not bool:
            raise LedgerError("ledger_invalid", f"ledger line {number + 1} is not a valid settlement")
        if item["actual"] is not None and not _int(item["actual"], 0, MAX_LINE_ATTEMPTS):
            raise LedgerError("ledger_invalid", f"ledger line {number + 1} has an invalid actual count")

    @staticmethod
    def _usage(rows: list[dict[str, Any]]) -> dict[str, int]:
        by_model: dict[str, int] = {}
        reserved: dict[str, dict[str, Any]] = {}
        for item in rows:
            if item.get("kind") == "reserve":
                reserved[item["id"]] = item
                by_model[item["model"]] = by_model.get(item["model"], 0) + item["attempts"]
            elif item.get("kind") == "settle" and item["reliable"]:
                head = reserved[item["id"]]
                by_model[head["model"]] -= head["attempts"] - item["actual"]
            elif item.get("kind") is None:
                by_model[item["model"]] = by_model.get(item["model"], 0) + item["attempts"]
        return by_model

    # ------------------------------------------------------------ public views (strict)

    def entries(self) -> list[dict[str, Any]]:
        if os.path.lexists(self.path.parent):
            self._directory_ok(create=False)
        return self._read()

    def used(self) -> tuple[int, dict[str, int]]:
        by_model = self._usage(self.entries())
        return sum(by_model.values()), by_model

    def remaining(self, model: str) -> int:
        total, by_model = self.used()
        return max(0, min(self.per_model_cap - by_model.get(model, 0), self.total_cap - total))

    # ------------------------------------------------------------ reserve and settle

    def reserve(self, model: str, attempts: int, *, task: str, give_up: Callable[[], bool] | None = None) -> Reservation:
        """Atomically take ``attempts`` of the budget before any provider call. Raises ``LedgerError``.

        ``give_up`` (optional) says the caller's deadline has passed: it is checked while waiting for the lock and again,
        under the lock, right before the reservation is written, so a late caller reserves nothing and starts no call.
        """

        if not isinstance(model, str) or not _MODEL.fullmatch(model) or not _int(attempts, 1, MAX_LINE_ATTEMPTS):
            raise LedgerError("ledger_invalid", "invalid model id or attempt count")
        self._directory_ok(create=True)
        descriptor = self._open_lock(give_up)
        try:
            rows = self._read()
            by_model = self._usage(rows)
            total = sum(by_model.values())
            known = {name for name, count in by_model.items() if count > 0}
            if model not in known and len(known) >= MAX_MODELS:
                raise LedgerBlocked("model_limit", f"at most {MAX_MODELS} models may be used in the stage; no call was made")
            if by_model.get(model, 0) + attempts > self.per_model_cap or total + attempts > self.total_cap:
                raise LedgerBlocked("attempt_cap", "The attempt cap for this model or in total would be exceeded; no call was made")
            if give_up is not None and give_up():
                raise LedgerDeadline("ledger_deadline", "the operation deadline passed before the attempt could be reserved; nothing was reserved")
            entry = {"kind": "reserve", "id": uuid.uuid4().hex, "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "model": model, "attempts": attempts, "task": str(task)[:80], "pid": os.getpid()}
            self._append(entry)
            return Reservation(entry["id"], model, attempts, time.monotonic())
        finally:
            os.close(descriptor)  # closing releases the flock

    def settle(self, reservation: Reservation, *, status: str, run_status: str | None, tokens: Any, duration_s: float, actual: int | None = None, reliable: bool = False) -> None:
        """Record how the attempt ended. Never raises: a failed write keeps the reserved (conservative) usage."""

        overrun = int(actual) - reservation.attempts if (actual is not None and int(actual) > reservation.attempts) else 0
        reliable = bool(reliable and actual is not None and 0 <= int(actual) <= reservation.attempts)
        entry = {
            "kind": "settle",
            "id": reservation.id,
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "actual": int(actual) if actual is not None and reliable else None,
            "reliable": reliable,
            "status": str(status)[:40],
            "run_status": None if run_status is None else str(run_status)[:40],
            "tokens": tokens if isinstance(tokens, (dict, type(None))) else None,
            "duration_s": round(float(duration_s), 2),
        }
        try:
            descriptor = self._open_lock()
        except LedgerError:
            return
        try:
            self._append(entry)
            if overrun > 0:  # more attempts than reserved were observed: count them, never hide them
                self._append({"kind": "reserve", "id": uuid.uuid4().hex, "ts": entry["ts"], "model": reservation.model, "attempts": min(overrun, MAX_LINE_ATTEMPTS), "task": "overrun", "pid": os.getpid()})
        except (OSError, LedgerError):
            pass
        finally:
            os.close(descriptor)

    def record(self, *, model: str, attempts: int, status: str, run_status: str | None, tokens: Any, duration_s: float, task: str) -> None:
        """Compatibility call: reserve and settle an attempt count that is already known."""

        reservation = self.reserve(model, max(1, int(attempts)), task=task)
        self.settle(reservation, status=status, run_status=run_status, tokens=tokens, duration_s=duration_s, actual=int(attempts), reliable=True)

    def _append(self, entry: dict[str, Any]) -> None:
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        descriptor = os.open(self.path, flags, 0o600)
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise LedgerError("ledger_unsafe", "the ledger must be a private regular file")
            os.write(descriptor, (json.dumps(entry, sort_keys=True) + "\n").encode("utf-8"))
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
