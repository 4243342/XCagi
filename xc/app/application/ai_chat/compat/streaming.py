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
        from .direct_reply import direct_reply

        started = asyncio.get_running_loop().create_future()
        task = asyncio.create_task(direct_reply(request, body, context, on_read=started.set_result))
        try:
            await asyncio.wait((started, task), return_when=asyncio.FIRST_COMPLETED)
            if started.done():
                yield self.encode_event({
                    "type": "tool_progress", "phase": "running",
                    "label": f"正在读取{started.result()}（单项限时 10 秒）",
                })
            direct = await task
        finally:
            if not task.done():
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
