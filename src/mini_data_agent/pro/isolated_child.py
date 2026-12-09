"""Child process of ``app.isolated`` (MDA-02-RF3): runs the allowed third-party operations, one JSON line in, one out.

It is started by the parent with a private working directory, no credentials, no workspace or database path and resource
limits, and it is killed by the parent at the operation deadline. It reads requests from its stdin until end of input.
The protocol uses private duplicates of the original stdin and stdout; the process-wide ``stdout`` is pointed at stderr
and stdin at ``/dev/null`` first, so a library that prints cannot corrupt the protocol or reach the parent's streams.
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any

MAX_REQUEST_BYTES = 16 * 1024 * 1024


def _limits() -> None:
    try:
        import resource
    except ImportError:  # pragma: no cover - non-POSIX
        return
    settings = [
        ("RLIMIT_CORE", 0),
        ("RLIMIT_CPU", int(os.environ.get("MDA_ISO_CPU_S", "60"))),
        ("RLIMIT_AS", int(os.environ.get("MDA_ISO_AS_BYTES", str(6 * 1024**3)))),
        ("RLIMIT_FSIZE", 64 * 1024 * 1024),
        ("RLIMIT_NOFILE", 512),
    ]
    for name, value in settings:
        which = getattr(resource, name, None)
        if which is None:
            continue
        try:
            _soft, hard = resource.getrlimit(which)
            limit = value if hard == resource.RLIM_INFINITY else min(value, hard)
            resource.setrlimit(which, (limit, limit))
        except (ValueError, OSError):
            continue


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view) :]


def _json_default(value: Any) -> Any:
    item = getattr(value, "item", None)  # numpy scalars
    if callable(item):
        return item()
    tolist = getattr(value, "tolist", None)
    if callable(tolist):
        return tolist()
    if isinstance(value, (set, frozenset, tuple)):
        return list(value)
    raise TypeError(type(value).__name__)


# ------------------------------------------------------------------ operations


def _gx_asset(asset: str, rules: list[dict[str, Any]], columns: list[str], rows: list[list[Any]], kinds: dict[str, str], typed: bool) -> Any:
    from mini_data_agent.pro import quality
    from mini_data_agent.pro.rules import Rule

    parsed = [
        Rule(
            rule_id=r["rule_id"],
            type=r["type"],
            asset=r["asset"],
            params=r["params"],
            severity=r.get("severity", "error"),
            description=r.get("description", ""),
            max_failed_rows=int(r.get("max_failed_rows", 0)),
            sample_columns=tuple(r.get("sample_columns") or ()),
        )
        for r in rules
    ]
    if typed:
        frame = quality._to_frame(columns, rows, {name: kinds[name] for name in columns})
    else:
        import pandas as pd

        frame = pd.DataFrame({name: [] for name in columns})
    return quality.run_gx_asset(asset, parsed, frame, kinds)


def _stats(name: str):
    def run(**kwargs: Any) -> Any:
        from mini_data_agent.pro import diag_stats

        return getattr(diag_stats, name)(**kwargs)

    return run


def _metricflow_import(text: str, policy: dict[str, Any], scope_id: str, semantic_id: str, version: str, asset_map: dict[str, str] | None, key_overrides: dict[str, str] | None) -> Any:
    from mini_data_agent.policy import load_policy
    from mini_data_agent.pro.mf_import import import_core

    scope = load_policy(policy).scope(scope_id)
    return import_core(text, scope, semantic_id=semantic_id, version=version, asset_map=asset_map, key_overrides=key_overrides)


OPERATIONS = {
    "gx_asset": _gx_asset,
    "stats.window_compare": _stats("window_compare"),
    "stats.robust_anomalies": _stats("robust_anomalies"),
    "stats.change_points": _stats("change_points"),
    "stats.rate_change": _stats("rate_change"),
    "stats.mix_change": _stats("mix_change"),
    "metricflow_import": _metricflow_import,
}


def _error(exc: BaseException) -> dict[str, Any]:
    from mini_data_agent.pro import components
    from mini_data_agent.pro.mf_import import ImportRefused

    if isinstance(exc, components.ComponentMissing):
        return {"code": "component_missing", "type": "ComponentMissing", "component": exc.component, "hint": exc.hint}
    if isinstance(exc, ImportRefused):
        return {"code": "import_refused", "type": "ImportRefused", "import_code": exc.code, "message": exc.message, "details": list(exc.details)}
    return {"code": "raised", "type": type(exc).__name__}


def main() -> int:
    _limits()
    protocol_in = os.fdopen(os.dup(0), "rb", buffering=0)
    protocol_out = os.dup(1)
    devnull = os.open(os.devnull, os.O_RDONLY)
    os.dup2(devnull, 0)
    os.close(devnull)
    os.dup2(2, 1)  # whatever a library prints goes to this process's stderr pipe
    buffered = protocol_in
    pending = b""
    while True:
        while b"\n" not in pending:
            chunk = buffered.read(65536)
            if not chunk:
                return 0
            pending += chunk
            if len(pending) > MAX_REQUEST_BYTES + 1:
                return 3
        line, _sep, pending = pending.partition(b"\n")
        try:
            request = json.loads(line)
            handler = OPERATIONS[request["op"]]  # an unknown operation is a KeyError, never executed
            args = request["args"]
            if not isinstance(args, dict):
                raise TypeError("args")
            reply: dict[str, Any] = {"ok": True, "value": handler(**args)}
        except BaseException as exc:  # noqa: BLE001 - reported to the parent as a stable error shape
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            reply = {"ok": False, "error": _error(exc)}
        try:
            data = json.dumps(reply, default=_json_default, ensure_ascii=True, separators=(",", ":")).encode("ascii") + b"\n"
        except (TypeError, ValueError):
            data = json.dumps({"ok": False, "error": {"code": "reply_not_serializable", "type": "TypeError"}}).encode("ascii") + b"\n"
        _write_all(protocol_out, data)


if __name__ == "__main__":
    sys.exit(main())
