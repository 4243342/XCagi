"""Authenticated Agent event history and streaming endpoints."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from anyio import Event
from fastapi import Depends, Query
from fastapi.responses import JSONResponse, StreamingResponse

from app.application.agent_orchestrator import AgentOrchestrator
from app.application.agent_orchestrator.run_events import EventCursorExpired, events_after
from app.domain.task_lifecycle.adapters import AGENT_TERMINAL_STATES
from app.fastapi_routes.domains.agent.route_support import (
    internal_error_response as _internal_error_response,
)
from app.fastapi_routes.domains.agent.route_support import (
    owned_run as _owned_run,
)
from app.fastapi_routes.domains.agent.route_support import (
    public_event_dict as _public_event_dict,
)
from app.fastapi_routes.domains.agent.route_support import (
    success as _success,
)
from app.fastapi_routes.domains.agent.task_routes import router
from app.http.resumable_sse import ResumableEventStream
from app.infrastructure.auth.agent_principal import AgentPrincipal, require_agent_principal
from app.infrastructure.auth.agent_stream import StreamAuthorizer, require_stream_authorizer
from app.utils.json_safe import json_safe
from app.utils.operational_errors import RECOVERABLE_ERRORS

_STREAM_HEARTBEAT_SECONDS = 5.0


@router.get("/api/agent/runs/{run_id}/events", response_model=None)
def list_agent_run_events(
    run_id: str,
    after_event_id: str | None = Query(default=None),
    principal: AgentPrincipal = Depends(require_agent_principal),
) -> dict[str, Any] | JSONResponse:
    try:
        orchestrator = AgentOrchestrator()
        run, error = _owned_run(orchestrator, run_id, principal)
        if error is not None:
            return error
        assert run is not None
        events = events_after(run_id, run.events, after_event_id)
        return _success([_public_event_dict(event) for event in events], count=len(events))
    except EventCursorExpired as exc:
        return JSONResponse(exc.to_dict(), status_code=409)
    except RECOVERABLE_ERRORS:
        return _internal_error_response("list agent run events")


@router.get("/api/agent/runs/{run_id}/events/stream", response_model=None)
async def stream_agent_run_events(
    run_id: str,
    after_event_id: str | None = Query(default=None),
    principal: AgentPrincipal = Depends(require_agent_principal),
    authorize: StreamAuthorizer = Depends(require_stream_authorizer),
) -> StreamingResponse | JSONResponse:
    def check_owner():
        return _owned_run(AgentOrchestrator(), run_id, principal)

    def read_events(cursor: str | None):
        # Each SQL get materializes the full run, including its event ledger.
        # Check ownership, cursor and finality against the same committed version.
        current, error = check_owner()
        if error is not None or current is None:
            return [], True
        events = events_after(run_id, current.events, cursor)
        return events, current.status in AGENT_TERMINAL_STATES

    _, error = await asyncio.to_thread(check_owner)
    if error is not None:
        return error

    shutdown = Event()

    async def event_stream():
        cursor = after_event_id
        deadline = time.monotonic() + 60.0
        last_write = time.monotonic()
        while not shutdown.is_set() and time.monotonic() < deadline:
            if not await authorize():
                break
            try:
                events, terminal = await asyncio.to_thread(read_events, cursor)
            except EventCursorExpired as exc:
                if await authorize():
                    yield f"event: stream.resync_required\ndata: {json.dumps(exc.to_dict())}\n\n"
                break
            for event in events:
                if not await authorize():
                    yield "event: stream.closed\ndata: {}\n\n"
                    return
                cursor = event.event_id
                last_write = time.monotonic()
                yield f"id: {event.event_id}\nevent: {event.event_type}\ndata: {json.dumps(json_safe(_public_event_dict(event)), ensure_ascii=False)}\n\n"
            if terminal and not events:
                break
            if not events and time.monotonic() - last_write >= _STREAM_HEARTBEAT_SECONDS:
                last_write = time.monotonic()
                yield ": keep-alive\n\n"
            await asyncio.sleep(0.25)
        yield "event: stream.closed\ndata: {}\n\n"

    return ResumableEventStream(event_stream(), shutdown)
