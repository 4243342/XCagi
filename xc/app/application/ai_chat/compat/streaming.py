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
        await self.persona.enrich(request, body)
        tier = ai_tier or self.resolve_tier(request)
        from .direct_reply import direct_reply

        direct = await direct_reply(request, body, context)
        if direct is not None:
            self.logger.info(
                "chat dispatch decision: dispatch_path=direct channel=compat_chat_stream tier=%s",
                tier,
            )
            reply = str(direct.get("response") or "")
            for start in range(0, len(reply), 80):
                yield self.encode_event({"type": "token", "text": reply[start : start + 80]})
            yield self.encode_event({"type": "done", "result": direct})
            return
        self.logger.info(
            "chat dispatch decision: dispatch_path=xiaox channel=compat_chat_stream_xiaox tier=%s",
            tier,
        )
        async with aclosing(self.backend(request, body, ai_tier=tier)) as stream:
            async for chunk in stream:
                yield chunk
