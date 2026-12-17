"""Read-only context facts bound to a single native model request."""

from __future__ import annotations

import re
from typing import Any


def _count(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _plain_context_input(body: dict[str, Any] | None) -> bool:
    if not body or body.get("tools") or body.get("prompt") or body.get("previous_response_id"):
        return False
    value = body.get("input")
    if isinstance(value, str):
        return True
    if not isinstance(value, list) or not value:
        return False
    for message in value:
        if not isinstance(message, dict) or message.get("type", "message") != "message":
            return False
        content = message.get("content")
        if not isinstance(content, str) and not (
            isinstance(content, list)
            and content
            and all(
                isinstance(part, dict)
                and part.get("type") in ("input_text", "output_text")
                and isinstance(part.get("text"), str)
                for part in content
            )
        ):
            return False
    return True


def frozen_context_fields(
    route_id: str, window: int, metadata: dict[str, Any], body: dict[str, Any] | None
) -> dict[str, Any]:
    native = metadata.get("_native_context_config")
    native = native if isinstance(native, dict) else {}
    compact = native.get("compact_at")
    bound = (
        native.get("route_identity") == route_id
        and type(metadata.get("generation")) is int
        and type(native.get("generation")) is int
        and native.get("generation") == metadata["generation"]
        and type(native.get("window")) is int
        and native.get("window") == window
        and type(compact) is int
        and 0 < compact < window
    )
    return {
        "_context_window": window,
        "_context_compact_at": compact if bound else None,
        "_context_input_kind": "text" if _plain_context_input(body) else "mixed_or_unknown",
    }


def request_context_capacity(request_id: str, request: dict[str, Any]) -> dict[str, Any]:
    # Historical rows have no frozen context facts. Current catalog settings and
    # token estimates provide no evidence about the original provider request.
    route = request.get("route_identity")
    route = route if isinstance(route, str) and re.fullmatch(r"[0-9a-f]{64}", route) else None
    window = (_count(request.get("_context_window")) or None) if route else None
    compact = _count(request.get("_context_compact_at"))
    usage = request.get("usage") if isinstance(request.get("usage"), dict) else {}
    receipt = (
        request.get("_context_input_receipt")
        if isinstance(request.get("_context_input_receipt"), dict)
        else {}
    )
    current = _count(receipt.get("count"))
    observed_at = receipt.get("observed_at")
    attempt = _count(request.get("attempt")) or None
    measured = (
        isinstance(request_id, str)
        and bool(request_id.strip())
        and route is not None
        and attempt is not None
        and request.get("state") == "completed"
        and request.get("model_identity_verified") is True
        and (
            request.get("gateway_kind") == "responses"
            or request.get("gateway_kind") in ("litellm", "market")
            and request.get("gateway_attempts_verified") is True
        )
        and receipt.get("basis") == "responses.usage.input_tokens"
        and current is not None
        and current == _count(usage.get("prompt_tokens"))
        and _count(usage.get("completion_tokens")) is not None
        and _count(usage.get("total_tokens")) is not None
        and usage["total_tokens"] >= current + usage["completion_tokens"]
        and type(observed_at) in (float, int)
        and 0 < observed_at < 253402300800
    )
    ratio = (
        round(current / window, 6)
        if measured
        and window
        and current is not None
        and current <= window
        and request.get("_context_input_kind") == "text"
        else None
    )
    return {
        "scope": "last_execution_request",
        "unit": "tokens",
        "request_id": request_id,
        "attempt": attempt,
        "route_identity": route,
        "window_capacity": window,
        "auto_compact_at": compact if compact and window and compact < window else None,
        "recent_input": current if measured else None,
        "recent_input_ratio": ratio,
        "usage_basis": receipt["basis"] if measured else None,
        "observed_at": observed_at if measured else None,
        "status": "observed" if measured else "unknown",
        "current_remaining": None,
    }
