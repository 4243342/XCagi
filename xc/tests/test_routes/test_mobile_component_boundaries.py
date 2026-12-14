"""Mobile HTTP composition, resource ownership, and scoped data regressions."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from collections.abc import AsyncGenerator, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import BackgroundTasks, FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from app.application.im_app_service import ImApplicationService
from app.db.db_base import Base
from app.db.models.ai import AIConversation, AIConversationSession
from app.db.models.approval import ApprovalFlow, ApprovalFlowNode, ApprovalRequest
from app.db.models.mobile_device import MobileDeviceToken
from app.db.models.purchase_unit import PurchaseUnit
from app.db.models.shipment import ShipmentRecord
from app.db.models.user import Session as HostSession
from app.db.models.user import User
from app.fastapi_routes import mobile_api
from app.fastapi_routes import mobile_api_extensions as routes
from app.fastapi_routes.mobile_extensions.read_models import MobileReadModels, MobileReadModelsPorts
from app.fastapi_routes.mobile_extensions.routes_admin import AdminRoutes
from app.fastapi_routes.mobile_extensions.routes_cs_contacts import (
    ContactRoutes,
    ContactRoutesPorts,
)
from app.fastapi_routes.mobile_extensions.routes_devices import DeviceRoutes
from app.fastapi_routes.mobile_extensions.routes_employee_chat import (
    EmployeeChatRoutes,
    EmployeeChatRoutesPorts,
)
from app.fastapi_routes.mobile_extensions.routes_worklists import (
    WorklistRoutes,
    WorklistRoutesPorts,
)
from app.infrastructure.tenant_scope import tenant_scope
from app.security.mobile_jwt import issue_mobile_tokens
from app.utils.time import utc_now_naive
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor


@dataclass
class Principal:
    id: int = 71
    username: str = "synthetic-mobile-user"
    is_active: bool = True


async def _principal() -> Principal:
    return Principal()


def _request() -> Request:
    return Request({"type": "http", "headers": [], "method": "POST", "path": "/"})


def _payload(response: object) -> dict[str, Any]:
    if isinstance(response, JSONResponse):
        return cast("dict[str, Any]", json.loads(bytes(response.body)))
    assert isinstance(response, dict)
    return response


def _events(text: str) -> list[dict[str, Any]]:
    return [json.loads(line[6:]) for line in text.splitlines() if line.startswith("data: ")]


@pytest.mark.asyncio
async def test_anonymous_employee_stream_never_starts_executor(monkeypatch):
    execute = MagicMock(return_value={"success": True, "result": {"response": "fake reply"}})
    monkeypatch.setattr(
        "app.application.employee_runtime.executor.execute_employee_task_local", execute
    )
    app = FastAPI()
    app.include_router(routes.extension_router, prefix="/api/mobile/v1")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://mobile.test"
    ) as client:
        response = await client.post(
            "/api/mobile/v1/employees/fake-employee/chat/stream", json={"message": "fake message"}
        )
    assert response.status_code == 401
    assert response.json()["success"] is False
    execute.assert_not_called()


@pytest.fixture
def super_stream(monkeypatch, trusted_actor):
    actor = trusted_actor(user_id=71, role="admin")
    with actor.factory.begin() as db:
        db.get(HostSession, actor.session_row_id).account_kind = "admin"
    service = SimpleNamespace(invoke_stream=MagicMock(), request=actor.request)
    monkeypatch.setattr(routes, "CodexSuperEmployeeService", lambda: service)
    return service


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["close", "cancel"])
async def test_super_employee_stream_closes_owned_iterator(super_stream, ending):
    closed = asyncio.Event()

    async def events() -> AsyncGenerator[dict[str, Any], None]:
        try:
            yield {"type": "token", "text": "fake"}
            yield {"type": "done"}
        finally:
            await asyncio.sleep(0)
            closed.set()

    source = events()
    super_stream.invoke_stream.return_value = source
    response = await routes._stream_super_employee_invoke(
        super_stream.request, "codex", {"message": "fake"}, Principal()
    )
    assert isinstance(response, StreamingResponse)
    outer = cast("AsyncGenerator[bytes, None]", response.body_iterator)
    try:
        assert b'"type": "token"' in await anext(outer)
        if ending == "close":
            await outer.aclose()
        else:
            with pytest.raises(asyncio.CancelledError):
                await outer.athrow(asyncio.CancelledError())
        assert closed.is_set()
    finally:
        await outer.aclose()
        await source.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [False, True])
async def test_service_completion_and_failure_close_before_http_end(super_stream, failure):
    closed = asyncio.Event()

    async def events() -> AsyncGenerator[dict[str, Any], None]:
        try:
            yield {"type": "token", "text": "synthetic"}
            if failure:
                raise RuntimeError("synthetic service error")
            yield {"type": "done", "result": {"response": "synthetic"}}
        finally:
            closed.set()

    super_stream.invoke_stream.side_effect = lambda **kwargs: events()
    response = await routes._stream_super_employee_invoke(
        super_stream.request, "codex", {"message": "fake"}, Principal()
    )
    assert isinstance(response, StreamingResponse)
    text = b"".join([cast("bytes", chunk) async for chunk in response.body_iterator]).decode()
    assert [event["type"] for event in _events(text)] == ["token", "error" if failure else "done"]
    assert closed.is_set()


@pytest.mark.asyncio
async def test_actual_streaming_response_disconnect_closes_service(super_stream):
    sent = asyncio.Event()
    closed = asyncio.Event()
    pending = asyncio.Event()
    read_tasks: list[asyncio.Task | None] = []

    async def events() -> AsyncGenerator[dict[str, Any], None]:
        try:
            read_tasks.append(asyncio.current_task())
            yield {"type": "token", "text": "synthetic"}
            read_tasks.append(asyncio.current_task())
            await pending.wait()
        finally:
            # Multiple checkpoints expose repeated AnyIO cancellation during cleanup.
            for _ in range(3):
                await asyncio.sleep(0)
            closed.set()

    super_stream.invoke_stream.side_effect = lambda **kwargs: events()
    response = await routes._stream_super_employee_invoke(
        super_stream.request, "codex", {"message": "fake"}, Principal()
    )
    messages: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        messages.append(message)
        if message["type"] == "http.response.body" and message.get("body"):
            sent.set()

    async def receive() -> dict[str, Any]:
        await sent.wait()
        return {"type": "http.disconnect"}

    await asyncio.wait_for(
        response({"type": "http", "asgi": {"spec_version": "2.3"}}, receive, send), 5
    )
    assert closed.is_set()
    assert all(task is not None and task.done() for task in read_tasks)
    assert len([message for message in messages if message.get("body")]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["complete", "error", "close"])
async def test_stream_reads_on_demand_and_reaps_every_read_task(super_stream, ending):
    read_tasks: list[asyncio.Task | None] = []
    closed = asyncio.Event()

    async def events() -> AsyncGenerator[dict[str, Any], None]:
        try:
            read_tasks.append(asyncio.current_task())
            yield {"type": "token", "text": "synthetic"}
            read_tasks.append(asyncio.current_task())
            if ending == "error":
                raise RuntimeError("synthetic read failure")
            yield {"type": "done"}
            read_tasks.append(asyncio.current_task())
        finally:
            await asyncio.sleep(0)
            closed.set()

    super_stream.invoke_stream.return_value = events()
    response = await routes._stream_super_employee_invoke(
        super_stream.request, "codex", {"message": "fake"}, Principal()
    )
    assert isinstance(response, StreamingResponse)
    outer = cast("AsyncGenerator[bytes, None]", response.body_iterator)
    assert b'"type": "token"' in await anext(outer)
    await asyncio.sleep(0)
    assert len(read_tasks) == 1
    if ending == "close":
        await outer.aclose()
    else:
        remainder = b"".join([chunk async for chunk in outer]).decode()
        assert [event["type"] for event in _events(remainder)] == [
            "error" if ending == "error" else "done"
        ]
    assert closed.is_set()
    assert all(task is not None and task.done() for task in read_tasks)


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["complete", "close", "cancel"])
async def test_source_factory_reads_and_close_share_one_context(super_stream, ending):
    current = ContextVar("mobile_stream_scope", default="request")
    owned_tasks: list[asyncio.Task | None] = []
    closed = asyncio.Event()

    def source_factory(**kwargs):
        factory_token = current.set("factory")
        owned_tasks.append(asyncio.current_task())

        async def events() -> AsyncGenerator[dict[str, Any], None]:
            token = current.set("source")
            try:
                owned_tasks.append(asyncio.current_task())
                yield {"type": "token", "text": current.get()}
                owned_tasks.append(asyncio.current_task())
                yield {"type": "done", "scope": current.get()}
            finally:
                await asyncio.sleep(0)
                current.reset(token)
                assert current.get() == "factory"
                current.reset(factory_token)
                owned_tasks.append(asyncio.current_task())
                closed.set()

        return events()

    super_stream.invoke_stream.side_effect = source_factory
    response = await routes._stream_super_employee_invoke(
        super_stream.request, "codex", {"message": "fake"}, Principal()
    )
    assert isinstance(response, StreamingResponse)
    outer = cast("AsyncGenerator[bytes, None]", response.body_iterator)
    first = await anext(outer)
    assert _events(first.decode()) == [{"type": "token", "text": "source"}]
    if ending == "complete":
        remaining = b"".join([chunk async for chunk in outer]).decode()
        assert _events(remaining) == [{"type": "done", "scope": "source"}]
    elif ending == "close":
        await outer.aclose()
    else:
        with pytest.raises(asyncio.CancelledError):
            await outer.athrow(asyncio.CancelledError())
    assert closed.is_set()
    assert current.get() == "request"
    assert len(set(owned_tasks)) == 1
    assert all(task is not None and task.done() for task in owned_tasks)


@pytest.mark.asyncio
async def test_independent_employee_component_streams_configured_executor(
    trusted_actor, monkeypatch, tmp_path
):
    monkeypatch.setenv("XCAGI_DIALOGUE_MEMORY_DIR", str(tmp_path / "dialogue"))
    actor = trusted_actor(user_id=71)
    execute = MagicMock(return_value={"success": True})
    component = EmployeeChatRoutes(
        EmployeeChatRoutesPorts(
            extract_employee_failure_text=lambda result: "failure",
            chunk_employee_reply=lambda text: [text],
            extract_employee_reply_text=lambda result: "configured reply",
            sse_line=lambda payload: ("data: " + json.dumps(payload) + "\n\n").encode(),
            execute_employee=execute,
        ),
        _principal,
    )
    app = FastAPI()
    app.include_router(component.router)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://mobile.test"
    ) as client:
        response = await client.post(
            "/employees/fixture/chat/stream",
            json={
                "message": "hello",
                "conversation_id": "c-71",
                "mod_id": "fixture-mod",
                "turn_id": "mobile-turn",
                "idempotency_key": "mobile-turn",
            },
            headers=actor.headers,
        )
    assert response.status_code == 200
    assert [event["type"] for event in _events(response.text)] == ["token", "token", "done"]
    assert _events(response.text)[-1]["result"]["response"] == "configured reply"
    assert execute.call_args.kwargs["user_id"] == 71
    assert execute.call_args.kwargs["workspace_root"] is None
    assert execute.call_args.kwargs["session_id"] == "c-71"
    context = execute.call_args.kwargs["runtime_context"]
    assert {key: context[key] for key in actor.context} == actor.context
    assert context["turn_id"] == context["idempotency_key"] == "mobile-turn"
    assert context["session_id"] == context["conversation_id"] == "c-71"
    assert execute.call_args.args[2]["conversation_id"] == "c-71"
    result = _events(response.text)[-1]["result"]
    assert result["execution_state"] == "completed"
    assert result["turn_id"] == "mobile-turn"
    assert result["history_persistence"]["status"] == "saved"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state",
    [
        "queued",
        "retrying",
        "paused",
        "blocked",
        "unknown",
        "waiting_approval",
        "accepted",
        "receipt_only",
    ],
)
async def test_mobile_employee_turn_replay_keeps_original_state_and_identity(
    trusted_actor, monkeypatch, tmp_path, state
):
    from app.application.ai_chat.dialogue_memory import stored_turn_receipt
    from app.application.task_conversation_store import task_conversation_store

    monkeypatch.setenv("XCAGI_DIALOGUE_MEMORY_DIR", str(tmp_path / "dialogue"))
    actor = trusted_actor(user_id=71)
    execute = MagicMock(
        return_value={
            "success": False,
            "result": {
                "outputs": [
                    {
                        "output": {
                            "execution_state": state,
                            "agent_run_id": "original-run",
                            "message": "原任务状态",
                            "pending_approval": state == "waiting_approval",
                        }
                    }
                ]
            },
        }
    )
    if state in {"accepted", "receipt_only"}:
        execute.return_value = {"agent_run_id": "original-run"}
        if state == "accepted":
            execute.return_value.update(success=True, execution_accepted=True)
        state = "queued" if state == "accepted" else "unknown"
    component = EmployeeChatRoutes(
        EmployeeChatRoutesPorts(
            extract_employee_failure_text=lambda result: "原任务状态",
            chunk_employee_reply=lambda text: [text],
            extract_employee_reply_text=lambda result: "原任务状态",
            sse_line=lambda payload: ("data: " + json.dumps(payload) + "\n\n").encode(),
            execute_employee=execute,
        ),
        _principal,
    )
    body = {
        "message": "run once",
        "conversation_id": "employee:host:fixture",
        "turn_id": "stable-turn",
        "idempotency_key": "stable-turn",
    }
    replies = []
    for _ in range(2):
        response = await component.mobile_employee_chat_stream(
            "fixture", actor.request, Principal(), body
        )
        replies.append(
            _events("".join([chunk.decode() async for chunk in response.body_iterator]))[-1][
                "result"
            ]
        )
    execute.assert_called_once()
    for receipt in replies:
        assert receipt["execution_state"] == state
        assert receipt["agent_run_id"] == "original-run"
        assert receipt["success"] is False
        assert receipt["turn_id"] == "stable-turn"
        if state == "unknown":
            assert receipt["requires_reconciliation"] is True
            assert receipt["retryable"] is False
    with tenant_scope(actor.context["tenant_id"]):
        stored = stored_turn_receipt(execute.call_args.kwargs["runtime_context"], "stable-turn")
        assert stored["payload"]["agent_run_id"] == "original-run"
        assert stored["payload"]["execution_state"] == state
        history = task_conversation_store.get_conversation(
            session_id=body["conversation_id"], user_id=71
        )
        assert len(history["messages"]) == 2


@pytest.mark.asyncio
async def test_employee_disconnect_does_not_release_execution_or_lose_receipt(
    trusted_actor, monkeypatch, tmp_path
):
    from threading import Event

    from app.application.ai_chat import dialogue_memory

    monkeypatch.setenv("XCAGI_DIALOGUE_MEMORY_DIR", str(tmp_path / "dialogue"))
    actor = trusted_actor(user_id=71)
    started, release, settled = Event(), Event(), Event()

    def execute(*args, **kwargs):
        started.set()
        assert release.wait(timeout=10)
        return {"success": True, "agent_run_id": "original-run"}

    execute = MagicMock(side_effect=execute)
    original_settle = dialogue_memory.settle_chat_turn

    def settle(*args, **kwargs):
        original_settle(*args, **kwargs)
        settled.set()

    monkeypatch.setattr(dialogue_memory, "settle_chat_turn", settle)
    component = EmployeeChatRoutes(
        EmployeeChatRoutesPorts(
            extract_employee_failure_text=lambda result: "unfinished",
            chunk_employee_reply=lambda text: [text],
            extract_employee_reply_text=lambda result: "done",
            sse_line=lambda payload: ("data: " + json.dumps(payload) + "\n\n").encode(),
            execute_employee=execute,
        ),
        _principal,
    )
    body = {"message": "once", "conversation_id": "employee:host:fixture", "turn_id": "stable-turn"}
    response = await component.mobile_employee_chat_stream(
        "fixture", actor.request, Principal(), body
    )
    stream = response.body_iterator
    await anext(stream)
    work = asyncio.create_task(anext(stream))
    try:
        assert await asyncio.to_thread(started.wait, 5)
        duplicate = await component.mobile_employee_chat_stream(
            "fixture", actor.request, Principal(), body
        )
        replay = _events("".join([chunk.decode() async for chunk in duplicate.body_iterator]))[-1][
            "result"
        ]
        assert replay["execution_state"] == "running"
        execute.assert_called_once()
        work.cancel()
        with pytest.raises(asyncio.CancelledError):
            await work
    finally:
        release.set()
    assert await asyncio.to_thread(settled.wait, 10)
    with tenant_scope(actor.context["tenant_id"]):
        receipt = dialogue_memory.stored_turn_receipt(
            execute.call_args.kwargs["runtime_context"], "stable-turn"
        )
        assert receipt["payload"]["execution_state"] == "completed"
        assert receipt["payload"]["agent_run_id"] == "original-run"
        assert receipt["payload"]["history_persistence"]["status"] == "saved"
    execute.assert_called_once()


@pytest.mark.asyncio
async def test_employee_stream_close_before_work_does_not_start_thread(monkeypatch, trusted_actor):
    actor = trusted_actor(user_id=71)
    execute = MagicMock()
    monkeypatch.setattr(
        "app.application.employee_runtime.executor.execute_employee_task_local", execute
    )
    response = await routes.mobile_employee_chat_stream(
        "fixture", actor.request, Principal(), {"message": "fake"}
    )
    assert isinstance(response, StreamingResponse)
    stream = cast("AsyncGenerator[bytes, None]", response.body_iterator)
    assert b'"type": "token"' in await anext(stream)
    await stream.aclose()
    execute.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method",
    [
        "mobile_admin_codex_super_employee_stream",
        "mobile_admin_claude_super_employee_stream",
        "mobile_admin_cursor_super_employee_stream",
        "mobile_admin_trae_super_employee_stream",
    ],
)
async def test_stream_route_uses_later_replacement_of_shared_callback(monkeypatch, method):
    response = JSONResponse({"replacement": True})
    invoke = AsyncMock(return_value=response)
    monkeypatch.setattr(routes, "_stream_super_employee_invoke", invoke)
    actual = await getattr(routes, method)(_request(), {"message": "fake"}, Principal())
    assert actual is response
    invoke.assert_awaited_once()


@pytest.fixture
def database(tmp_path: Path) -> Iterator[sessionmaker[Session]]:
    engine = create_engine(f"sqlite:///{tmp_path / 'mobile.sqlite3'}")
    tables = [
        Base.metadata.tables[model.__tablename__]
        for model in (
            PurchaseUnit,
            ApprovalFlow,
            ApprovalFlowNode,
            ApprovalRequest,
            ShipmentRecord,
            AIConversationSession,
            AIConversation,
            MobileDeviceToken,
            User,
            HostSession,
        )
    ]
    Base.metadata.create_all(engine, tables=tables)
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    yield sessions
    engine.dispose()


def _database_port(sessions: sessionmaker[Session]):
    @contextmanager
    def open_database() -> Iterator[Session]:
        with sessions.begin() as db:
            yield db

    return open_database


@pytest.mark.asyncio
@pytest.mark.parametrize("tenant", [11, 22, None])
@pytest.mark.parametrize("status", [None, "approved", "rejected", "withdrawn", "cancelled"])
async def test_worklists_project_the_signed_in_members_host_records(
    database, tenant, status, monkeypatch
):
    from app.application.auth_app_service import get_auth_app_service
    from app.application.customer_app_service import CustomerApplicationService
    from app.infrastructure.tenant_scope import owned_tenant_scope

    with database.begin() as db:
        db.add(User(id=71, username="synthetic-owner", password="unused", tenant_id=tenant))
        db.add(ApprovalFlow(id=1, flow_key="synthetic", flow_name="synthetic"))
    for tid in (11, 22):
        with owned_tenant_scope(tid), database.begin() as db:
            db.add(PurchaseUnit(id=tid, unit_name=f"customer-{tid}", contact_phone="work phone"))
            for seq in range(2):
                db.add(
                    ApprovalRequest(
                        id=tid * 10 + seq,
                        request_no=f"approval-{tid}-{seq}",
                        flow_id=1,
                        business_type="synthetic",
                        applicant_id=71,
                        title=f"approval-{tid}-{seq}",
                        status=status or "pending",
                        business_data=json.dumps({"data": "x" * 16384}),
                    )
                )
            db.add(
                ShipmentRecord(
                    id=tid,
                    purchase_unit="synthetic",
                    product_name=f"product-{tid}",
                    quantity_kg=1,
                    quantity_tins=1,
                )
            )
    port = _database_port(database)
    monkeypatch.setattr("app.db.session.get_host_db", port)
    verified_permissions = []

    def has_permission(actor, code):
        verified_permissions.append((actor.id, code))
        return True

    monkeypatch.setattr(get_auth_app_service(), "has_permission", has_permission)
    customer_service = CustomerApplicationService()
    monkeypatch.setattr(customer_service, "_get_session", database)
    monkeypatch.setattr("app.bootstrap.get_customer_app_service", lambda: customer_service)
    models = MobileReadModels(MobileReadModelsPorts(database=port))
    component = WorklistRoutes(
        WorklistRoutesPorts(read_models=models, employee_ssot_payload=lambda request, user: {}),
        _principal,
    )
    user = SimpleNamespace(id=71, tenant_id=tenant)
    customers = await component.mobile_customers(1, 20, user)
    approval_queries = []

    def record_approval_query(conn, cursor, statement, parameters, context, executemany):
        if "approval_requests" in statement.lower():
            approval_queries.append(statement.lower())

    engine = database.kw["bind"]
    event.listen(engine, "before_cursor_execute", record_approval_query)
    try:
        approvals = await component.mobile_approval_list(_request(), status, 2, 1, user)
    finally:
        event.remove(engine, "before_cursor_execute", record_approval_query)
    shipments = await component.mobile_shipments(1, 20, user)
    if tenant is None:
        assert [r.status_code for r in (customers, approvals, shipments)] == [403, 403, 403]
        return
    assert customers["data"]["items"] == [
        {"id": tenant, "name": f"customer-{tenant}", "phone": "work phone"}
    ]
    assert customers["data"]["pagination"]["total"] == 1
    assert [r["id"] for r in shipments["data"]["items"]] == [tenant]
    assert shipments["data"]["pagination"]["total"] == 1
    assert verified_permissions == [(71, "customer.view"), (71, "shipment.view")]
    assert shipments["data"]["items"] == models._shipment_items(user)
    for page, per_page in ((2, 20), (2**63, 1), (2**63 + 1, 1), (2**62, 20)):
        empty_page = await component.mobile_shipments(page, per_page, user)
        assert empty_page["data"]["items"] == []
        assert empty_page["data"]["pagination"]["total"] == 1
        assert empty_page["data"]["pagination"]["page"] == page
        assert empty_page["data"]["pagination"]["per_page"] == per_page
    assert approvals["data"]["pagination"]["total"] == 2
    own = models._approval_items(user)
    assert len(own) == 2
    assert approvals["data"]["items"] == [{**own[1], "applicant_id": 71}]
    if status is not None:
        assert len(approval_queries) == 1
        assert "business_data" not in approval_queries[0]
        assert "description" not in approval_queries[0]
        assert models.approval_page((71, tenant), status, 2, 1) == ([], 2)


def test_conversation_projection_uses_session_owner_even_if_message_claims_another(database):
    with database.begin() as db:
        db.add_all(
            [
                User(id=71, username="synthetic-owner", password="unused", tenant_id=7),
                User(id=72, username="synthetic-other", password="unused", tenant_id=7),
            ]
        )
    with database.begin() as db:
        db.add_all(
            [
                AIConversationSession(
                    session_id="own",
                    user_id=71,
                    public_session_id="visible",
                    scope_tenant_id="7",
                    scope_mod_id="",
                ),
                AIConversationSession(
                    session_id="other",
                    user_id=72,
                    public_session_id="other",
                    scope_tenant_id="7",
                    scope_mod_id="",
                ),
                AIConversationSession(session_id="old", user_id=71),
                AIConversationSession(
                    session_id="mod",
                    user_id=71,
                    public_session_id="visible",
                    scope_tenant_id="7",
                    scope_mod_id="mod-a",
                ),
            ]
        )
        db.add_all(
            [
                AIConversation(
                    session_id="own", user_id="72", role="assistant", content="own-session"
                ),
                AIConversation(session_id="old", user_id="71", role="user", content="old"),
                AIConversation(session_id="mod", user_id="71", role="user", content="mod"),
                AIConversation(
                    session_id="other", user_id="71", role="assistant", content="other-session"
                ),
            ]
        )
    queries = MobileReadModels(MobileReadModelsPorts(database=_database_port(database)))
    assert [item["content"] for item in queries._ai_conversation_changes(Principal())] == [
        "own-session"
    ]
    assert queries._ai_conversation_changes(Principal())[0]["session_id"] == "visible"
    assert queries._ai_conversation_changes(Principal(id=0)) == []


@pytest.mark.asyncio
async def test_device_update_persists_scoped_row_and_leaves_other_user_token(database):
    with database.begin() as db:
        db.add_all(
            [
                MobileDeviceToken(
                    user_id=72,
                    fcm_token="fixture-token",
                    push_token="other-push",
                    device_label="other",
                ),
                MobileDeviceToken(user_id=71, fcm_token="fixture-token", device_label="old"),
            ]
        )
    now = utc_now_naive()
    component = DeviceRoutes(
        replace(
            routes._devices.ports,
            database=_database_port(database),
            now=lambda: now,
            ensure_mobile_device_table=lambda: None,
        ),
        _principal,
    )
    result = await component.mobile_device_register(
        routes.DeviceRegisterBody(
            fcm_token="fixture-token", push_token="new-push", device_label="new"
        ),
        request=_request(),
        user=Principal(),
    )
    assert _payload(result)["success"] is True
    with database() as db:
        rows = db.query(MobileDeviceToken).order_by(MobileDeviceToken.user_id).all()
        assert [(row.user_id, row.device_label) for row in rows] == [(71, "new"), (72, "other")]
        assert [row.push_token for row in rows] == ["new-push", "other-push"]
        assert rows[0].updated_at == now


@pytest.mark.asyncio
@pytest.mark.parametrize("revoked", [False, True])
async def test_employee_http_rechecks_real_host_session(database, monkeypatch, revoked):
    import app.db as database_module

    monkeypatch.setenv("SECRET_KEY", "synthetic-mobile-stream-session-key")
    monkeypatch.setattr(database_module, "HostSessionLocal", database)
    monkeypatch.setattr("app.db.session.SessionLocal", database)
    with database.begin() as db:
        db.add(
            User(
                id=71,
                username="synthetic-admin",
                password="unused",
                role="admin",
                tier="admin",
                is_active=True,
            )
        )
        db.add(
            HostSession(
                session_id="synthetic-session",
                user_id=71,
                account_kind="admin",
                market_is_admin=True,
                expires_at=utc_now_naive() + timedelta(hours=1),
            )
        )
    token = issue_mobile_tokens(
        user_id=71, session_id="synthetic-session", account_kind="admin", username="synthetic-admin"
    )["access_token"]
    if revoked:
        with database.begin() as db:
            db.query(HostSession).filter_by(session_id="synthetic-session").delete()
    execute = MagicMock(return_value={"success": True, "result": {"response": "synthetic reply"}})
    monkeypatch.setattr(
        "app.application.employee_runtime.executor.execute_employee_task_local", execute
    )
    app = FastAPI()
    app.include_router(routes.extension_router)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://mobile.test"
    ) as client:
        response = await client.post(
            "/employees/fixture/chat/stream",
            json={"message": "fake"},
            headers={"Authorization": f"Bearer {token}"},
        )
    assert response.status_code == (401 if revoked else 200)
    assert execute.call_count == (0 if revoked else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [200, 503])
async def test_admin_proxy_owns_client_and_resolves_later_base_url(monkeypatch, status):
    requests: list[httpx.Request] = []
    clients: list[httpx.AsyncClient] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(status, json={"detail": "fixture"})

    def client(timeout: float) -> httpx.AsyncClient:
        instance = httpx.AsyncClient(transport=httpx.MockTransport(respond), timeout=timeout)
        clients.append(instance)
        return instance

    component = AdminRoutes(replace(routes._admin.ports, client=client), _principal)
    monkeypatch.setattr(routes, "_modstore_platform_base", lambda: "https://synthetic.invalid")
    monkeypatch.setattr(routes, "_modstore_admin_token", lambda: "synthetic-token")
    result = await component._modstore_admin_proxy("GET", "/fixture")
    assert result["ok"] is (status == 200)
    assert str(requests[0].url) == "https://synthetic.invalid/fixture"
    assert requests[0].headers["Authorization"] == "Bearer synthetic-token"
    assert clients[0].is_closed


@pytest.mark.asyncio
async def test_admin_proxy_cancel_closes_client_and_propagates():
    entered = asyncio.Event()
    pending = asyncio.Event()

    async def respond(request: httpx.Request) -> httpx.Response:
        entered.set()
        await pending.wait()
        return httpx.Response(200)

    client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    component = AdminRoutes(
        replace(
            routes._admin.ports,
            client=lambda timeout: client,
            modstore_platform_base=lambda: "https://synthetic.invalid",
        ),
        _principal,
    )
    task = asyncio.create_task(component._modstore_admin_proxy("GET", "/fixture"))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert client.is_closed
    finally:
        task.cancel()
        await client.aclose()


@pytest.mark.asyncio
async def test_contact_background_task_awaits_injected_async_processor():
    db = MagicMock()
    service = MagicMock(spec=ImApplicationService)
    service._ensure_enterprise_dedicated_cs_user.return_value = SimpleNamespace(id=72)
    service.get_or_create_direct.return_value = {"id": 9}
    service.send_message.return_value = {"message": {"id": 18, "created_at": "synthetic"}}
    process = AsyncMock()
    component = ContactRoutes(
        ContactRoutesPorts(
            require_mobile_admin=lambda request, user: ({}, JSONResponse({}, status_code=403)),
            fixed_contacts=lambda mode: {},
            mobile_request_user_id=lambda request, user: 71,
            im_service=lambda db: service,
            database=lambda: db,
            process_cs_message=process,
        ),
        _principal,
    )
    background = BackgroundTasks()
    response = await component.post_cs_message(
        _request(), {"body": "synthetic"}, background, Principal()
    )
    assert _payload(response)["data"]["message_id"] == "18"
    process.assert_not_awaited()
    await background()
    process.assert_awaited_once_with(9, 71, 18, "synthetic")


@pytest.mark.parametrize("first", ["mobile_api", "mobile_api_extensions"])
def test_either_cold_import_order_registers_complete_api_once(first):
    code = """
