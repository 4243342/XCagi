"""Confirmed workflow turns must survive the 20s first-event watch."""

from __future__ import annotations

import json
import threading
import time
from unittest.mock import MagicMock, patch

import pytest

from app.application.ai_chat.compat import helpers as ch


def _payloads(chunks: list[bytes]) -> list[dict]:
    return [json.loads(chunk.decode("utf-8")[len("data: ") :].strip()) for chunk in chunks]


@pytest.mark.asyncio
async def test_silence_before_the_first_event_still_times_out(monkeypatch):
    monkeypatch.setattr(ch, "_xcagi_stream_first_token_timeout_seconds", lambda: 0.2)
    monkeypatch.setattr(ch, "_xcagi_chat_timeout_seconds", lambda: 2.0)

    def silent(*_args, **_kwargs):
        time.sleep(0.45)
        yield ch._sse_event_line({"type": "done", "result": {"success": True, "response": "太晚"}})

    monkeypatch.setattr(ch, "_xcagi_planner_stream_bytes", silent)
    chunks = [
        chunk
        async for chunk in ch._xcagi_planner_stream_bytes_async(
            MagicMock(), ch.XcagiCompatChatBody(message="hello"), ai_tier="standard"
        )
    ]
    events = _payloads(chunks)
    assert events[-1]["type"] == "error"
    assert events[-1]["execution_outcome"] == "unknown"


@pytest.mark.asyncio
async def test_running_progress_extends_the_chat_budget(monkeypatch):
    monkeypatch.setattr(ch, "_xcagi_stream_first_token_timeout_seconds", lambda: 0.2)
    monkeypatch.setattr(ch, "_xcagi_chat_timeout_seconds", lambda: 0.3)

    def working(*_args, **_kwargs):
        yield ch._sse_event_line(
            {"type": "tool_progress", "phase": "running", "label": "正在执行已确认的任务"}
        )
        time.sleep(0.22)
        yield ch._sse_event_line(
            {"type": "tool_progress", "phase": "running", "label": "正在执行已确认的任务"}
        )
        time.sleep(0.22)
        yield ch._sse_event_line({"type": "done", "result": {"success": True, "response": "完成"}})

    monkeypatch.setattr(ch, "_xcagi_planner_stream_bytes", working)
    chunks = [
        chunk
        async for chunk in ch._xcagi_planner_stream_bytes_async(
            MagicMock(), ch.XcagiCompatChatBody(message="确认"), ai_tier="standard"
        )
    ]
    events = _payloads(chunks)
    assert events[-1]["type"] == "done"
    assert events[-1]["result"]["response"] == "完成"


@pytest.mark.asyncio
async def test_confirm_reports_progress_before_slow_knowledge_init(monkeypatch):
    """office-docking rebuild confirmation used to die at the 20s first-event cap."""
    monkeypatch.setattr(ch, "_xcagi_stream_first_token_timeout_seconds", lambda: 0.2)
    monkeypatch.setattr(ch, "_xcagi_chat_timeout_seconds", lambda: 2.0)
    order: list[str] = []

    def slow_evidence(_request, ctx, _message):
        order.append("evidence")
        time.sleep(0.45)
        return dict(ctx or {})

    service = MagicMock()

    def process_chat(**_kwargs):
        order.append("chat")
        return {
            "success": True,
            "response": "索引重建已开始",
            "data": {"action": "workflow_started"},
        }

    service.process_chat.side_effect = process_chat
    request = MagicMock(headers={}, cookies={})
    body = ch.XcagiCompatChatBody(
        message="确认", user_id="web_pro_session", source="normal", mode="online"
    )
    with (
        patch("app.application.get_ai_chat_app_service", return_value=service),
        patch("app.application.ai_chat.chat_evidence.prepare_chat_evidence", slow_evidence),
        patch.object(
            ch,
            "_runtime_context_with_authenticated_actor",
            side_effect=lambda _r, c: {**dict(c or {}), "local_user_id": 17},
        ),
        patch.object(ch, "runtime_context_with_tier", side_effect=lambda c, _t: c),
        patch.object(ch, "_ensure_chat_db_read_authorized", return_value=(True, None)),
        patch.object(ch, "_message_requires_db_read_token", return_value=False),
        patch.object(ch, "planner_workflow_interrupt_reply", return_value=None),
    ):
        chunks = [
            chunk
            async for chunk in ch._xcagi_planner_stream_bytes_async(
                request, body, ai_tier="standard"
            )
        ]
    events = _payloads(chunks)
    assert events[0]["type"] == "tool_progress"
    assert events[0]["phase"] == "running"
    assert order == ["evidence", "chat"]
    assert events[-1]["type"] == "done"
    assert events[-1]["result"]["response"] == "索引重建已开始"
    assert not any(event.get("type") == "error" for event in events)


