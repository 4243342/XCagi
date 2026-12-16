"""Streaming LangGraph chat implementation for the XCAGI compatibility endpoint."""

from __future__ import annotations

import asyncio
import contextvars
import importlib
import logging
import os
import threading
import time
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING, Any

from fastapi import Request

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from app.fastapi_routes.xcagi_compat_chat_helpers import XcagiCompatChatBody


def _facade():
    return importlib.import_module("app.fastapi_routes.xcagi_compat_chat_helpers")


def _is_workflow_control(message: str) -> bool:
    from app.domain.context.workflow_control_words import CANCEL_WORDS, CONFIRM_WORDS

    text = str(message or "").strip().lower().rstrip("。.!！")
    return text in CONFIRM_WORDS or text in CANCEL_WORDS


def _tool_heartbeat_seconds() -> float:
    raw = os.environ.get("XCAGI_CHAT_STREAM_TOOL_HEARTBEAT_SEC", "8").strip()
    try:
        value = float(raw)
    except ValueError:
        value = 8.0
    return max(0.2, min(value, 30.0))


def _progress(encode: Callable[[dict[str, Any]], bytes], phase: str, label: str) -> bytes:
    return encode({"type": "tool_progress", "phase": phase, "label": label, "text": label})


class _ToolRecordQueue:
    """收集工具执行线程推来的记录，唤醒 SSE 生产者即时取出。"""

    def __init__(self) -> None:
        self._items: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._wakeup: threading.Event | None = None

    def bind_wakeup(self, wakeup: threading.Event) -> None:
        with self._lock:
            self._wakeup = wakeup
            if self._items:
                wakeup.set()

    def push(self, *, sequence: int, record: dict[str, Any]) -> None:
        if not isinstance(record, dict):
            return
        with self._lock:
            self._items.append(record)
            if self._wakeup is not None:
                self._wakeup.set()

    def drain(self) -> list[dict[str, Any]]:
        with self._lock:
            items, self._items = self._items, []
        return items


class _StreamNoteQueue:
    """收集执行线程推来的即时思考说明，由 SSE 生产者实时取出。"""

    def __init__(self) -> None:
        self._items: list[str] = []
        self._lock = threading.Lock()
        self._wakeup: threading.Event | None = None

    def bind_wakeup(self, wakeup: threading.Event) -> None:
        with self._lock:
            self._wakeup = wakeup
            if self._items:
                wakeup.set()

    def push(self, note: str) -> None:
        text = str(note or "")
        if not text:
            return
        with self._lock:
            self._items.append(text)
            if self._wakeup is not None:
                self._wakeup.set()

    def drain(self) -> list[str]:
        with self._lock:
            items, self._items = self._items, []
        return items


def _heartbeats(
    fn: Callable[[], Any],
    label: str,
    sink: dict[str, Any],
    encode: Callable[[dict[str, Any]], bytes],
    tool_records: _ToolRecordQueue | None = None,
    notes: _StreamNoteQueue | None = None,
    deltas: _StreamNoteQueue | None = None,
    streamed: list[str] | None = None,
    model_activity: _StreamNoteQueue | None = None,
    queued_runs: _StreamNoteQueue | None = None,
) -> Iterator[bytes]:
    """Run blocking local work off the producer and keep the stream observably alive."""
    box: dict = {}
    note_sequence = 0
    delivered = streamed if streamed is not None else []
    wakeup = threading.Event()
    finished = threading.Event()
    for queue in (tool_records, notes, deltas, model_activity, queued_runs):
        if queue is not None:
            queue.bind_wakeup(wakeup)

    def run() -> None:
        from app.application.agent_task_context import queued_chat_observer
        from app.utils.operational_errors import BOUNDARY_ERRORS

        token = queued_chat_observer.set(queued_runs.push if queued_runs is not None else None)
        try:
            box["value"] = fn()
        except BOUNDARY_ERRORS as exc:
            box["error"] = exc
        finally:
            queued_chat_observer.reset(token)
            finished.set()
            wakeup.set()

    def tool_lines() -> Iterator[bytes]:
        if tool_records is None:
            return
        for record in tool_records.drain():
            yield encode({"type": "tool_call", **record})

    def note_lines() -> Iterator[bytes]:
        nonlocal note_sequence
        if notes is None:
            return
        for note in notes.drain():
            note_sequence += 1
            yield encode({"type": "thinking", "id": f"think-{note_sequence}", "delta": note})

    def queue_lines() -> Iterator[bytes]:
        if queued_runs is not None:
            for run_id in queued_runs.drain():
                yield encode({
                    "type": "tool_progress", "phase": "queued", "run_id": run_id,
                    "agent_run_id": run_id, "label": "任务已入队，等待执行",
                })

    def delta_lines() -> Iterator[bytes]:
        if deltas is None:
            return
        for text in deltas.drain():
            delivered.append(text)
            yield encode({"type": "token", "text": text})

    def model_lines() -> Iterator[bytes]:
        if model_activity is not None:
            for _ in model_activity.drain():
                yield encode({"type": "model_activity"})

    thread = threading.Thread(target=contextvars.copy_context().run, args=(run,), daemon=True)
    thread.start()
    interval = _tool_heartbeat_seconds()
    next_heartbeat = time.monotonic() + interval
    while not finished.is_set():
        # Clear before draining: a concurrent push during or after a drain
        # leaves the wakeup set, so no event waits for the heartbeat deadline.
        wakeup.clear()
        yield from tool_lines()
        yield from note_lines()
        yield from queue_lines()
        yield from model_lines()
        yield from delta_lines()
        if finished.is_set():
            break
        now = time.monotonic()
        if now >= next_heartbeat:
            next_heartbeat = now + interval
            yield _progress(encode, "heartbeat", label)
        wakeup.wait(max(0.0, next_heartbeat - time.monotonic()))
    yield from tool_lines()
    yield from note_lines()
    yield from queue_lines()
    yield from model_lines()
    yield from delta_lines()
    if "error" in box:
        raise box["error"]
    sink["value"] = box.get("value")