import importlib
import json
import sys
from collections import Counter
from fastapi import FastAPI
from app.http.route_inventory import iter_effective_routes

importlib.import_module("app.fastapi_routes." + sys.argv[1])
from app.fastapi_routes import mobile_api, mobile_api_extensions

app = FastAPI()
app.include_router(mobile_api.router)
paths = app.openapi()["paths"]
operations = {
    (method.upper(), path): operation["operationId"]
    for path, entry in paths.items()
    for method, operation in entry.items()
    if method in {"get", "post", "put", "delete", "patch", "head", "options", "trace"}
}
registered = Counter(
    (method, route.path)
    for route in iter_effective_routes(mobile_api.router.routes)
    for method in route.methods or ()
)
assert registered == Counter(operations.keys()), registered - Counter(operations.keys())
assert len(operations) == len(set(operations.values())) == 128
assert set(paths["/api/mobile/v1/conversations/states"]) == {"get"}
assert set(paths["/api/mobile/v1/notifications/inbox"]) == {"get"}
assert set(paths["/api/mobile/v1/notifications/{notification_id}/read"]) == {"post"}
assert set(paths["/api/mobile/v1/notifications/pending/ack-required"]) == {"get"}
assert set(paths["/api/mobile/v1/notifications/{notification_id}/delivered"]) == {"post"}
workspace = {path: set(methods) for path, methods in paths.items() if "/workspace/" in path}
assert sum(len(methods) for methods in workspace.values()) == 18
assert workspace["/api/mobile/v1/workspace/shipment/shipment-records/record"] == {"post", "patch", "delete"}
assert workspace["/api/mobile/v1/workspace/agent/runs/{run_id}/continue"] == {"post"}
assert mobile_api_extensions.get_mobile_user is mobile_api.get_mobile_user
print(json.dumps(sorted(paths)))
"""
    result = subprocess.run(
        [sys.executable, "-c", code, first], capture_output=True, text=True, timeout=45
    )
    assert result.returncode == 0, result.stderr

    # The host mounts the internal IM router separately from mobile_api.router.
    from app.fastapi_routes import internal_im
    from app.http.route_inventory import iter_effective_routes

    im_paths = {route.path for route in iter_effective_routes(internal_im.router.routes)}
    golden = Path(__file__).with_name("route_golden_essential.json")
    expected_paths = {
        path
        for path in json.loads(golden.read_text(encoding="utf-8"))
        if path.startswith("/api/mobile/v1/") and path not in im_paths
    }
    assert set(json.loads(result.stdout)) == expected_paths


def test_components_import_without_loading_http_composition_root():
    code = """
import importlib
import importlib.abc
import sys
class RejectRoot(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname in {"app.fastapi_routes.mobile_api", "app.fastapi_routes.mobile_api_extensions"}:
            raise AssertionError("component tried to load its composition root")
sys.meta_path.insert(0, RejectRoot())
for module in ("access", "read_models", "employee_catalog", "routes_worklists", "routes_devices", "routes_pairing", "routes_relay", "routes_tasks", "routes_desktop_devices", "routes_support", "routes_workspace", "routes_admin", "routes_circle", "routes_employee_chat", "routes_ai_groups", "routes_cs_contacts", "routes_payment", "routes_super_employee", "routes_sync"):
    importlib.import_module("app.fastapi_routes.mobile_extensions." + module)
"""
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=45
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.asyncio
async def test_original_dependency_object_still_overrides_registered_endpoints():
    app = FastAPI()
    app.include_router(routes.extension_router)
    app.dependency_overrides[mobile_api.get_mobile_user] = lambda: None
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://mobile.test"
    ) as client:
        for path in (
            "/customers",
            "/shipments",
            "/approval/requests",
            "/cs/info",
            "/sync/status",
            "/payment/plans",
        ):
            response = await client.get(path)
            assert response.status_code == 401
