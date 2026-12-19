"""OpenAI-compatible /v1/chat/completions streaming and long-task budget."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import Request

from modstore_server import llm_billed_chat, llm_litellm_router
from modstore_server.llm_key_resolver import ChatRouteSnapshot


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


async def _platform_frames():
    yield _sse(
        "meta",
        {
            "ok": True,
            "provider": "litellm",
            "model": "xcmax-kimi-code",
            "request_id": "req-1",
            "hold_no": "hold-1",
            "billed": True,
        },
    )
    yield _sse("reasoning", {"delta": "thinking"})
    yield ": keepalive\n\n"
    yield _sse("delta", {"delta": "Hello"})
    yield _sse("status", {"state": "processing", "request_id": "req-1"})
    yield _sse("delta", {"delta": " world"})
    yield _sse("finish", {"finish_reason": "stop"})
    yield _sse(
        "done",
        {
            "ok": True,
            "provider": "litellm",
            "model": "xcmax-kimi-code",
            "content": "Hello world",
            "finish_reason": "stop",
            "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
            "request_id": "req-1",
            "hold_no": "hold-1",
            "billed": True,
            "charge_amount": 0.02,
        },
    )


def _parse_sse(chunks: list[str]) -> list[dict]:
    out = []
    for chunk in chunks:
        for line in chunk.splitlines():
            if line.startswith("data: "):
                raw = line[6:].strip()
                if raw != "[DONE]":
                    out.append(json.loads(raw))
    return out


@pytest.mark.asyncio
async def test_openai_chat_completions_streams_reasoning_content_and_tools(monkeypatch):
    from modstore_server import openai_llm_gateway_api as gateway

    captured: dict = {}

    async def fake_stream(*args, **kwargs):
        captured.update(kwargs)
        return SimpleNamespace(body_iterator=_platform_frames())

    monkeypatch.setattr(gateway, "stream_billed_llm_chat", fake_stream)
    tools = [{"type": "function", "function": {"name": "run"}}]
    body = gateway.OAIChatCompletionRequest(
        model="litellm/xcmax-kimi-code",
        messages=[{"role": "user", "content": "hi"}],
        max_completion_tokens=65536,
        stream=True,
        stream_options={"include_usage": True},
        tools=tools,
        tool_choice="auto",
    )
    request = Request({"type": "http", "headers": []})
    response = await gateway.openai_chat_completions(
        request, body, SimpleNamespace(), SimpleNamespace(id=7)
    )

    assert response.media_type == "text/event-stream"
    chunks = [item async for item in response.body_iterator]
    events = _parse_sse(chunks)
    assert captured["provider"] == "litellm"
    assert captured["model"] == "xcmax-kimi-code"
    assert captured["max_tokens"] == 65536
    assert captured["tools"] == tools
    assert captured["tool_choice"] == "auto"

    assert events[0]["choices"][0]["delta"] == {"role": "assistant"}
    assert any(
        (c.get("choices") or [{}])[0].get("delta", {}).get("reasoning_content") == "thinking"
        for c in events
    )
    content = "".join(
        (c.get("choices") or [{}])[0].get("delta", {}).get("content", "") for c in events
    )
    assert content == "Hello world"
    finish = next(c for c in events if c.get("choices") and c["choices"][0].get("finish_reason"))
    assert finish["choices"][0]["finish_reason"] == "stop"
    assert finish["model"] == "litellm/xcmax-kimi-code"
    assert finish["xcagi"]["request_id"] == "req-1"
    assert any(c.get("usage", {}).get("total_tokens") == 5 for c in events)
    assert chunks[-1] == "data: [DONE]\n\n"


@pytest.mark.asyncio
async def test_openai_chat_completions_stream_normalizes_multiple_tool_calls(monkeypatch):
    from modstore_server import openai_llm_gateway_api as gateway

    async def tool_frames():
        yield _sse("meta", {"provider": "litellm", "model": "xcmax-kimi-code"})
        yield _sse(
            "toolcall",
            {
                "choices": [
                    {
                        "index": 0,
                        "delta": {
                            "tool_calls": [
                                {
                                    "id": "call_a",
                                    "type": "function",
                                    "function": {"name": "read_file", "arguments": '{"path":"a"}'},
                                },
                                {
                                    "id": "call_b",
                                    "function": {
                                        "name": "run_command",
                                        "arguments": '{"command":"pwd"}',
                                    },
                                },
                            ]
                        },
                        "finish_reason": "tool_calls",
                    }
                ]
            },
        )
        yield _sse(
            "done",
            {
                "provider": "litellm",
                "model": "xcmax-kimi-code",
                "content": "",
                "finish_reason": "tool_calls",
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
        )

    monkeypatch.setattr(
        gateway,
        "stream_billed_llm_chat",
        AsyncMock(return_value=SimpleNamespace(body_iterator=tool_frames())),
    )
    body = gateway.OAIChatCompletionRequest(
        model="litellm/xcmax-kimi-code",
        messages=[{"role": "user", "content": "hi"}],
        stream=True,
        tools=[{"type": "function", "function": {"name": "read_file"}}],
    )
    response = await gateway.openai_chat_completions(
        Request({"type": "http", "headers": []}), body, SimpleNamespace(), SimpleNamespace(id=7)
    )
    chunks = [item async for item in response.body_iterator]
    events = _parse_sse(chunks)
    tool_chunk = next(
        event
        for event in events
        if (event.get("choices") or [{}])[0].get("delta", {}).get("tool_calls")
    )
    calls = tool_chunk["choices"][0]["delta"]["tool_calls"]
    assert [call["index"] for call in calls] == [0, 1]
    assert [call["id"] for call in calls] == ["call_a", "call_b"]
    assert calls[1]["type"] == "function"
    assert calls[1]["function"] == {"name": "run_command", "arguments": '{"command":"pwd"}'}
    finish = next(e for e in events if e.get("choices") and e["choices"][0].get("finish_reason"))
    assert finish["choices"][0]["finish_reason"] == "tool_calls"


@pytest.mark.asyncio
async def test_openai_chat_completions_stream_replays_completed_receipt(monkeypatch):
    from modstore_server import llm_billing_recovery
    from modstore_server import openai_llm_gateway_api as gateway

    monkeypatch.setattr(
        llm_billing_recovery,
        "existing_chat_receipt",
        AsyncMock(
            return_value={
                "provider": "litellm",
                "model": "xcmax-xiaomi-code",
                "content": "cached",
                "finish_reason": "stop",
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                "request_id": "req-replay",
                "billed": True,
            }
        ),
    )
    monkeypatch.setattr(
        gateway,
        "stream_billed_llm_chat",
        AsyncMock(side_effect=AssertionError("completed receipt must not call upstream")),
    )
    body = gateway.OAIChatCompletionRequest(
        model="litellm/xcmax-xiaomi-code",
        messages=[{"role": "user", "content": "hi"}],
        stream=True,
    )
    request = Request({"type": "http", "headers": [("Idempotency-Key", "stream-replay-key")]})
    response = await gateway.openai_chat_completions(
        request, body, SimpleNamespace(), SimpleNamespace(id=7)
    )
    chunks = [item async for item in response.body_iterator]
    events = _parse_sse(chunks)
    assert (
        "".join((c.get("choices") or [{}])[0].get("delta", {}).get("content", "") for c in events)
        == "cached"
    )
    assert events[-1]["choices"][0]["finish_reason"] == "stop"
    assert chunks[-1] == "data: [DONE]\n\n"


@pytest.mark.asyncio
async def test_openai_chat_completions_stream_maps_platform_error(monkeypatch):
    from modstore_server import openai_llm_gateway_api as gateway

    async def failing_frames():
        yield _sse("meta", {"provider": "litellm", "model": "xcmax-kimi-code"})
        yield _sse(
            "error",
            {
                "message": "上游失败",
                "code": "upstream_error",
                "status": 502,
                "request_id": "req-err",
            },
        )

    monkeypatch.setattr(
        gateway,
        "stream_billed_llm_chat",
        AsyncMock(return_value=SimpleNamespace(body_iterator=failing_frames())),
    )
    body = gateway.OAIChatCompletionRequest(
        model="litellm/xcmax-kimi-code",
        messages=[{"role": "user", "content": "hi"}],
        stream=True,
    )
    response = await gateway.openai_chat_completions(
        Request({"type": "http", "headers": []}), body, SimpleNamespace(), SimpleNamespace(id=7)
    )
    chunks = [item async for item in response.body_iterator]
    events = _parse_sse(chunks)
    err = next(event for event in events if "error" in event)
    assert err["error"]["message"] == "上游失败"
    assert err["request_id"] == "req-err"
    assert chunks[-1] == "data: [DONE]\n\n"


def test_chat_deadline_default_is_long_running_and_configurable(monkeypatch):
    monkeypatch.delenv("MODSTORE_LLM_CHAT_TOTAL_DEADLINE_S", raising=False)
    assert llm_billed_chat._chat_total_deadline_s() == 1800.0
    monkeypatch.setenv("MODSTORE_LLM_CHAT_TOTAL_DEADLINE_S", "2400")
    assert llm_billed_chat._chat_total_deadline_s() == 2400.0
    monkeypatch.setenv("MODSTORE_LLM_CHAT_TOTAL_DEADLINE_S", "999999")
    assert llm_billed_chat._chat_total_deadline_s() == 7200.0


@pytest.mark.asyncio
async def test_sync_chat_attempt_timeout_not_capped_at_90_seconds(monkeypatch):
    route = ChatRouteSnapshot(
        provider="litellm",
        model="xcmax-kimi-code",
        route_source="explicit",
        key_source="platform",
        config_revision="r1",
        api_key="test-key",
        base_url="http://127.0.0.1:14000/v1",
    )
    monkeypatch.setattr(llm_billed_chat, "_chat_total_deadline_s", lambda: 1200.0)
    monkeypatch.setattr(llm_billed_chat, "resolve_chat_route_snapshot", Mock(return_value=route))
    captured: dict = {}

    async def once(*args, **kwargs):
        captured["upstream_timeout_s"] = kwargs["upstream_timeout_s"]
        return {"ok": True, "provider": route.provider, "model": route.model}

    monkeypatch.setattr(llm_billed_chat, "_run_billed_llm_chat_once", once)
    out = await llm_billed_chat._run_sync_attempts(
        SimpleNamespace(state=SimpleNamespace(), headers={}),
        object(),
        SimpleNamespace(id=7),
        provider=route.provider,
        model=route.model,
        messages=[{"role": "user", "content": "hi"}],
        route_snapshot=route,
    )
    assert out["route_state"] == "completed"
    assert 90.0 < captured["upstream_timeout_s"] <= 1200.0


def test_router_stream_can_emit_reasoning_delta_without_breaking_public_mode():
    chunk = SimpleNamespace(
        choices=[
            SimpleNamespace(
                delta=SimpleNamespace(reasoning_content="thinking", content="answer"),
                finish_reason=None,
            )
        ]
    )
    assert llm_litellm_router._stream_delta_events(chunk, {}) == [
        {"type": "delta", "delta": "answer"}
    ]
    events = llm_litellm_router._stream_delta_events(chunk, {}, emit_reasoning=True)
    assert events == [
        {"type": "reasoning", "delta": "thinking"},
        {"type": "delta", "delta": "answer"},
    ]
