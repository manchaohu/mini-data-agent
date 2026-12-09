"""One absolute, monotonic deadline per application operation (MDA-02-R05).

An operation is one command or UI action of one application: a quality run, a diagnosis, an advisor
run, a draft or an import, together with its model proposal round. It owns exactly one ``Deadline``.
Every governed batch, query, plan measurement, statistics stage, third-party validation and model call
of that operation draws from the same clock; a new ``GovernedQuery`` does not reset it. The default is
the kernel's own run deadline of the bound session (hard ceiling 90 s); an operator may lower it and
nothing here raises it.

When the deadline passes:

* no new governed batch, statement, measurement or model call is started;
* governed work already running is bounded by the remaining time (the kernel clamps each query timeout
  to what is left and refuses a statement that cannot finish);
* library work that cannot be pre-empted (Great Expectations validation, SciPy, ruptures, the MetricFlow parser)
  runs in a local child process (``app.isolated``). At the deadline the child's whole process group is killed and
  reaped, its temporary files are removed, and a result that arrives after the deadline is rejected; the stage is
  reported incomplete (MDA-02-RF3; the earlier abandoned daemon thread is gone);
* a blocking admission (the attempt ledger lock) is bounded by the deadline and the deadline is checked again after it,
  before any transport call or other new work starts;
* the report is ``budget_exhausted`` (partial) and never certifies or claims full coverage.

``journey`` is an orchestration of several independent operations; each has its own deadline and the
journey output records them. It is not a way to split one operation's budget.
"""

from __future__ import annotations

import time
from typing import Any, Callable


class DeadlineExpired(Exception):
    """The operation deadline has passed; ``stage`` names where."""

    def __init__(self, stage: str) -> None:
        super().__init__(f"deadline reached at {stage}")
        self.stage = stage


class Deadline:
    def __init__(self, seconds: float, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self.limit_s = float(seconds)
        self._started = clock()
        self._end = self._started + self.limit_s
        self.expired_at: str | None = None

    @classmethod
    def for_session(cls, session: Any) -> "Deadline":
        return cls(float(session.config.budget.run_deadline_s))

    def remaining(self) -> float:
        return max(0.0, self._end - self._clock())

    def elapsed(self) -> float:
        return self._clock() - self._started

    def expired(self) -> bool:
        return self._clock() >= self._end

    def check(self, stage: str) -> None:
        if self.expired():
            self.expired_at = self.expired_at or stage
            raise DeadlineExpired(stage)

    def note(self, stage: str) -> None:
        """Record that work was refused or abandoned at ``stage``."""

        self.expired_at = self.expired_at or stage

    def as_dict(self) -> dict[str, Any]:
        return {
            "limit_s": round(self.limit_s, 3),
            "elapsed_s": round(self.elapsed(), 3),
            "expired": self.expired() or self.expired_at is not None,
            "expired_at": self.expired_at,
            "scope": "one operation: every batch, measurement, statistics stage and model call shares this clock",
        }
