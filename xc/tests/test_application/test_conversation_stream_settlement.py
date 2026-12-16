"""Original queued-stream persistence and cancellation settlement regressions."""

import asyncio
import json
from unittest.mock import Mock

import pytest

from app.application.ai_chat.compat import entry as compat
from tests.test_application.test_conversation_turn_boundaries import _body
from tests.test_application.test_conversation_turn_boundaries import (
    dynamic_chat_runtime as dynamic_chat_runtime,
)
from tests.test_application.test_conversation_turn_boundaries import runtime as runtime
from tests.test_application.test_conversation_turn_boundaries import runtime_entry as runtime_entry
from tests.test_application.test_conversation_turn_boundaries import trusted_actor as trusted_actor


async def test_queue_stream_precedes_history_write_without_speaking_ack(runtime, monkeypatch):
    """The authenticated run is observable even if transcript persistence stalls."""
    import threading

    from app.application.agent_task_context import observed_chat_run
    from app.application.ai_chat import chat_evidence

    body = _body(message="请帮我检查当前服务器运行状态、自治健康和待审变更申请")
    evidence = Mock(side_effect=lambda request, context, message: dict(context))
    monkeypatch.setattr(chat_evidence, "prepare_chat_evidence", evidence)
    persist = runtime.service._persist_chat_turn
    unblock = threading.Event()
    writing = threading.Event()

    def slow_save(*args):
        writing.set()
        assert unblock.wait(10)
        return persist(*args)

    runtime.service._persist_chat_turn = slow_save
    receipt = {"turn_id": "boundary-turn"}
    token = observed_chat_run.set(receipt)
    chunks = []
    try:
        async with asyncio.timeout(18):
            async for chunk in compat.compat_chat_stream_async(runtime.actor.request, body):
                event = json.loads(chunk.removeprefix(b"data: "))
                chunks.append(event)
                if event.get("phase") == "queued":
                    assert event["type"] == "tool_progress"
                    assert event["turn_id"] == receipt["turn_id"]
                    assert event["run_id"] == receipt["run_id"] == event["agent_run_id"]
                    assert await asyncio.to_thread(writing.wait, 5)
                    assert runtime.compiled.transports == []
                    unblock.set()
    finally:
        unblock.set()
        observed_chat_run.reset(token)
    assert chunks[0]["phase"] == "accepted"
    assert sum(row.get("phase") == "queued" for row in chunks) == 1
    assert not any(row["type"] in {"tool_call", "token"} for row in chunks)
    assert chunks[-1]["type"] == "done"
    assert chunks[-1]["result"]["execution_state"] == "queued"
    assert chunks[-1]["result"]["run_id"] == receipt["run_id"]
    assert chunks[-1]["result"]["history_persistence"]["status"] == "saved"
    evidence.assert_called_once()


async def test_reserved_stream_does_not_rebind_or_overwrite_a_settling_reply(runtime, monkeypatch):
    import threading

    from app.fastapi_routes.domains.conversation import chat_routes

    request = runtime.actor.request
    prepared = chat_routes._prepare_compat_chat_body(request, _body())
    revision = prepared.context["_conversation_revision"]
    monkeypatch.setattr(compat, "_prepare_compat_chat_body", Mock(side_effect=AssertionError))
    writing = threading.Event()
    unblock = threading.Event()
    settlements = []

    async def completed(*args, **kwargs):
        yield compat._sse_event({"type": "done", "result": {"success": True, "response": "正常"}})

    producer_loop = asyncio.get_running_loop()

    def persist(body, payload, *, loop):
        assert loop is producer_loop
        assert body.context["_conversation_revision"] == revision
        writing.set()
        assert unblock.wait(5)

    monkeypatch.setattr(compat.CompatStream, "run", completed)
    monkeypatch.setattr(compat, "_persist_compat_chat_turn", persist)
    monkeypatch.setattr(compat, "_settle_dialogue_turn", lambda b, p, status: settlements.append(status))
    stream = chat_routes.compat_chat_stream_async(request, prepared, ai_tier="standard")
    assert json.loads((await anext(stream)).removeprefix(b"data: "))["phase"] == "accepted"
    delivery = asyncio.create_task(anext(stream))
    try:
        assert await asyncio.to_thread(writing.wait, 3)
        delivery.cancel()
        await asyncio.sleep(0)
        assert not delivery.done() and settlements == []
    finally:
        unblock.set()
    with pytest.raises(asyncio.CancelledError):
        await delivery
    assert settlements == ["completed"]
