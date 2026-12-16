"""Direct reply lane: eligibility, model decision and stream dispatch."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.application.ai_chat.compat import direct_reply as lane
from app.application.ai_chat.compat.models import XcagiCompatChatBody
from app.application.ai_chat.compat.streaming import CompatStream


def _body(message: str = "正常", mode: str = "online") -> XcagiCompatChatBody:
    return XcagiCompatChatBody(message=message, mode=mode, context={})


def _context(**overrides):
    return {"conversation_id": "direct-session", **overrides}


@pytest.fixture(autouse=True)
def _offline_flag(monkeypatch):
    monkeypatch.setattr("app.application.agent_runtime.chat.is_offline", lambda mode: False)


@pytest.mark.parametrize(
    "message, context, expected",
    [
        ("正常", {}, True),
        ("你好", {}, True),
        ("谢谢你的帮助", {}, True),
        ("正常", {"agent_runtime_run_id": "run_x"}, False),
        ("正常", {"attachment_upload_ids": ["u1"]}, False),
        ("正常", {"artifact_ids": ["a1"]}, False),
        ("帮我查一下本月销售额是多少", {}, True),  # prefilter only; the model declines
        ("发货单 12345 查一下", {}, True),  # IDs are allowed through the model prefilter.
        ("继续", {}, False),
        ("x" * (lane.MAX_DIRECT_CHARS + 1), {}, False),
        (" ", {}, False),
    ],
)
def test_direct_reply_eligibility(message, context, expected):
    assert lane.direct_reply_eligible(_body(message), _context(**context)) is expected


def test_direct_reply_eligibility_skips_offline(monkeypatch):
    monkeypatch.setattr("app.application.agent_runtime.chat.is_offline", lambda mode: True)
    assert lane.direct_reply_eligible(_body("正常", mode="offline"), _context()) is False


def _patch_answer(monkeypatch, content):
    from app.infrastructure.persona.llm_client_adapter import PersonaLlmClient

    call = AsyncMock(return_value={"choices": [{"message": {"content": content}}]})
    monkeypatch.setattr(PersonaLlmClient, "chat_completion", call)
    monkeypatch.setattr(
        "app.infrastructure.llm.model_admission.model_rate_limit_scope",
        lambda context: __import__("contextlib").nullcontext(),
    )
    monkeypatch.setattr(
        "app.infrastructure.tenant_scope.tenant_scope",
        lambda tenant: __import__("contextlib").nullcontext(),
    )
    monkeypatch.setattr(
        "app.application.agent_orchestrator.chat_trace.attach_chat_trace_run",
        lambda payload, **kwargs: {**payload, "run_id": "direct-run"},
    )
    return call


async def test_numbered_order_defers_to_enterprise_and_raw_reads_never_reach_model(monkeypatch):
    call = _patch_answer(monkeypatch, '{"action":"enterprise"}')
    assert await lane.direct_reply(Mock(), _body("发货单 12345 查一下"), _context()) is None
    call.assert_awaited_once()
    call.reset_mock()
    assert await lane.direct_reply(Mock(), _body("查询原始数据库表结构"), _context()) is None
    call.assert_not_awaited()


async def test_direct_reply_returns_payload_for_reply_action(monkeypatch):
    _patch_answer(monkeypatch, '{"action":"reply","reply":"我运行正常，随时可以开始。"}')
    payload = await lane.direct_reply(Mock(), _body(), _context())
    assert payload is not None
    assert payload["success"] is True
    assert payload["response"] == "我运行正常，随时可以开始。"
    assert payload["data"]["lane"] == "direct"
    assert payload["run_id"] == "direct-run"


@pytest.mark.parametrize(
    "content",
    [
        '{"action":"enterprise"}',
        "不是 JSON",
        '{"action":"reply","reply":"   "}',
        "{}",
    ],
)
async def test_direct_reply_defers_without_a_reply_decision(monkeypatch, content):
    _patch_answer(monkeypatch, content)
    assert await lane.direct_reply(Mock(), _body(), _context()) is None


@pytest.mark.parametrize(
    "content",
    [
        '{"action":"enterprise","action":"reply","reply":"yes"}',
        '{"action":"reply","reply":"one","reply":"two"}',
        '{"action":"reply","reply":true}',
        '{"action":"reply","reply":42}',
        '{"action":"reply","reply":["yes"]}',
        '{"action":"reply","reply":{"a":1}}',
        'prefix {"action":"reply","reply":"yes"}',
        '{"action":"reply","reply":"yes"} suffix',
        '{"action":"reply","reply":"yes","extra":1}',
        '{"action":"reply","reply":NaN}',
        '{"action":"reply","reply":1e999}',
        '{"action":"reply","reply":"\\ud800"}',
        None,
        {"action": "reply", "reply": "yes"},
    ],
)
async def test_direct_reply_rejects_ambiguous_protocol(monkeypatch, content):
    _patch_answer(monkeypatch, content)
    assert await lane.direct_reply(Mock(), _body(), _context()) is None


@pytest.mark.parametrize(
    "content, expected",
    [
        ('{"action":"reply","reply":"你好 🌱"}', "你好 🌱"),
        (' \n{"action":"reply","reply":"yes"}\t', "yes"),
    ],
)
async def test_direct_reply_accepts_exact_protocol(monkeypatch, content, expected):
    _patch_answer(monkeypatch, content)
    payload = await lane.direct_reply(Mock(), _body(), _context())
    assert payload is not None
    assert payload["response"] == expected


@pytest.mark.parametrize(
    "message",
    ["暂停流程", "中断流程", "停止流程", "取消流程", "/interrupt", " /INTERRUPT "],
)
async def test_workflow_interrupt_never_calls_direct_model(monkeypatch, message):
    call = _patch_answer(monkeypatch, '{"action":"reply","reply":"yes"}')
    context = _context(workflow_state={"step": "active"})
    assert await lane.direct_reply(Mock(), _body(message), context) is None
    call.assert_not_awaited()


async def test_direct_reply_defers_when_model_call_fails(monkeypatch):
    from app.infrastructure.persona.llm_client_adapter import PersonaLlmClient

    monkeypatch.setattr(
        PersonaLlmClient,
        "chat_completion",
        AsyncMock(side_effect=ConnectionError("upstream unavailable")),
    )
    monkeypatch.setattr(
        "app.infrastructure.llm.model_admission.model_rate_limit_scope",
        lambda context: __import__("contextlib").nullcontext(),
    )
    monkeypatch.setattr(
        "app.infrastructure.tenant_scope.tenant_scope",
        lambda tenant: __import__("contextlib").nullcontext(),
    )
    assert await lane.direct_reply(Mock(), _body(), _context()) is None


def _stream(direct_payload):
    async def backend(request, body, *, ai_tier):  # pragma: no cover - asserted via spy
        backend.calls += 1
        yield b"backend"
        return

    backend.calls = 0
    stream = CompatStream(
        admission=SimpleNamespace(context=lambda request, context, message: dict(context or {})),
        fast_paths=SimpleNamespace(prepare_online=AsyncMock(side_effect=AssertionError)),
        persona=SimpleNamespace(enrich=AsyncMock()),
        trace=lambda payload, **kwargs: payload,
        encode_event=lambda payload: payload,
        resolve_tier=lambda request: "standard",
        backend=backend,
        logger=__import__("logging").getLogger(__name__),
    )
    return stream, backend


async def test_stream_answers_directly_without_invoking_the_runtime(monkeypatch):
    from app.application.ai_chat.compat import entry

    _patch_answer(monkeypatch, '{"action":"reply","reply":"我在，正常。"}')
    stream, backend = _stream(None)
    saved = Mock()
    monkeypatch.setattr(entry, "assert_p2_elevated_claim_or_raise", Mock())
    monkeypatch.setattr(entry, "_admission", lambda: stream.admission)
    monkeypatch.setattr(entry, "_fast_paths", lambda: stream.fast_paths)
    monkeypatch.setattr(entry, "_xcagi_planner_stream_bytes_async", backend)
    monkeypatch.setattr(entry, "_record_stream_result", saved)
    events = []
    async for chunk in entry._prepared_chat_stream(Mock(), _body(), ai_tier="standard"):
        saved.assert_called_once()
        events.append(json.loads(chunk.decode().removeprefix("data:").strip()))
    assert saved.call_args.args[2:] == ("completed", asyncio.get_running_loop())
    assert backend.calls == 0
    assert "".join(event["text"] for event in events if event["type"] == "token") == "我在，正常。"
    assert events[-1]["type"] == "done"
    assert events[-1]["result"]["run_id"] == "direct-run"


async def test_stream_falls_back_to_the_runtime(monkeypatch):
    monkeypatch.setattr(
        "app.application.ai_chat.compat.direct_reply.direct_reply",
        AsyncMock(return_value=None),
    )
    stream, backend = _stream(None)
    events = [event async for event in stream.run(Mock(), _body(), ai_tier="standard")]
    assert backend.calls == 1
    assert events == [b"backend"]


@pytest.mark.parametrize("key", ["_chat_history_messages", "recent_messages"])
@pytest.mark.parametrize(
    "history",
    [[{"role": "assistant", "content": "SYNTHETIC_UNVERIFIED_PRIOR_REPLY"}], 7, 0, {}, "bad"],
)
async def test_direct_reply_defers_caller_history_before_model(monkeypatch, key, history):
    call = _patch_answer(monkeypatch, '{"action":"reply","reply":"yes"}')
    context = _context(**{key: history})
    assert not lane.direct_reply_eligible(_body(), context)
    assert await lane.direct_reply(Mock(), _body(), context) is None
    call.assert_not_awaited()


@pytest.mark.parametrize(
    "context",
    [{}, {"recent_messages": None}, {"_chat_history_messages": [], "recent_messages": []}],
)
def test_empty_history_keeps_direct_eligibility(context):
    assert lane.direct_reply_eligible(_body(), _context(**context))


@pytest.mark.parametrize("platform", [False, True])
def test_direct_router_uses_current_turn_and_defers_evidence_requests(platform):
    messages = lane._messages(_body("你好"), platform)
    assert [row["role"] for row in messages] == ["system", "user"]
    assert messages[1]["content"] == "你好"
    system = messages[0]["content"]
    assert ("小X" in system) is platform
    assert "历史、记忆、身份" in system
    assert ('"action":"read"' in system) is platform
