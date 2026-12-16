"""Issue and slot admission before persona-enriched compatibility streaming."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import aclosing
from dataclasses import dataclass
from logging import Logger
from typing import Protocol

from fastapi import Request

from app.fastapi_routes.xcagi_compat_chat_models import XcagiCompatChatBody

from .admission import ChatAdmission
from .application import FastPaths, offline_turn
from .persona import PersonaEnricher
from .protocols import ChatTurn, Context, Payload


class StreamBackend(Protocol):
    def __call__(
        self, request: Request, body: XcagiCompatChatBody, *, ai_tier: str
    ) -> AsyncGenerator[bytes, None]: ...


class StreamTrace(Protocol):
    def __call__(
        self,
        payload: Payload,
        *,
        message: str,
        runtime_context: Context,
        user_id: str | None,
        source: str | None,
        channel: str,
        intent: str = "langgraph_chat",
    ) -> Payload: ...


@dataclass(frozen=True)
class CompatStream:
    admission: ChatAdmission
    fast_paths: FastPaths
    persona: PersonaEnricher
    trace: StreamTrace
    encode_event: Callable[[Payload], bytes]
    resolve_tier: Callable[[Request], str]
    backend: StreamBackend
    logger: Logger

    async def run(
        self, request: Request, body: XcagiCompatChatBody, *, ai_tier: str | None = None
    ) -> AsyncGenerator[bytes, None]:
        context = await asyncio.to_thread(
            self.admission.context, request, body.context, body.message
        )
        body.context = context

        from app.application.agent_runtime.chat import is_offline

        if is_offline(body.mode):
            turn = ChatTurn(body, body.message, context, "compat_chat_offline")
            result = offline_turn(request, turn, self.admission, self.fast_paths.business)
            payload = result.payload
            if result.replayed:
                yield self.encode_event({"type": "done", "result": payload})
                return
            reply = str(payload.get("response") or payload.get("message") or "")
            if reply:
                yield self.encode_event({"type": "token", "text": reply})
            yield self.encode_event(
                {
                    "type": "done",
                    "result": self.trace(
                        payload,
                        message=body.message,
                        runtime_context=result.context,
                        user_id=body.user_id,
                        source=body.source,
                        channel=turn.channel,
                    ),
                }
            )
            return
        # The online producer reads history and knowledge after revalidating the
        # actor. Only the attachment analyzer needs an earlier evidence pass.
        if context.get("kitten_analyzer"):
            await self.fast_paths.prepare_online(request, body, context)
        tier = ai_tier or self.resolve_tier(request)
        from app.fastapi_routes.xcagi_compat_chat_helpers import (
            _xcagi_chat_timeout_seconds,
            _xcagi_stream_idle_notice_seconds,
        )
        from app.infrastructure.chat_stream_lifetime import StreamLifetime, current_lifetime

        from .direct_reply import _failure, direct_reply

        loop = asyncio.get_running_loop()
        idle = _xcagi_chat_timeout_seconds()
        notices = _xcagi_stream_idle_notice_seconds()
        next_notice = 0.0
        updates: asyncio.Queue[Payload | None] = asyncio.Queue()

        def model_activity() -> None:
            if updates.empty():
                updates.put_nowait({"type": "model_activity"})

        def on_read(label: str) -> None:
            updates.put_nowait({"type": "tool_progress", "phase": "running", "label": label})

        lifetime = StreamLifetime()
        lifetime.observe_model_activity(lambda: loop.call_soon_threadsafe(model_activity))
        token = current_lifetime.set(lifetime)
        try:
            task = asyncio.create_task(direct_reply(request, body, context, on_read=on_read))
        finally:
            current_lifetime.reset(token)
        task.add_done_callback(lambda _: updates.put_nowait(None))
        try:
            while True:
                # Every content delta renews the wait. Only occasional status changes
                # need to enter durable replay, which reauthorizes each event.
                try:
                    update = await asyncio.wait_for(updates.get(), timeout=idle)
                except TimeoutError:
                    if task.done():
                        direct = await task
                    else:
                        direct = _failure("长时间未收到模型或查询进度，本轮未启动写入。", "chat_idle", lane="direct")
                    break
                if update is None:
                    direct = await task
                    break
                if update["type"] == "model_activity":
                    if loop.time() < next_notice:
                        continue
                    next_notice = loop.time() + notices
                yield self.encode_event(update)
        finally:
            if not task.done():
                lifetime.cancel()
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        if direct is not None:
            self.logger.info(
                "chat dispatch decision: dispatch_path=direct channel=compat_chat_stream tier=%s",
                tier,
            )
            # The outer stream publishes direct text together with the saved terminal event.
            yield self.encode_event({"type": "done", "result": direct})
            return
        await self.persona.enrich(request, body)
        self.logger.info(
            "chat dispatch decision: dispatch_path=xiaox channel=compat_chat_stream_xiaox tier=%s",
            tier,
        )
        async with aclosing(self.backend(request, body, ai_tier=tier)) as stream:
            async for chunk in stream:
                yield chunk
