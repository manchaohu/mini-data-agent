"""Helpers for P2 tests. Not an evaluation oracle."""

from __future__ import annotations

from mini_data_agent.model_protocol import ModelTurn


def turn(action, *, model_id: str = "scripted-model", usage: dict | None = None, label: str = "test", error_code: str | None = None) -> ModelTurn:
    return ModelTurn(
        model_id=model_id,
        action=action,
        usage=usage or {"status": "unknown"},
        finish_reason="test",
        request_sha256="a" * 64,
        response_sha256="b" * 64,
        latency_ms=1,
        adapter_label=label,
        error_code=error_code,
    )
