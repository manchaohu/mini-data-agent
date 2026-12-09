"""One-shot HTTP worker for a model call.

The parent process owns the wall-clock deadline and kills this process group
when that deadline passes. urllib's timeout is only the socket timeout. The
API key arrives on stdin and is not read from the environment.
"""

from __future__ import annotations

import base64
import json
import sys
import urllib.error

from mini_data_agent.model_adapter import UrllibTransport


def main() -> int:
    try:
        job = json.loads(sys.stdin.buffer.read().decode("utf-8"))
        url = job["url"]
        headers = job["headers"]
        body = base64.b64decode(job["body_b64"])
        max_response_bytes = int(job["max_response_bytes"])
        socket_timeout_s = float(job["socket_timeout_s"])
        if not isinstance(headers, dict) or socket_timeout_s <= 0 or max_response_bytes < 1:
            raise ValueError("invalid job")
        status, raw = UrllibTransport().exchange(
            url=url,
            headers={str(key): str(value) for key, value in headers.items()},
            body=body,
            timeout_s=socket_timeout_s,
            max_response_bytes=max_response_bytes,
        )
        _emit({"ok": True, "status": status, "body_b64": base64.b64encode(raw).decode("ascii")})
        return 0
    except Exception as exc:
        code = "provider_timeout" if _is_timeout(exc) else "provider_unreachable"
        _emit({"ok": False, "error_code": code})
        return 0


def _is_timeout(exc: BaseException) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    reason = getattr(exc, "reason", None)
    if isinstance(reason, TimeoutError):
        return True
    if isinstance(exc, urllib.error.URLError) and isinstance(reason, TimeoutError):
        return True
    return False


def _emit(payload: dict) -> None:
    sys.stdout.buffer.write(json.dumps(payload).encode("utf-8"))


if __name__ == "__main__":
    sys.exit(main())
