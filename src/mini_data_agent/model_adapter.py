"""OpenAI-compatible chat adapter.

The HTTP shape follows the documented Chat Completions API: POST a JSON body
with model, messages, tools, and tool_choice, then read choices[0].message.
Tool-call arguments are a JSON string and are not trusted until they match
the action schema. Endpoints that do not implement tool calls may instead
return one JSON action object in message content. More than one action is
rejected. There is no retry and no model substitution.

The API key is read from MDA_MODEL_API_KEY at call time. It is not stored on
the adapter and it is not part of the serialized model request.
"""

from __future__ import annotations

import base64
import json
import os
import re
import selectors
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Protocol
from urllib.parse import urlsplit, urlunsplit

from mini_data_agent.actions import (
    FIELD_ERROR_CODES,
    ActionError,
    field_error,
    parse_action,
    parse_provider_content,
)
from mini_data_agent.budgets import HARD_MODEL_DEADLINE_S, HARD_OUTPUT_TOKENS
from mini_data_agent.connector import _kill_group, worker_environment
from mini_data_agent.contracts import parse_json_strict, sha256_bytes
from mini_data_agent.model_protocol import (
    ConfigError,
    ModelRequest,
    ModelTurn,
    ProviderFailure,
    chat_completion_body,
)

API_KEY_ENV = "MDA_MODEL_API_KEY"
_LOCAL_HTTP_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_MODEL_ID = re.compile(r"^[A-Za-z0-9_.:/-]{1,128}$")


@dataclass(frozen=True)
class ModelConfig:
    model_id: str
    endpoint: str
    timeout_s: float = HARD_MODEL_DEADLINE_S
    max_response_bytes: int = 64 * 1024
    max_output_tokens: int = HARD_OUTPUT_TOKENS
    thinking: str | None = None
    dispatch: str | None = None


class HttpTransport(Protocol):
    def exchange(
        self,
        *,
        url: str,
        headers: dict[str, str],
        body: bytes,
        timeout_s: float,
        max_response_bytes: int,
    ) -> tuple[int, bytes]:
        """Return the HTTP status and at most max_response_bytes + 1 body bytes."""


class UrllibTransport:
    """Minimal HTTP POST. Redirects are not followed."""

    def exchange(
        self,
        *,
        url: str,
        headers: dict[str, str],
        body: bytes,
        timeout_s: float,
        max_response_bytes: int,
    ) -> tuple[int, bytes]:
        request = urllib.request.Request(url, data=body, headers=headers, method="POST")
        opener = urllib.request.build_opener(_NoRedirect())
        try:
            with opener.open(request, timeout=timeout_s) as response:
                status = int(getattr(response, "status", 0) or 0)
                payload = response.read(max_response_bytes + 1)
                return status, payload
        except urllib.error.HTTPError as exc:
            payload = exc.read(max_response_bytes + 1)
            return int(exc.code), payload


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        return None


class ModelCallDeadline(Exception):
    """The absolute wall-clock deadline for this model call passed."""