def test_heartbeats_forward_thinking_notes_and_tool_events():
    """执行线程推来的思考说明与工具事件必须在心跳切片里即时转发。"""
    from app.application.ai_chat.compat import stream_worker as stream

    notes = stream._StreamNoteQueue()
    tools = stream._ToolRecordQueue()

    def work():
        notes.push("正在分析需求，生成执行计划…")
        time.sleep(0.05)
        tools.push(sequence=1, record={"phase": "started", "node_id": "n1", "tool_id": "excel"})
        notes.push("已生成 1 步执行计划：excel.read")
        time.sleep(0.05)
        return {"ok": True}

    sink: dict = {}
    events = _payloads(
        list(stream._heartbeats(work, "处理中", sink, ch._sse_event_line, tools, notes))
    )
    kinds = [event["type"] for event in events]
    assert "thinking" in kinds
    assert "tool_call" in kinds
    thinking = [event for event in events if event["type"] == "thinking"]
    assert thinking[0]["id"] == "think-1"
    assert thinking[0]["delta"] == "正在分析需求，生成执行计划…"
    assert [event["delta"] for event in thinking] == [
        "正在分析需求，生成执行计划…",
        "已生成 1 步执行计划：excel.read",
    ]
    assert sink["value"] == {"ok": True}


def test_token_events_chunk_final_text():
    from app.application.ai_chat.compat import stream_worker as stream

    events = _payloads(list(stream._token_events(ch._sse_event_line, "字" * 170)))
    assert [len(event["text"]) for event in events] == [80, 80, 10]
    assert "".join(event["text"] for event in events) == "字" * 170


def test_stream_queues_signal_waiting_producer():
    from app.application.ai_chat.compat import stream_worker as stream

    wakeup = threading.Event()
    notes = stream._StreamNoteQueue()
    tools = stream._ToolRecordQueue()
    # An event already queued before binding must remain observable.
    notes.push("queued before binding")
    notes.bind_wakeup(wakeup)
    assert wakeup.is_set()
    assert notes.drain() == ["queued before binding"]
    wakeup.clear()

    tools.bind_wakeup(wakeup)
    tools.push(sequence=1, record={"phase": "started"})
    assert wakeup.is_set()
    assert tools.drain() == [{"phase": "started"}]
    wakeup.clear()

    notes.push("new note")
    assert wakeup.is_set()
    assert notes.drain() == ["new note"]


def test_real_delta_is_forwarded_before_worker_completes():
    from app.application.ai_chat.compat import stream_worker as stream

    release = threading.Event()
    deltas = stream._StreamNoteQueue()
    sink: dict = {}
    delivered: list[str] = []

    def work():
        deltas.push("首个有效正文")
        assert release.wait(3), "producer did not deliver the queued delta"
        deltas.push("后续正文")
        return {"ok": True}

    with patch.object(stream, "_tool_heartbeat_seconds", return_value=30.0):
        chunks = stream._heartbeats(
            work, "处理中", sink, ch._sse_event_line, deltas=deltas, streamed=delivered
        )
        try:
            assert _payloads([next(chunks)]) == [{"type": "token", "text": "首个有效正文"}]
            assert not sink
            release.set()
            assert _payloads(list(chunks)) == [{"type": "token", "text": "后续正文"}]
        finally:
            release.set()
            chunks.close()
    assert delivered == ["首个有效正文", "后续正文"]
    assert sink == {"value": {"ok": True}}


def test_idle_worker_still_emits_running_heartbeat():
    from app.application.ai_chat.compat import stream_worker as stream

    release = threading.Event()
    sink: dict = {}

    def work():
        assert release.wait(3), "idle heartbeat was not delivered"
        return {"ok": True}

    with patch.object(stream, "_tool_heartbeat_seconds", return_value=0.02):
        chunks = stream._heartbeats(work, "处理中", sink, ch._sse_event_line)
        try:
            event = _payloads([next(chunks)])[0]
            assert event["type"] == "tool_progress"
            assert event["phase"] == "running"
            release.set()
            list(chunks)
        finally:
            release.set()
            chunks.close()
    assert sink == {"value": {"ok": True}}