def _token_events(
    encode: Callable[[dict[str, Any]], bytes],
    text: str,
    already: str = "",
    chunk_size: int = 80,
) -> Iterator[bytes]:
    """下发最终正文；已经流式送达的前缀不重复发送。"""
    if already and text.startswith(already):
        text = text[len(already) :]
    chunks = [text[start : start + chunk_size] for start in range(0, len(text), chunk_size)]
    for index, chunk in enumerate(chunks):
        if not chunk:
            continue
        yield encode({"type": "token", "text": chunk})
        if index + 1 < len(chunks):
            time.sleep(0.012)


def _xcagi_planner_stream_bytes(request: Request, body: XcagiCompatChatBody, *, ai_tier: str):
    """Execute every online stream through the scoped Xiaox-backed chat service."""
    from app.application.agent_runtime.chat import is_offline

    facade = _facade()
    encode = facade._sse_event_line
    control = _is_workflow_control(str(body.message or ""))
    if is_offline(body.mode):
        from app.application.ai_chat.compat.entry import execute_compat_chat

        # The sync producer runs in its owned worker. Reuse JSON admission,
        # authorization, local handlers and receipts rather than a second lane.
        # Yield before that work: the first-event watch is 20s and would cancel
        # a confirmed rebuild that has not yet produced a byte.
        label = "正在执行已确认的任务" if control else "正在处理本地任务"
        yield _progress(encode, "running", label)
        sink: dict = {}
        yield from _heartbeats(
            lambda: asyncio.run(execute_compat_chat(request, body)),
            label,
            sink,
            encode,
        )
        payload = sink["value"]
        yield from _token_events(encode, str(payload["response"] or ""))
        yield encode({"type": "done", "result": payload})
        return
    sse_event_line = encode
    if control:
        yield _progress(encode, "running", "正在执行已确认的任务")
    else:
        yield _progress(encode, "started", "正在处理任务")

    from app.application import get_ai_chat_app_service
    from app.application.agent_task_context import scoped_conversation_user_id
    from app.application.ai_chat.compat.runtime import resolve_file_context
    from app.fastapi_routes.xcagi_compat_chat_helpers import (
        create_modstore_openai_client_from_request,
    )
    from app.infrastructure.llm.client import llm_client_factory_scope
    from app.infrastructure.tenant_scope import tenant_scope

    runtime_context, _ = facade._merge_runtime_context_with_message_paths(
        body.context, body.message
    )
    runtime_context = facade._runtime_context_with_authenticated_actor(request, runtime_context)
    runtime_context = facade.runtime_context_with_tier(runtime_context, ai_tier)
    from app.application.ai_chat.chat_evidence import prepare_chat_evidence

    runtime_context = prepare_chat_evidence(request, runtime_context, str(body.message or ""))
    runtime_context.setdefault(
        "conversation_id",
        runtime_context.get("session_id")
        or str(body.user_id or runtime_context.get("local_user_id") or "default"),
    )
    runtime_context.pop("_chat_evidence_prepared_marker", None)
    runtime_context["message"] = str(body.message or "")
    body.context = runtime_context
    scoped_user_id = scoped_conversation_user_id(str(body.user_id or "default"), runtime_context)

    allowed, required = facade._ensure_chat_db_read_authorized(
        request, message=body.message, provided_token=body.db_read_token
    )
    if not allowed and required:
        payload = facade._token_required_payload(dict(required))
        payload = facade.attach_chat_trace_run(
            payload,
            message=body.message,
            runtime_context=runtime_context,
            user_id=body.user_id,
            source=body.source,
            channel="compat_chat_stream_authorization",
        )
        yield sse_event_line({"type": "token", "text": str(payload.get("response") or "需要授权")})
        yield sse_event_line({"type": "requires_token", **payload})
        return
    if allowed and facade._message_requires_db_read_token(body.message):
        runtime_context["chat_db_read_authorized"] = True

    interrupt = facade.planner_workflow_interrupt_reply(body.message)
    if interrupt is not None:
        cleared = facade.runtime_context_after_workflow_interrupt(runtime_context)
        payload = facade._xcagi_compat_reply_payload(interrupt, runtime_context_update=cleared)
        payload = facade.attach_chat_trace_run(
            payload,
            message=body.message,
            runtime_context=cleared,
            user_id=body.user_id,
            source=body.source,
            channel="compat_chat_stream_interrupt",
        )
        yield sse_event_line({"type": "token", "text": interrupt})
        yield sse_event_line({"type": "done", "result": payload})
        return

    service = get_ai_chat_app_service()
    tenant_id = runtime_context.get("tenant_id")
    tenant_id = int(tenant_id) if tenant_id is not None else None
    try:

        def _chat():
            with (
                tenant_scope(tenant_id),
                llm_client_factory_scope(
                    lambda: create_modstore_openai_client_from_request(request)
                ),
            ):
                return service.process_chat(
                    user_id=scoped_user_id,
                    message=str(body.message or ""),
                    context=runtime_context,
                    source=body.source,
                    file_context=resolve_file_context(runtime_context),
                )

        # 普通对话同样可能是几十秒的工具/审批链路；必须持续发心跳，
        # 否则前端 40s 无事件会误判超时（即使后端随后成功完成）。
        sink = {}
        # 工具执行线程会把起止记录推进本队列，心跳时转成 tool_call 事件，
        # 前端据此实时长出「执行链」，不必等整轮结束回填。
        tool_records: _ToolRecordQueue | None = _ToolRecordQueue()
        notes: _StreamNoteQueue | None = _StreamNoteQueue()
        model_activity: _StreamNoteQueue | None = _StreamNoteQueue()
        deltas: _StreamNoteQueue | None = _StreamNoteQueue()
        streamed: list[str] = []
        try:
            from app.infrastructure.chat_stream_lifetime import (
                watch_stream_deltas,
                watch_stream_model_activity,
                watch_stream_notes,
                watch_stream_tool_records,
            )
            from app.utils.operational_errors import BOUNDARY_ERRORS

            assert tool_records is not None
            assert notes is not None
            assert model_activity is not None
            assert deltas is not None
            watch_stream_tool_records(tool_records.push)
            watch_stream_notes(notes.push)
            watch_stream_model_activity(lambda: model_activity.push("active"))
            watch_stream_deltas(deltas.push)
        except BOUNDARY_ERRORS:  # 观测通道不可用时不阻断对话
            tool_records = None
            notes = None
            model_activity = None
            deltas = None
        yield from _heartbeats(
            _chat,
            "正在执行已确认的任务" if control else "正在处理任务",
            sink,
            encode,
            tool_records,
            notes,
            deltas,
            streamed,
            model_activity,
            queued_runs=_StreamNoteQueue(),
        )
        payload = sink["value"]
    except facade.RECOVERABLE_ERRORS as exc:
        from app.infrastructure.chat_stream_lifetime import current_lifetime

        lifetime = current_lifetime.get()
        if lifetime is not None and lifetime.run_snapshot is not None:
            raise
        error = facade._xcagi_chat_http_exc(exc)
        message = error.detail if isinstance(error.detail, str) else str(error.detail)
        yield sse_event_line(
            {"type": "error", "message": message, "status_code": error.status_code}
        )
        return

    if not isinstance(payload, dict):
        payload = facade._xcagi_compat_reply_payload(str(payload))
    if not payload.get("run_id") and not payload.get("agent_run_id"):
        payload = facade.attach_chat_trace_run(
            payload,
            message=body.message,
            runtime_context=runtime_context,
            user_id=body.user_id,
            source=body.source,
            channel="compat_chat_stream_langgraph",
        )
    response_text = str(payload.get("response") or payload.get("message") or "")
    # A queue receipt remains available in done for older clients. It is
    # never a model token, a tool call, or a completed answer.
    queued = payload.get("runtime") == "xiaox" and payload.get("execution_state") == "queued"
    if response_text and not queued:
        streamed_text = "".join(streamed)
        if streamed_text and not response_text.startswith(streamed_text):
            logger.warning(
                "chat stream tail mismatch full=%s streamed=%s",
                len(response_text),
                len(streamed_text),
            )
        yield from _token_events(sse_event_line, response_text, streamed_text)
    yield sse_event_line({"type": "done", "result": payload})