class SupervisedHttpTransport:
    """HTTP POST cancelled by killing the worker at an absolute deadline.

    urllib's timeout only bounds one socket operation. A body that drips
    faster than that timeout would otherwise run past the task deadline.
    The worker environment is scrubbed; the request, including the
    Authorization header, is passed on stdin. socket_timeout_s overrides
    the idle timeout used inside the worker. The parent kill remains timeout_s.
    """

    def __init__(self, socket_timeout_s: float | None = None) -> None:
        self.socket_timeout_s = socket_timeout_s

    def exchange(
        self,
        *,
        url: str,
        headers: dict[str, str],
        body: bytes,
        timeout_s: float,
        max_response_bytes: int,
    ) -> tuple[int, bytes]:
        if timeout_s <= 0:
            raise ModelCallDeadline()
        deadline = time.monotonic() + timeout_s
        if self.socket_timeout_s is not None:
            socket_timeout = self.socket_timeout_s
        else:
            socket_timeout = timeout_s - 0.05 if timeout_s > 0.1 else timeout_s
        job = json.dumps(
            {
                "url": url,
                "headers": headers,
                "body_b64": base64.b64encode(body).decode("ascii"),
                "max_response_bytes": max_response_bytes,
                "socket_timeout_s": socket_timeout,
            }
        ).encode("utf-8")
        process = subprocess.Popen(
            [sys.executable, "-m", "mini_data_agent.model_http_worker"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=worker_environment(),
            start_new_session=True,
        )
        assert process.stdin is not None
        try:
            process.stdin.write(job)
            process.stdin.close()
        except Exception:
            _kill_group(process)
            raise
        try:
            raw = _read_until(process, deadline, (max_response_bytes + 1024) * 2)
        except ModelCallDeadline:
            _kill_group(process)
            raise
        if time.monotonic() > deadline:
            _kill_group(process)
            raise ModelCallDeadline()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            _kill_group(process)
            raise ModelCallDeadline()
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise TimeoutError("provider_unreachable") from exc
        if not isinstance(payload, dict) or payload.get("ok") is not True:
            code = payload.get("error_code") if isinstance(payload, dict) else None
            if code == "provider_timeout" and time.monotonic() <= deadline:
                raise TimeoutError("provider_timeout")
            if time.monotonic() > deadline:
                raise ModelCallDeadline()
            raise TimeoutError(code if isinstance(code, str) else "provider_unreachable")
        encoded = payload.get("body_b64")
        status = payload.get("status")
        if not isinstance(encoded, str) or type(status) is not int:
            raise TimeoutError("provider_unreachable")
        return status, base64.b64decode(encoded)


def _read_until(process: subprocess.Popen[bytes], deadline: float, limit: int) -> bytes:
    assert process.stdout is not None
    selector = selectors.DefaultSelector()
    selector.register(process.stdout, selectors.EVENT_READ)
    chunks: list[bytes] = []
    total = 0
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ModelCallDeadline()
            events = selector.select(timeout=remaining)
            if not events:
                raise ModelCallDeadline()
            for key, _mask in events:
                chunk = os.read(key.fd, 65536)
                if not chunk:
                    return b"".join(chunks)
                total += len(chunk)
                if total > limit:
                    raise ModelCallDeadline()
                chunks.append(chunk)
    finally:
        selector.close()


def normalize_endpoint(url: str) -> str:
    if not isinstance(url, str) or not url.strip() or len(url) > 300:
        raise ConfigError("invalid_endpoint")
    parsed = urlsplit(url.strip())
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ConfigError("invalid_endpoint")
    host = parsed.hostname
    scheme = parsed.scheme.lower()
    if host is None:
        raise ConfigError("invalid_endpoint")
    local = host.lower() in _LOCAL_HTTP_HOSTS
    if scheme == "https":
        pass
    elif scheme == "http" and local:
        pass
    else:
        raise ConfigError("invalid_endpoint")
    path = parsed.path.rstrip("/")
    if not path.endswith("/chat/completions"):
        path = path + "/chat/completions"
    return urlunsplit((scheme, parsed.netloc, path, "", ""))


def require_model_config(
    model_id: str,
    endpoint: str | None,
    *,
    timeout_s: float = HARD_MODEL_DEADLINE_S,
    max_output_tokens: int = HARD_OUTPUT_TOKENS,
    thinking: str | None = None,
    dispatch: str | None = None,
) -> ModelConfig:
    if not isinstance(model_id, str) or not _MODEL_ID.fullmatch(model_id):
        raise ConfigError("invalid_model")
    chosen = endpoint if endpoint else os.environ.get("MDA_MODEL_BASE_URL")
    if not chosen:
        raise ConfigError("missing_endpoint")
    if not _key_present():
        raise ConfigError("missing_credentials")
    if timeout_s <= 0 or timeout_s > HARD_MODEL_DEADLINE_S:
        raise ConfigError("invalid_budget", "model timeout is outside the trusted cap")
    if type(max_output_tokens) is not int or max_output_tokens < 1 or max_output_tokens > HARD_OUTPUT_TOKENS:
        raise ConfigError("invalid_budget", "output token cap is outside the trusted cap")
    if thinking is not None and thinking != "disabled":
        raise ConfigError("invalid_thinking", "only an explicit thinking disabled opt-in is supported")
    if dispatch is not None and dispatch != "submit_action":
        raise ConfigError("invalid_dispatch", "only an explicit submit_action dispatch opt-in is supported")
    return ModelConfig(
        model_id=model_id,
        endpoint=normalize_endpoint(chosen),
        timeout_s=timeout_s,
        max_output_tokens=max_output_tokens,
        thinking=thinking,
        dispatch=dispatch,
    )


class OpenAICompatibleAdapter:
    """One configured provider. A missing key or a failed call does not fall back."""

    label = "openai-compatible"

    def __init__(self, config: ModelConfig, transport: HttpTransport | None = None) -> None:
        self.config = config
        self._transport = transport or SupervisedHttpTransport()

    def next_action(
        self,
        request: ModelRequest,
        deadline: float,
        *,
        envelope_check: Callable[[Any], Any] | None = None,
    ) -> ModelTurn:
        """One provider call.

        envelope_check replaces the generic action parser for a task-bound
        hybrid state (P3-H). It must raise ActionError for a rejected shape.
        The default is the unchanged P2 parser.
        """

        check = envelope_check or parse_action
        if not isinstance(request, ModelRequest):
            raise ProviderFailure(
                "malformed_request",
                request_sha256="",
                response_sha256=None,
                latency_ms=0,
                model_id=self.config.model_id,
            )
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ProviderFailure(
                "model_deadline",
                request_sha256="",
                response_sha256=None,
                latency_ms=0,
                model_id=self.config.model_id,
            )
        key = os.environ.get(API_KEY_ENV, "")
        if not key.strip():
            raise ProviderFailure(
                "missing_credentials",
                request_sha256="",
                response_sha256=None,
                latency_ms=0,
                model_id=self.config.model_id,
            )
        body_obj = chat_completion_body(
            request,
            model_id=self.config.model_id,
            max_output_tokens=self.config.max_output_tokens,
            thinking=self.config.thinking,
            dispatch=self.config.dispatch,
        )
        body = json.dumps(body_obj, ensure_ascii=False).encode("utf-8")
        request_sha = sha256_bytes(body)
        timeout_s = min(self.config.timeout_s, remaining, HARD_MODEL_DEADLINE_S)
        headers = {
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        started = time.perf_counter()
        try:
            status, raw = self._transport.exchange(
                url=self.config.endpoint,
                headers=headers,
                body=body,
                timeout_s=timeout_s,
                max_response_bytes=self.config.max_response_bytes,
            )
        except ModelCallDeadline as exc:
            raise ProviderFailure(
                "model_deadline",
                request_sha256=request_sha,
                response_sha256=None,
                latency_ms=_latency(started),
                model_id=self.config.model_id,
            ) from exc
        except Exception as exc:
            latency = _latency(started)
            timed_out = isinstance(exc, TimeoutError) or isinstance(getattr(exc, "reason", None), TimeoutError)
            code = "provider_timeout" if timed_out else "provider_unreachable"
            raise ProviderFailure(
                code,
                request_sha256=request_sha,
                response_sha256=None,
                latency_ms=latency,
                model_id=self.config.model_id,
            ) from exc
        latency = _latency(started)
        response_sha = sha256_bytes(raw)
        if len(raw) > self.config.max_response_bytes:
            raise ProviderFailure(
                "provider_response_too_large",
                request_sha256=request_sha,
                response_sha256=response_sha,
                latency_ms=latency,
                model_id=self.config.model_id,
            )
        if status < 200 or status >= 300:
            raise ProviderFailure(
                f"provider_http_{status}",
                request_sha256=request_sha,
                response_sha256=response_sha,
                latency_ms=latency,
                model_id=self.config.model_id,
            )
        try:
            payload = parse_json_strict(raw.decode("utf-8"))
        except Exception:
            return _malformed_turn(
                self.config.model_id,
                request_sha,
                response_sha,
                latency,
                self.label,
                diagnostics=_empty_diagnostics("json_parse_failure"),
                error_code="json_parse_failure",
            )
        if not isinstance(payload, dict):
            return _malformed_turn(
                self.config.model_id,
                request_sha,
                response_sha,
                latency,
                self.label,
                diagnostics=_empty_diagnostics("json_parse_failure"),
                error_code="json_parse_failure",
            )
        reported_usage = _usage(payload.get("usage"))
        if _payload_finish_reason(payload) == "length":
            return _malformed_turn(
                self.config.model_id,
                request_sha,
                response_sha,
                latency,
                self.label,
                usage=reported_usage,
                diagnostics=structural_diagnostics(payload, "output_truncated"),
                error_code="output_truncated",
            )
        try:
            action, finish_reason = _one_action(payload, check if envelope_check is not None else None)
            check(action)
        except ActionError as exc:
            if exc.code in FIELD_ERROR_CODES or (
                exc.code in _PROTOCOL_CODES and exc.code != "malformed_action"
            ):
                code = exc.code
            else:
                code = classify_protocol_error(payload)
            diagnostics = structural_diagnostics(payload, code)
            detail = field_error(exc)
            if detail is not None:
                diagnostics["field_error"] = detail
            return _malformed_turn(
                self.config.model_id,
                request_sha,
                response_sha,
                latency,
                self.label,
                usage=reported_usage,
                diagnostics=diagnostics,
                error_code=code,
            )
        reported = payload.get("model")
        model_id = reported if isinstance(reported, str) and reported else self.config.model_id
        return ModelTurn(
            model_id=model_id,
            action=action,
            usage=_usage(payload.get("usage")),
            finish_reason=finish_reason,
            request_sha256=request_sha,
            response_sha256=response_sha,
            latency_ms=latency,
            adapter_label=self.label,
            diagnostics=structural_diagnostics(payload, "ok"),
        )


def _malformed_turn(
    model_id: str,
    request_sha: str,
    response_sha: str,
    latency: int,
    label: str,
    usage: dict[str, Any] | None = None,
    diagnostics: dict[str, Any] | None = None,
    error_code: str = "malformed_action",
) -> ModelTurn:
    return ModelTurn(
        model_id=model_id,
        action=None,
        usage=usage or {"status": "unknown"},
        finish_reason=error_code,
        request_sha256=request_sha,
        response_sha256=response_sha,
        latency_ms=latency,
        adapter_label=label,
        error_code=error_code,
        diagnostics=diagnostics,
    )


_PROTOCOL_CODES = frozenset(
    {
        "json_parse_failure",
        "invalid_arguments",
        "schema_error",
        "missing_required_field",
        "multiple_tool_calls",
        "output_truncated",
        "malformed_action",
    }
)


_SAFE_LABEL = re.compile(r"^[A-Za-z0-9_.:/-]{1,64}$")
_KNOWN_TOOLS = frozenset(
    {
        "list_assets",
        "describe_asset",
        "profile_asset",
        "execute_query",
        "inspect_relationship",
        "get_semantics",
        "compute_metric",
        "load_skill",
        "finish",
        "clarify",
        "abstain",
        "submit_action",
    }
)


def structural_diagnostics(payload: dict[str, Any], parse_error: str) -> dict[str, Any]:
    """Lengths and labels only. Never store message text, reasoning, or headers."""

    message: dict[str, Any] = {}
    finish_reason = "absent"
    choices = payload.get("choices")
    if isinstance(choices, list) and len(choices) == 1 and isinstance(choices[0], dict):
        finish_reason = _safe_label(choices[0].get("finish_reason"))
        raw_message = choices[0].get("message")
        if isinstance(raw_message, dict):
            message = raw_message
    content = message.get("content") if "content" in message else None
    reasoning = message.get("reasoning_content") if "reasoning_content" in message else None
    calls = message.get("tool_calls")
    call_list = calls if isinstance(calls, list) else []
    names: list[str] = []
    sizes: list[int] = []
    for call in call_list[:8]:
        function = call.get("function") if isinstance(call, dict) else None
        name = function.get("name") if isinstance(function, dict) else None
        names.append(name if isinstance(name, str) and name in _KNOWN_TOOLS else "unknown")
        raw_arguments = function.get("arguments") if isinstance(function, dict) else None
        if isinstance(raw_arguments, str):
            sizes.append(len(raw_arguments.encode("utf-8")))
        elif isinstance(raw_arguments, dict):
            sizes.append(len(json.dumps(raw_arguments, ensure_ascii=False).encode("utf-8")))
        else:
            sizes.append(0)
    reported = payload.get("model")
    return {
        "finish_reason": finish_reason,
        "content_present": isinstance(content, str) and bool(content.strip()),
        "content_type": _value_type(content),
        "content_length": len(content) if isinstance(content, str) else 0,
        "reasoning_present": isinstance(reasoning, str) and bool(reasoning),
        "reasoning_type": _value_type(reasoning) if "reasoning_content" in message else "absent",
        "reasoning_length": len(reasoning) if isinstance(reasoning, str) else 0,
        "tool_call_count": len(call_list),
        "tool_name": names[0] if names else "none",
        "tool_names": names,
        "argument_bytes": sizes,
        "parse_error": parse_error,
        "model_reported": _safe_label(reported) if isinstance(reported, str) else "absent",
    }


def _safe_label(value: Any) -> str:
    if isinstance(value, str) and _SAFE_LABEL.fullmatch(value):
        return value
    return "other" if value else "absent"


def _value_type(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, str):
        return "str"
    if isinstance(value, list):
        return "list"
    if isinstance(value, dict):
        return "object"
    return "other"


def _payload_finish_reason(payload: dict[str, Any]) -> str:
    choices = payload.get("choices")
    if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
        return ""
    finish = choices[0].get("finish_reason")
    return finish if isinstance(finish, str) else ""


def _empty_diagnostics(parse_error: str) -> dict[str, Any]:
    return {
        "finish_reason": "absent",
        "content_present": False,
        "content_type": "absent",
        "content_length": 0,
        "reasoning_present": False,
        "reasoning_type": "absent",
        "reasoning_length": 0,
        "tool_call_count": 0,
        "tool_name": "none",
        "tool_names": [],
        "argument_bytes": [],
        "parse_error": parse_error,
        "model_reported": "absent",
    }


def classify_protocol_error(payload: dict[str, Any]) -> str:
    """Name the protocol failure without copying provider text."""

    message: dict[str, Any] = {}
    finish_reason = ""
    choices = payload.get("choices")
    if isinstance(choices, list) and len(choices) == 1 and isinstance(choices[0], dict):
        raw_finish = choices[0].get("finish_reason")
        finish_reason = raw_finish if isinstance(raw_finish, str) else ""
        raw_message = choices[0].get("message")
        if isinstance(raw_message, dict):
            message = raw_message
    if finish_reason == "length":
        return "output_truncated"
    calls = message.get("tool_calls")
    call_list = calls if isinstance(calls, list) else []
    if len(call_list) > 1:
        return "multiple_tool_calls"
    if len(call_list) == 1 and isinstance(call_list[0], dict):
        function = call_list[0].get("function")
        raw_arguments = function.get("arguments") if isinstance(function, dict) else None
        if isinstance(raw_arguments, str):
            try:
                parsed = parse_json_strict(raw_arguments)
            except Exception:
                return "invalid_arguments"
            if isinstance(parsed, dict) and _tool_call_missing_fields(function, parsed):
                return "missing_required_field"
        elif not isinstance(raw_arguments, dict):
            return "invalid_arguments"
        elif _tool_call_missing_fields(function, raw_arguments):
            return "missing_required_field"
        return "schema_error"
    content = message.get("content")
    if isinstance(content, str) and content.strip():
        try:
            parsed_content = parse_json_strict(content)
        except Exception:
            return "json_parse_failure"
        if isinstance(parsed_content, dict) and _action_missing_fields(parsed_content):
            return "missing_required_field"
        return "schema_error"
    return "schema_error"


def _tool_call_missing_fields(function: Any, arguments: dict[str, Any]) -> bool:
    name = function.get("name") if isinstance(function, dict) else None
    if name == "finish":
        return "claims" not in arguments
    if name == "clarify":
        return "question" not in arguments or "missing" not in arguments
    if name == "abstain":
        return "reason" not in arguments
    if name == "load_skill":
        return "skill_id" not in arguments
    if name in {
        "list_assets",
        "describe_asset",
        "profile_asset",
        "execute_query",
        "inspect_relationship",
        "get_semantics",
        "compute_metric",
    }:
        return False
    return "action" in arguments and _action_missing_fields({"action": name, **arguments})


def _action_missing_fields(payload: dict[str, Any]) -> bool:
    kind = payload.get("action")
    if kind == "finish":
        return "claims" not in payload
    if kind == "clarify":
        return "question" not in payload or "missing" not in payload
    if kind == "abstain":
        return "reason" not in payload
    if kind == "load_skill":
        return "skill_id" not in payload
    if kind == "call_tool":
        return "name" not in payload or "arguments" not in payload
    return False


def _one_action(
    payload: dict[str, Any], envelope_check: Callable[[Any], Any] | None = None
) -> tuple[dict[str, Any], str]:
    choices = payload.get("choices")
    if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
        raise ActionError()
    message = choices[0].get("message")
    if not isinstance(message, dict):
        raise ActionError()
    finish = choices[0].get("finish_reason")
    finish_reason = finish if isinstance(finish, str) and len(finish) <= 64 else "unknown"
    tool_calls = message.get("tool_calls")
    content = message.get("content")
    content_text = content if isinstance(content, str) else ""
    if tool_calls is None:
        calls: list[Any] = []
    elif isinstance(tool_calls, list):
        calls = tool_calls
    else:
        raise ActionError()
    if len(calls) > 1:
        raise ActionError("multiple_tool_calls", code="multiple_tool_calls")
    if len(calls) == 1:
        # Some providers, including DeepSeek thinking replies, put prose in
        # content or reasoning_content beside exactly one tool call. That
        # prose is not a second action, is not executed, and is not stored.
        return _action_from_tool_call(calls[0]), finish_reason
    if content_text.strip():
        if envelope_check is not None:
            try:
                parsed = parse_json_strict(content_text)
            except Exception as exc:
                raise ActionError() from exc
            if not isinstance(parsed, dict):
                raise ActionError()
            envelope_check(parsed)
            return parsed, finish_reason
        return parse_provider_content(content_text), finish_reason
    raise ActionError()


def _action_from_tool_call(call: Any) -> dict[str, Any]:
    if not isinstance(call, dict):
        raise ActionError()
    function = call.get("function")
    if not isinstance(function, dict):
        raise ActionError()
    name = function.get("name")
    raw_arguments = function.get("arguments")
    if not isinstance(name, str):
        raise ActionError()
    if isinstance(raw_arguments, str):
        try:
            arguments = parse_json_strict(raw_arguments)
        except Exception as exc:
            raise ActionError("invalid_arguments", code="invalid_arguments") from exc
    elif isinstance(raw_arguments, dict):
        arguments = raw_arguments
    else:
        raise ActionError()
    if not isinstance(arguments, dict):
        raise ActionError()
    if name in {
        "list_assets",
        "describe_asset",
        "profile_asset",
        "execute_query",
        "inspect_relationship",
        "get_semantics",
        "compute_metric",
    }:
        return {"action": "call_tool", "name": name, "arguments": arguments}
    if name == "submit_action":
        if "action" not in arguments:
            raise ActionError("missing_required_field", code="missing_required_field", location="action")
        return dict(arguments)
    body = {key: value for key, value in arguments.items() if key != "action"}
    if name == "load_skill":
        return {"action": "load_skill", **body}
    if name in {"finish", "clarify", "abstain"}:
        return {"action": name, **body}
    raise ActionError()


def _usage(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or type(value.get("total_tokens")) is not int:
        return {"status": "unknown"}
    parsed: dict[str, Any] = {"status": "reported", "total_tokens": value["total_tokens"]}
    for key in ("prompt_tokens", "completion_tokens"):
        item = value.get(key)
        if type(item) is int and item >= 0:
            parsed[key] = item
    if parsed["total_tokens"] < 0:
        return {"status": "unknown"}
    return parsed


def _key_present() -> bool:
    return bool(os.environ.get(API_KEY_ENV, "").strip())


def _latency(started: float) -> int:
    return max(0, int(round((time.perf_counter() - started) * 1000)))
