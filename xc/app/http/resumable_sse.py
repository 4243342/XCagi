"""Graceful shutdown for cursor-based, read-only subscriptions."""

from collections.abc import AsyncIterator

from anyio import Event
from fastapi.responses import StreamingResponse
from starlette.types import Receive, Scope, Send


class ResumableEventStream(StreamingResponse):
    def __init__(self, events: AsyncIterator[str], shutdown: Event) -> None:
        super().__init__(
            events,
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                "Connection": "keep-alive",
            },
        )
        self.shutdown = shutdown

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        from sse_starlette import EventSourceResponse

        # Routes already frame events and heartbeats. Pass bytes on the wire so
        # sse-starlette never wraps an existing event in a second data field.
        frames = (
            part.encode(self.charset) if isinstance(part, str) else bytes(part)
            async for part in self.body_iterator
        )
        response = EventSourceResponse(
            frames,
            ping=0,
            shutdown_event=self.shutdown,
            shutdown_grace_period=2,
            background=self.background,
            status_code=self.status_code,
        )
        response.raw_headers = self.raw_headers
        await response(scope, receive, send)
