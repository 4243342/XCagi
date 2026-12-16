"""Credential, cache and stream ownership across the market LLM boundary."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.application import market_account as market
from app.db.db_base import Base
from app.db.models.user import Session, User
from app.domain.shared_services.conversation import modstore_adapter as facade
from app.utils.time import utc_now_naive


@pytest.fixture(autouse=True)
def isolate_credentials(monkeypatch):
    monkeypatch.delenv("MODSTORE_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("MODSTORE_USER_ID", raising=False)
    monkeypatch.delenv("XCAGI_MARKET_BASE_URL", raising=False)
    monkeypatch.setenv("XCAGI_LLM_CHAT_FAILOVER", "0")
    monkeypatch.setattr(facade, "_CATALOG_CACHE", {})
    monkeypatch.setattr(market, "_MARKET_SESSION_TOKENS", {})
    monkeypatch.setattr(market, "_MARKET_SESSION_REFRESH_TOKENS", {})


def adapter():
    return facade.ModstorePlatformAdapter(
        platform_url="https://market.invalid", auth_token="synthetic-old"
    )


def mock_async_transport(monkeypatch, handler):
    client_type = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: client_type(**(kwargs | {"transport": httpx.MockTransport(handler)})),
    )


@pytest.mark.asyncio
async def test_selected_route_carries_only_public_model_limits(monkeypatch):
    from app.application.market_llm import routing

    current = adapter()
    current._use_account_default = True
    payload = {
        "ok": True,
        "provider": "litellm",
        "model": "xcmax-doubao-code",
        "route_source": "platform_gateway",
        "key_source": "platform",
        "config_revision": "capability-fixture-v1",
        "route_token": "opaque-fixture-route",
        "model_capabilities": {
            "context_window": 65536,
            "max_input_tokens": 61440,
            "max_output_tokens": 4096,
            "resolved_model": "doubao/verified-test-deployment",
            "source": "litellm_model_info",
            "api_key": "must-not-be-projected",
            "api_base": "https://private-upstream.invalid",
        },
    }

    @contextmanager
    def client(**kwargs):
        with httpx.Client(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json=payload))
        ) as value:
            yield value

    monkeypatch.setattr(facade, "_httpx_sync_client", client)
    resolved = routing.resolve_account_route(current._connection(), client)
    assert set(resolved["model_capabilities"]) == {
        "context_window",
        "max_input_tokens",
        "max_output_tokens",
        "resolved_model",
        "source",
    }
    assert await current.resolve_chat_route(None, None) == ("litellm", "xcmax-doubao-code")
    capabilities = await current.resolve_model_capabilities("litellm", "xcmax-doubao-code")
    assert capabilities == resolved["model_capabilities"]
    assert (
        current._pinned_snapshot(current._connection(), ("litellm", "xcmax-doubao-code"))[
            "route_token"
        ]
        == "opaque-fixture-route"
    )


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.asyncio
async def test_prepared_vision_snapshot_survives_text_cache_changes(request_market, asynchronous):
    requests = []
    route = ("openrouter", "vendor/visual-model")
    messages = [
        {
            "role": "user",
            "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}],
        }
    ]

    def respond(request):
        requests.append(request)
        if request.method == "GET":
            assert dict(request.url.params) == {"operation": "vision"}
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "provider": route[0],
                    "model": route[1],
                    "operation": "vision",
                    "route_token": "private-vision-snapshot",
                    "model_capabilities": {"context_window": 32768},
                },
            )
        payload = json.loads(request.content)
        assert (payload["provider"], payload["model"]) == route
        assert payload["route_token"] == "private-vision-snapshot"
        assert payload["messages"] == messages
        assert payload["allow_failover"] is False
        assert "_prepared_chat_route" not in payload
        return httpx.Response(200, json={"content": "received", "model": route[1]})

    current = request_market(respond).adapter
    prepared = await current.prepare_chat_route(messages, fallback_model="text/default")
    assert prepared.native_vision and prepared.route == route
    assert "private-vision-snapshot" not in repr(prepared)
    assert "synthetic-account" not in repr(prepared)
    connection = current._connection()
    current._account_default = (connection, ("text", "unchanged"))
    current._route_snapshots[(connection, route)] = {
        "provider": route[0],
        "model": route[1],
        "route_token": "unselected-new-snapshot",
        "model_capabilities": {"context_window": 1024},
    }
    assert await current.resolve_model_capabilities(*route, prepared_route=prepared) == {
        "context_window": 32768,
        "source": "platform_catalog",
    }
    assert current._account_default == (connection, ("text", "unchanged"))
    try:
        kwargs = {"model": "/".join(route), "_prepared_chat_route": prepared}
        result = (
            await current.chat_completion(messages, **kwargs)
            if asynchronous
            else current.chat_completion_sync(messages, **kwargs)
        )
        assert result["choices"][0]["message"]["content"] == "received"
        assert [request.method for request in requests] == ["GET", "POST"]
    finally:
        await current.close()


@pytest.mark.parametrize("failure", ["credential", "route", "snapshot", "type", "requested_model"])
@pytest.mark.asyncio
async def test_prepared_route_rejects_identity_changes_before_transport(request_market, failure):
    from dataclasses import replace

    from app.infrastructure.modstore_transport import MarketModelError

    requests = []

    def respond(request):
        requests.append(request.method)
        assert request.method == "GET"
        return httpx.Response(
            200,
            json={
                "ok": True,
                "provider": "litellm",
                "model": "selected",
                "route_token": "private-selected-snapshot",
                "model_capabilities": {"context_window": 32768},
            },
        )

    current = request_market(respond).adapter
    prepared = await current.prepare_chat_route([])
    model = "litellm/selected"
    if failure == "credential":
        current.auth_token = "different-account"
    elif failure == "route":
        prepared = replace(prepared, route=("litellm", "other"))
    elif failure == "snapshot":
        prepared = replace(prepared, snapshot={"provider": "litellm", "model": "other"})
    elif failure == "type":
        prepared = {"route": ["litellm", "selected"]}
    else:
        model = "litellm/other"
    try:
        with pytest.raises(MarketModelError) as error:
            await current.chat_completion([], model=model, _prepared_chat_route=prepared)
        assert error.value.status_code == 409
        assert requests == ["GET"]
    finally:
        await current.close()


@pytest.mark.asyncio
async def test_model_capabilities_never_cross_credentials_during_catalog_await(monkeypatch):
    from app.infrastructure.modstore_transport import MarketModelError

    entered, resume = asyncio.Event(), asyncio.Event()

    async def respond(request):
        assert request.headers["Authorization"] == "Bearer synthetic-old"
        entered.set()
        await resume.wait()
        return httpx.Response(
            200,
            json={
                "providers": [
                    {
                        "provider": "litellm",
                        "models_detailed": [
                            {
                                "id": "account-alias",
                                "model_capabilities": {"max_input_tokens": 100000},
                            }
                        ],
                    }
                ]
            },
        )

    mock_async_transport(monkeypatch, respond)
    current = adapter()
    query = asyncio.create_task(current.resolve_model_capabilities("litellm", "account-alias"))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        current.auth_token = "synthetic-new"
        resume.set()
        with pytest.raises(MarketModelError) as error:
            await query
        assert error.value.status_code == 409
        assert current._cached_catalog() is None
    finally:
        resume.set()
        await current.close()


def test_catalog_limits_require_exact_provider_model_and_valid_positive_integers():
    from app.application.market_llm.catalog import model_capabilities

    value = {
        "providers": [
            {
                "provider": "litellm",
                "models_detailed": [
                    {
                        "id": "account-alias",
                        "model_capabilities": {
                            "context_window": True,
                            "max_input_tokens": 100000.5,
                            "max_output_tokens": -1,
                            "source": {"invalid": "shape"},
                            "api_key": "must-not-leak",
                        },
                    }
                ],
            }
        ]
    }
    assert model_capabilities(value, "litellm", "account-alias") == {}
    value["providers"][0]["models_detailed"][0]["model_capabilities"] = {"max_input_tokens": 32000}
    assert model_capabilities(value, "other-provider", "account-alias") == {}
    assert model_capabilities(value, "litellm", "account-alias-other") == {}
    assert model_capabilities(value, "litellm", "account-alias")["max_input_tokens"] == 32000


@pytest.mark.asyncio
async def test_refresh_credential_reaches_existing_async_connection(monkeypatch):
    sent = []

    def respond(request):
        sent.append(request.headers.get("authorization"))
        return httpx.Response(200, json={"configured": True})

    mock_async_transport(monkeypatch, respond)
    current = adapter()
    monkeypatch.setattr(market, "session_market_token", lambda sid: "synthetic-new")
    try:
        await current.get_credential_status()
        connection = current._client
        assert current.refresh_token_from_session("synthetic-session") is True
        await current.get_credential_status()
        assert current._client is connection
        assert sent == ["Bearer synthetic-old", "Bearer synthetic-new"]
    finally:
        await current.close()


@pytest.mark.asyncio
async def test_cleared_credential_is_not_retained_by_pooled_http_headers(monkeypatch):
    sent = []

    def respond(request):
        sent.append(request.headers.get("authorization"))
        return httpx.Response(200, json={"providers": []})

    mock_async_transport(monkeypatch, respond)
    current = adapter()
    try:
        await current.get_available_providers()
        current.auth_token = ""
        await current.get_available_providers()
        assert sent == ["Bearer synthetic-old", None]
    finally:
        await current.close()


@pytest.mark.asyncio
async def test_late_catalog_response_keeps_its_original_credential_cache_key(monkeypatch):
    entered, resume = asyncio.Event(), asyncio.Event()

    async def respond(request):
        assert request.headers["Authorization"] == "Bearer synthetic-old"
        entered.set()
        await resume.wait()
        return httpx.Response(
            200,
            json={
                "providers": [
                    {
                        "provider": "fixture",
                        "models_detailed": [{"id": "visible", "category": "vlm"}],
                    }
                ]
            },
        )

    mock_async_transport(monkeypatch, respond)
    current = adapter()
    query = asyncio.create_task(current._model_vision_support("fixture", "visible"))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        current.auth_token = "synthetic-new"
        resume.set()
        assert await query is True
        assert current._cached_catalog() is None
        current.auth_token = "synthetic-old"
        assert current._cached_catalog()["providers"][0]["provider"] == "fixture"
    finally:
        resume.set()
        await query
        await current.close()


@pytest.fixture
def session_database(monkeypatch):
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    with sessions.begin() as db:
        for uid in (71, 72, 73):
            db.add(User(id=uid, username=f"synthetic-{uid}", password="unused", is_active=True))
            db.add(
                Session(
                    session_id=f"synthetic-session-{uid}",
                    user_id=uid,
                    created_at=utc_now_naive() + timedelta(seconds=uid),
                    expires_at=utc_now_naive() + timedelta(hours=1),
                    market_access_token=f"synthetic-owned-{uid}" if uid != 73 else None,
                )
            )
        db.add(
            Session(
                session_id="synthetic-session-empty",
                user_id=71,
                expires_at=utc_now_naive() + timedelta(hours=1),
            )
        )

    @contextmanager
    def database():
        with sessions() as db:
            yield db

    monkeypatch.setattr("app.db.session.get_db", database)
    monkeypatch.setattr("app.db.session.get_host_db", database)
    monkeypatch.setattr("app.db.HostSessionLocal", sessions)
    monkeypatch.setattr("app.infrastructure.session.session_manager.get_host_db", database)
    monkeypatch.setattr("app.application.session_account_meta.get_host_db", database)
    try:
        yield
    finally:
        engine.dispose()


def test_unknown_session_cannot_borrow_another_accounts_latest_token(session_database):
    current = facade.ModstorePlatformAdapter.from_session(session_id="synthetic-unknown-session")

    assert current.auth_token == ""


def test_known_session_fallback_remains_scoped_to_its_owner(session_database):
    current = facade.ModstorePlatformAdapter.from_session(session_id="synthetic-session-empty")

    assert current.auth_token == "synthetic-owned-71"


@pytest.mark.asyncio
async def test_async_stream_accepts_compact_sse_and_stops_at_done(monkeypatch):
    def respond(request):
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            text='data:{"delta":"first"}\n\ndata: [DONE]\n\ndata: never\n\n',
        )

    mock_async_transport(monkeypatch, respond)
    current = adapter()
    try:
        chunks = [chunk async for chunk in current.stream_chat_completion([])]
        assert chunks == ['{"delta":"first"}']
    finally:
        await current.close()


def test_new_sse_event_resets_metadata_filter_after_blank_separator():
    response = httpx.Response(
        200,
        text='event: meta\ndata: {"provider":"fixture"}\n\ndata: {"delta":"visible"}\n\n',
    )

    assert [json.loads(data) for data in facade._iter_market_sse_data_payloads(response)] == [
        {"route_metadata": {"provider": "fixture"}},
        {"delta": "visible"},
    ]


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize(
    "status,message",
    [
        (400, "模型服务未接受请求，请查看模型状态；平台模型配置请联系管理员核对。"),
        (401, "模型服务鉴权失败，请查看模型状态；平台模型授权请联系管理员核对。"),
        (503, "模型服务暂不可用，请查看模型状态后重试。"),
        (None, "模型服务请求失败，请查看模型状态后重试。"),
    ],
)
@pytest.mark.asyncio
async def test_named_gateway_error_preserves_diagnosis_and_never_retries(
    monkeypatch, mode, status, message
):
    from app.application.ai_chat.compat.helpers import _xcagi_chat_http_exc
    from app.infrastructure.modstore_transport import MarketModelError

    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(
            200,
            text=f"event: error\ndata: {json.dumps({'ok': False, 'error': message, 'status': status})}\n\n",
        )

    sync_type = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kwargs: sync_type(**(kwargs | {"transport": httpx.MockTransport(respond)})),
    )
    mock_async_transport(monkeypatch, respond)
    current = adapter()
    try:
        with pytest.raises(MarketModelError) as failure:
            if mode == "sync":
                list(
                    facade.ModstoreOpenAICompatibleClient(current).chat.completions.create(
                        messages=[], stream=True
                    )
                )
            else:
                [chunk async for chunk in current.stream_chat_completion([])]
        projected = _xcagi_chat_http_exc(failure.value)
        assert (projected.status_code, projected.detail) == (status or 502, message)
        assert len(requests) == 1
    finally:
        await current.close()


def test_closing_openai_stream_closes_retained_upstream_generator(monkeypatch):
    released = []

    def upstream():
        try:
            yield '{"delta":"first"}'
            yield '{"delta":"second"}'
        finally:
            released.append(True)

    source = upstream()
    current = adapter()
    monkeypatch.setattr(current, "stream_chat_completion_sync", lambda **kwargs: source)
    stream = facade.ModstoreOpenAICompatibleClient(current).chat.completions.create(
        messages=[], stream=True
    )
    try:
        assert next(stream).choices[0].delta.role == "assistant"
        assert next(stream).choices[0].delta.content == "first"
        stream.close()
        assert released == [True]
    finally:
        source.close()


@pytest.mark.parametrize("mode", ["sync", "async", "sync-stream", "async-stream"])
@pytest.mark.asyncio
async def test_each_completion_transport_uses_current_credential_and_payload(monkeypatch, mode):
    sent = []

    def respond(request):
        sent.append((request.headers.get("authorization"), json.loads(request.content)))
        if request.url.path.endswith("/stream"):
            return httpx.Response(200, text='data: {"delta":"reply"}\n\ndata: [DONE]\n\n')
        return httpx.Response(200, json={"content": "reply", "usage": {"total_tokens": 3}})

    sync_type = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kwargs: sync_type(**(kwargs | {"transport": httpx.MockTransport(respond)})),
    )
    mock_async_transport(monkeypatch, respond)
    monkeypatch.setattr(facade, "neuro_notify_ai_model_roundtrip", lambda **kwargs: None)
    current = adapter()
    current.user_id = 71
    messages = [{"role": "user", "content": "synthetic request"}]
    try:
        for token in ("synthetic-old", "synthetic-new", ""):
            current.auth_token = token
            if mode == "sync":
                response = current.chat_completion_sync(messages, model="fixture/model")
                assert response["choices"][0]["message"]["content"] == "reply"
            elif mode == "async":
                response = await current.chat_completion(messages, model="fixture/model")
                assert response["choices"][0]["message"]["content"] == "reply"
            elif mode == "sync-stream":
                assert list(
                    current.stream_chat_completion_sync(messages, model="fixture/model")
                ) == ['{"delta":"reply"}']
            else:
                assert [
                    chunk
                    async for chunk in current.stream_chat_completion(
                        messages, model="fixture/model"
                    )
                ] == ['{"delta":"reply"}']
        assert [auth for auth, _ in sent] == ["Bearer synthetic-old", "Bearer synthetic-new", None]
        assert all(
            payload["provider"] == "fixture"
            and payload["model"] == "model"
            and payload["user_id"] == 71
            and payload["messages"] == messages
            for _, payload in sent
        )
    finally:
        await current.close()


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.asyncio
async def test_failover_uses_real_discovery_and_preserves_attempt_policy(monkeypatch, asynchronous):
    monkeypatch.setenv("XCAGI_LLM_CHAT_FAILOVER", "1")
    calls = []

    def respond(request):
        if request.method == "GET":
            if request.url.path.endswith("/status"):
                return httpx.Response(
                    200, json={"providers": [{"provider": "backup", "available": True}]}
                )
            if request.url.path.endswith("/catalog"):
                return httpx.Response(
                    200, json={"providers": [{"provider": "backup", "models": ["second"]}]}
                )
            assert request.url.path.endswith("/resolve-chat-default")
            return httpx.Response(200, json={"provider": "backup", "model": "second"})
        payload = json.loads(request.content)
        calls.append((payload["provider"], payload["model"], payload["allow_failover"]))
        assert request.headers["Authorization"] == "Bearer synthetic-old"
        if payload["provider"] == "primary":
            return httpx.Response(429, text="synthetic quota exhausted")
        return httpx.Response(200, json={"content": "backup reply"})

    sync_type = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kwargs: sync_type(**(kwargs | {"transport": httpx.MockTransport(respond)})),
    )
    mock_async_transport(monkeypatch, respond)
    monkeypatch.setattr(facade, "neuro_notify_ai_model_roundtrip", lambda **kwargs: None)
    current = adapter()
    try:
        result = (
            await current.chat_completion([], provider="primary", model="first")
            if asynchronous
            else current.chat_completion_sync([], provider="primary", model="first")
        )
        assert result["choices"][0]["message"]["content"] == "backup reply"
        assert calls == [("primary", "first", True), ("backup", "second", False)]
    finally:
        await current.close()


@pytest.mark.parametrize(
    "status,message", [(429, "synthetic quota exhausted"), (403, "synthetic insufficient_quota")]
)
@pytest.mark.asyncio
async def test_async_explicit_no_failover_never_discovers_or_sends_backup(
    monkeypatch, status, message
):
    monkeypatch.setenv("XCAGI_LLM_CHAT_FAILOVER", "1")
    calls = []

    def respond(request):
        assert request.method == "POST"
        payload = json.loads(request.content)
        calls.append((payload["provider"], payload["model"], payload["allow_failover"]))
        return httpx.Response(status, text=message)

    mock_async_transport(monkeypatch, respond)
    current = adapter()
    discovery = Mock(return_value=[("primary", "first"), ("backup", "second")])
    monkeypatch.setattr(current, "_list_chat_failover_candidates_sync", discovery)
    try:
        with pytest.raises(ValueError, match=f"平台错误\\({status}\\)"):
            await current.chat_completion(
                [], provider="primary", model="first", allow_failover=False
            )
        discovery.assert_not_called()
        assert calls == [("primary", "first", False)]
    finally:
        await current.close()


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("status", [200, 429])
@pytest.mark.asyncio
async def test_audited_completion_keeps_hook_local_and_captures_exact_raw_before_parse(
    monkeypatch, mode, status
):
    raw = b'data: {"delta":"synthetic reply"}\n\n'
    events, captured, posted = [], [], []

    class Response(httpx.Response):
        def json(self, **kwargs):
            events.append("parse")
            assert events[0] == "capture"
            return super().json(**kwargs)

    def respond(request):
        posted.append(json.loads(request.content))
        assert "_reviewed_excel_audit_response" not in posted[-1]
        return Response(status, content=raw, headers={"x-request-id": "synthetic-request"})

    def capture(body, code, request_id):
        events.append("capture")
        captured.append((body, code, request_id))

    sync_type = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kwargs: sync_type(**(kwargs | {"transport": httpx.MockTransport(respond)})),
    )
    mock_async_transport(monkeypatch, respond)
    monkeypatch.setattr(facade, "neuro_notify_ai_model_roundtrip", lambda **_: None)
    current = adapter()
    call = current.chat_completion if mode == "async" else current.chat_completion_sync
    kwargs = {
        "provider": "primary",
        "model": "first",
        "allow_failover": False,
        "_reviewed_excel_audit_response": capture,
    }
    try:
        if status >= 400:
            with pytest.raises(ValueError, match="平台错误"):
                if mode == "async":
                    await call([], **kwargs)
                else:
                    call([], **kwargs)
            assert events == ["capture"]
        else:
            result = await call([], **kwargs) if mode == "async" else call([], **kwargs)
            assert result["choices"][0]["message"]["content"] == "synthetic reply"
            assert events == ["capture"]
        assert captured == [(raw, status, "synthetic-request")]
        assert len(posted) == 1 and posted[0]["allow_failover"] is False
    finally:
        await current.close()


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("failure_type", [ValueError, RuntimeError, httpx.ReadError])
@pytest.mark.asyncio
async def test_audit_archive_failure_propagates_without_backup_or_private_log(
    monkeypatch, caplog, mode, failure_type
):
    posted, captured = [], []
    failure = failure_type("synthetic-private-archive-quota-exhausted")

    def respond(request):
        posted.append(json.loads(request.content)["provider"])
        return httpx.Response(429, content=b'{"error":"quota exhausted"}')

    def capture(*args):
        captured.append(args)
        raise failure

    sync_type = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kwargs: sync_type(**(kwargs | {"transport": httpx.MockTransport(respond)})),
    )
    mock_async_transport(monkeypatch, respond)
    current = adapter()
    monkeypatch.setattr(
        current,
        "_list_chat_failover_candidates_sync",
        lambda *_: [("primary", "first"), ("backup", "second")],
    )
    try:
        with pytest.raises(failure_type) as error:
            if mode == "async":
                await current.chat_completion(
                    [], provider="primary", model="first", _reviewed_excel_audit_response=capture
                )
            else:
                current.chat_completion_sync(
                    [], provider="primary", model="first", _reviewed_excel_audit_response=capture
                )
        assert error.value is failure
        assert posted == ["primary"] and len(captured) == 1
        assert "synthetic-private" not in caplog.text
    finally:
        await current.close()


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.asyncio
async def test_audited_route_token_echo_is_never_archived_logged_or_retried(
    monkeypatch, caplog, mode
):
    opaque = "synthetic-opaque-encrypted-route-token"
    posted = []
    capture = Mock()

    def respond(request):
        payload = json.loads(request.content)
        posted.append(payload["provider"])
        assert payload["route_token"] == opaque
        return httpx.Response(
            429, content=json.dumps({"error": "quota exhausted", "echo": opaque}).encode()
        )

    sync_type = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kwargs: sync_type(**(kwargs | {"transport": httpx.MockTransport(respond)})),
    )
    mock_async_transport(monkeypatch, respond)
    current = adapter()
    monkeypatch.setattr(
        current,
        "_list_chat_failover_candidates_sync",
        lambda *_: [("primary", "first"), ("backup", "second")],
    )
    kwargs = {
        "provider": "primary",
        "model": "first",
        "route_token": opaque,
        "key_source": "platform",
        "_reviewed_excel_audit_response": capture,
    }
    try:
        with pytest.raises(ValueError, match="敏感凭据，未归档") as failure:
            if mode == "async":
                await current.chat_completion([], **kwargs)
            else:
                current.chat_completion_sync([], **kwargs)
        capture.assert_not_called()
        assert posted == ["primary"]
        assert opaque not in str(failure.value) + caplog.text
    finally:
        await current.close()


@pytest.mark.parametrize("cancel", [False, True])
@pytest.mark.asyncio
async def test_async_stream_closes_http_body_on_close_or_cancellation(monkeypatch, cancel):
    waiting = asyncio.Event()

    class Body(httpx.AsyncByteStream):
        closed = 0

        async def __aiter__(self):
            yield b'data: {"delta":"first"}\n\n'
            waiting.set()
            await asyncio.Event().wait()

        async def aclose(self):
            self.closed += 1

    body = Body()
    mock_async_transport(monkeypatch, lambda request: httpx.Response(200, stream=body))
    current = adapter()
    source = current.stream_chat_completion([])
    try:
        assert await anext(source) == '{"delta":"first"}'
        if cancel:
            pending = asyncio.create_task(anext(source))
            await asyncio.wait_for(waiting.wait(), 2)
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
        else:
            await source.aclose()
        assert body.closed == 1
    finally:
        await source.aclose()
        await current.close()


def test_partial_sync_stream_is_closed_without_retrying_another_model(monkeypatch):
    monkeypatch.setenv("XCAGI_LLM_CHAT_FAILOVER", "1")
    calls = []

    class Body(httpx.SyncByteStream):
        closed = 0

        def __iter__(self):
            yield b'data: {"delta":"first"}\n\n'
            raise httpx.ReadError("synthetic interrupted body")

        def close(self):
            self.closed += 1

    body = Body()

    def respond(request):
        calls.append(json.loads(request.content)["provider"])
        return httpx.Response(200, stream=body)

    sync_type = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kwargs: sync_type(**(kwargs | {"transport": httpx.MockTransport(respond)})),
    )
    current = adapter()
    monkeypatch.setattr(
        current,
        "_list_chat_failover_candidates_sync",
        lambda *args: [("primary", "first"), ("backup", "second")],
    )
    source = current.stream_chat_completion_sync([])

    assert next(source) == '{"delta":"first"}'
    with pytest.raises(httpx.ReadError, match="interrupted body"):
        next(source)
    assert calls == ["primary"]
    assert body.closed == 1


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("supports_images", [False, True])
@pytest.mark.asyncio
async def test_image_preparation_keeps_vision_or_converts_through_local_ocr(
    monkeypatch, asynchronous, supports_images
):
    from app.application.workflow import multimodal_user_content

    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Read this synthetic image"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}},
            ],
        }
    ]
    converted = [{"role": "user", "content": "synthetic local OCR result"}]
    ocr = Mock(return_value=converted)
    monkeypatch.setattr(multimodal_user_content, "replace_image_parts_with_ocr_text", ocr)
    current = adapter()
    if asynchronous:
        vision = AsyncMock(return_value=supports_images)
        monkeypatch.setattr(current, "_model_vision_support", vision)
        result = await current._prepare_messages(messages, "fixture", "selected")
        vision.assert_awaited_once_with("fixture", "selected")
    else:
        vision = Mock(return_value=supports_images)
        monkeypatch.setattr(current, "_model_vision_support_sync", vision)
        result = current._prepare_messages_sync(messages, "fixture", "selected")
        vision.assert_called_once_with("fixture", "selected")
    if supports_images:
        assert result is messages
        ocr.assert_not_called()
    else:
        assert result is converted
        ocr.assert_called_once_with(
            messages, model_label="fixture/selected", model_confirmed_text_only=True
        )


def test_capabilities_import_without_importing_public_adapter():
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            "import importlib, sys; prefix='app.application.'; "
            "[importlib.import_module(prefix+'market_llm.'+name) for name in "
            "('protocols','authentication','catalog','multimodal','responses','routing',"
            "'completions','streaming','account_queries')]; "
            "assert 'app.domain.shared_services.conversation.modstore_adapter' not in sys.modules",
        ],
        cwd=Path(__file__).resolve().parents[2],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr + completed.stdout


@pytest.fixture
def request_market(monkeypatch):
    """Real request adapter with synthetic account credentials and HTTP transport."""
    monkeypatch.setenv("MODSTORE_PLATFORM_URL", "https://market.invalid")
    monkeypatch.setenv("LLM_PROVIDER", "stale-local")
    monkeypatch.setenv("LLM_MODEL", "stale-model")
    monkeypatch.setattr(
        facade.authentication,
        "resolve_credential",
        lambda *args: facade.authentication.Credential("synthetic-account", "session"),
    )
    sync_type = httpx.Client

    def build(handler):
        monkeypatch.setattr(
            httpx,
            "Client",
            lambda **kwargs: sync_type(**(kwargs | {"transport": httpx.MockTransport(handler)})),
        )
        mock_async_transport(monkeypatch, handler)
        return facade.create_modstore_openai_client_from_request(Mock())

    return build


@pytest.mark.parametrize("stream", [False, True])
def test_explicit_model_resolves_its_own_snapshot_without_default_discovery(request_market, stream):
    requests = []

    def respond(request):
        requests.append(request.method)
        if request.method == "GET":
            assert dict(request.url.params) == {"provider": "byok", "model": "chosen"}
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "provider": "byok",
                    "model": "chosen",
                    "route_source": "explicit",
                    "key_source": "byok",
                    "config_revision": "account-1",
                    "route_token": "synthetic-snapshot",
                },
            )
        payload = json.loads(request.content)
        assert (payload["provider"], payload["model"]) == ("byok", "chosen")
        assert payload["route_token"] == "synthetic-snapshot"
        assert payload["allow_failover"] is False
        return (
            httpx.Response(200, text='data: {"delta":"selected"}\n\n')
            if stream
            else httpx.Response(200, json={"content": "selected"})
        )

    client = request_market(respond)
    result = client.chat.completions.create(messages=[], model="byok/chosen", stream=stream)
    if stream:
        assert list(result)[-1].choices[0].delta.content == "selected"
    else:
        assert result.choices[0].message.content == "selected"
    assert requests == ["GET", "POST"]


@pytest.mark.parametrize(
    "status,payload",
    [
        (400, {"detail": "synthetic-private"}),
        (503, {}),
        (200, {"ok": False}),
        (200, {"ok": True, "provider": "openai"}),
    ],
)
def test_unresolved_default_never_sends_stale_local_model(request_market, status, payload):
    requests = []

    def respond(request):
        requests.append(request.method)
        assert request.method == "GET"
        return httpx.Response(status, json=payload)

    client = request_market(respond)
    with pytest.raises(ValueError) as failure:
        list(client.chat.completions.create(messages=[], stream=True))
    assert "synthetic-private" not in str(failure.value)
    assert requests == ["GET"]


def test_server_default_cache_does_not_cross_account_credentials(request_market):
    accounts = []

    def respond(request):
        account = request.headers["Authorization"]
        accounts.append(account)
        return httpx.Response(
            200,
            json={
                "ok": True,
                "provider": "openai",
                "model": "first" if account.endswith("synthetic-account") else "second",
            },
        )

    client = request_market(respond)
    assert client.default_model == "first"
    assert client.default_provider == "openai"
    client.adapter.auth_token = "synthetic-next-account"
    assert client.default_model == "second"
    assert accounts == ["Bearer synthetic-account", "Bearer synthetic-next-account"]


def test_default_route_falls_back_when_market_unreachable(request_market):
    def respond(request):
        raise httpx.ConnectTimeout("handshake timed out")

    client = request_market(respond)
    assert client.adapter.resolve_default_route() == ("stale-local", "stale-model")


def test_default_route_keeps_platform_rejection_authoritative(request_market):
    def respond(request):
        return httpx.Response(503, json={"detail": "temporarily unavailable"})

    client = request_market(respond)
    with pytest.raises(facade._transport.MarketModelError):
        client.adapter.resolve_default_route()


def test_route_snapshot_survives_platform_outage(request_market, tmp_path, monkeypatch):
    monkeypatch.setenv("XCAGI_ROUTE_SNAPSHOT_PATH", str(tmp_path / "route.json"))

    def healthy(request):
        return httpx.Response(200, json={"ok": True, "provider": "openai", "model": "server"})

    assert request_market(healthy).adapter.resolve_default_route() == ("openai", "server")

    def down(request):
        raise httpx.ConnectTimeout("handshake timed out")

    assert request_market(down).adapter.resolve_default_route() == ("openai", "server")


def test_explicit_session_defaults_override_host_environment(request_market):
    request_market(
        lambda request: pytest.fail("Explicit session selection must not discover defaults")
    )
    selected = facade.ModstorePlatformAdapter.from_request(
        Mock(), default_provider="explicit", default_model="selected"
    )
    client = facade.ModstoreOpenAICompatibleClient(selected)
    assert (client.default_provider, client.default_model) == ("explicit", "selected")
    # Process-configured direct adapters retain their existing environment route.
    assert facade.ModstorePlatformAdapter().resolve_default_route() == (
        "stale-local",
        "stale-model",
    )


@pytest.mark.parametrize("mode", ["async", "async-stream"])
@pytest.mark.asyncio
async def test_async_adapter_uses_account_default(request_market, mode):
    methods = []

    def respond(request):
        methods.append(request.method)
        if request.method == "GET":
            return httpx.Response(200, json={"ok": True, "provider": "openai", "model": "server"})
        payload = json.loads(request.content)
        assert (payload["provider"], payload["model"]) == ("openai", "server")
        return (
            httpx.Response(200, text='data: {"delta":"reply"}\n\n')
            if mode == "async-stream"
            else httpx.Response(200, json={"content": "reply"})
        )

    current = request_market(respond).adapter
    try:
        if mode == "async":
            assert (await current.chat_completion([]))["choices"][0]["message"][
                "content"
            ] == "reply"
        else:
            assert [value async for value in current.stream_chat_completion([])] == [
                '{"delta":"reply"}'
            ]
        assert methods == ["GET", "POST"]
    finally:
        await current.close()


@pytest.mark.asyncio
async def test_async_default_route_and_chat_keep_the_same_credential_snapshot(request_market):
    observed = []

    def respond(request):
        observed.append((request.method, request.headers["Authorization"]))
        if request.method == "GET":
            return httpx.Response(
                200, json={"ok": True, "provider": "openai", "model": "owned-model"}
            )
        assert json.loads(request.content)["model"] == "owned-model"
        return httpx.Response(200, json={"content": "reply"})

    current = request_market(respond).adapter
    current._default_route_lock.acquire()
    task = asyncio.create_task(current.chat_completion([]))
    # Let the async request capture its credential, then hold model discovery
    # until another session refresh changes the adapter's mutable token.
    await asyncio.sleep(0)
    current.auth_token = "synthetic-next-account"
    current._default_route_lock.release()
    try:
        assert (await task)["choices"][0]["message"]["content"] == "reply"
        assert observed == [
            ("GET", "Bearer synthetic-account"),
            ("POST", "Bearer synthetic-account"),
        ]
    finally:
        await current.close()


@pytest.mark.parametrize("stream", [False, True])
def test_sync_default_route_and_chat_keep_the_same_credential_snapshot(request_market, stream):
    observed = []

    def respond(request):
        observed.append((request.method, request.headers["Authorization"]))
        if request.method == "GET":
            current.auth_token = "synthetic-next-account"
            return httpx.Response(
                200, json={"ok": True, "provider": "openai", "model": "owned-model"}
            )
        assert json.loads(request.content)["model"] == "owned-model"
        return (
            httpx.Response(200, text='data: {"delta":"reply"}\n\n')
            if stream
            else httpx.Response(200, json={"content": "reply"})
        )

    current = request_market(respond).adapter
    if stream:
        assert list(current.stream_chat_completion_sync([])) == ['{"delta":"reply"}']
    else:
        assert current.chat_completion_sync([])["choices"][0]["message"]["content"] == "reply"
    assert observed == [("GET", "Bearer synthetic-account"), ("POST", "Bearer synthetic-account")]


@pytest.fixture
def desktop_model_status_client(session_database, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.legacy.routes.legacy_compat import _register_xcagi_compat_routes
    from app.utils.deployment import is_desktop_mode

    monkeypatch.setenv("XCAGI_DESKTOP_MODE", "1")
    monkeypatch.setenv("MODSTORE_PLATFORM_URL", "https://market.invalid")
    assert is_desktop_mode()
    application = FastAPI()
    _register_xcagi_compat_routes(application)
    with TestClient(application) as client:
        yield client


@pytest.mark.parametrize("session_id", [None, "synthetic-unknown", "synthetic-session-73"])
def test_model_status_requires_real_session_and_its_market_binding(
    desktop_model_status_client, monkeypatch, session_id
):
    outbound = Mock(
        side_effect=AssertionError(
            "No discovery without both local identity and its market binding"
        )
    )
    monkeypatch.setattr(facade, "_httpx_sync_client", outbound)
    monkeypatch.setenv("MODSTORE_AUTH_TOKEN", "synthetic-host-token")
    if session_id:
        desktop_model_status_client.cookies.set("session_id", session_id)
    response = desktop_model_status_client.get(
        "/api/conversation/model-status", headers={"X-User-ID": "71"}
    )
    assert response.status_code == 401
    outbound.assert_not_called()


@pytest.mark.parametrize(("status", "expected"), [(400, 400), (401, 401), (503, 200)])
def test_model_status_failure_never_exposes_upstream_error_body(
    desktop_model_status_client, monkeypatch, status, expected
):
    monkeypatch.setattr(
        facade,
        "_httpx_sync_client",
        lambda **kwargs: httpx.Client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    status,
                    json={"message": "synthetic-secret", "endpoint": "https://private.invalid"},
                )
            ),
            **kwargs,
        ),
    )
    desktop_model_status_client.cookies.set("session_id", "synthetic-session-71")
    response = desktop_model_status_client.get("/api/conversation/model-status")
    assert response.status_code == expected
    assert "synthetic-secret" not in response.text
    assert "private.invalid" not in response.text
    if expected == 200:
        assert response.json()["degraded"] is True
        assert "模型" in response.json()["reason"]
    else:
        assert "模型" in response.json()["detail"]


@pytest.mark.parametrize("mode", ["sync", "async", "stream", "async-stream"])
@pytest.mark.asyncio
async def test_turn_snapshot_rotation_and_actual_route_receipt(request_market, mode):
    revision = "first"
    posts = []
    metadata = lambda rev: {
        "provider": "xiaomi",
        "model": f"chat-{rev}",
        "route_source": "platform_configuration",
        "key_source": "platform",
        "config_revision": rev,
    }

    def respond(request):
        if request.method == "GET":
            return httpx.Response(
                200, json={"ok": True, **metadata(revision), "route_token": f"snapshot-{revision}"}
            )
        payload = json.loads(request.content)
        posts.append(payload)
        rev = payload["config_revision"]
        assert payload["route_token"] == f"snapshot-{rev}"
        assert payload["model"] == f"chat-{rev}"
        assert payload["allow_failover"] is False
        if "stream" in mode:
            return httpx.Response(
                200,
                text=(
                    "event: meta\ndata: " + json.dumps(metadata(rev)) + "\n\n"
                    'event: delta\ndata: {"delta":"reply"}\n\n'
                    'event: done\ndata: {"ok":true}\n\n'
                ),
            )
        return httpx.Response(200, json={"content": "reply", **metadata(rev)})

    first = request_market(respond).adapter
    assert first.resolve_default_route_metadata() == metadata("first")
    revision = "second"

    async def invoke(adapter):
        if mode == "sync":
            adapter.chat_completion_sync([])
        elif mode == "async":
            await adapter.chat_completion([])
        elif mode == "stream":
            list(adapter.stream_chat_completion_sync([]))
        else:
            [item async for item in adapter.stream_chat_completion([])]

    try:
        await invoke(first)
        await invoke(first)
        assert first.last_route_metadata == metadata("first")
        with pytest.raises(ValueError):
            first.chat_completion_sync([], model="other/chosen")
        second = facade.ModstorePlatformAdapter.from_request(Mock())
        try:
            await invoke(second)
            assert second.last_route_metadata == metadata("second")
        finally:
            await second.close()
        assert [post["config_revision"] for post in posts] == ["first", "first", "second"]
    finally:
        await first.close()


def test_request_client_is_reused_only_within_one_http_request(request_market):
    from starlette.requests import Request

    request_market(lambda request: pytest.fail("Client creation must not resolve a model"))
    one = Request({"type": "http", "headers": []})
    two = Request({"type": "http", "headers": []})
    first = facade.create_modstore_openai_client_from_request(one)
    assert facade.create_modstore_openai_client_from_request(one) is first
    assert facade.create_modstore_openai_client_from_request(two) is not first


@pytest.mark.parametrize("code", ["INVALID_CHAT_PREFERENCE", "NO_BYOK_CHAT_MODEL"])
def test_invalid_chat_preference_status_offers_safe_recovery(
    desktop_model_status_client, monkeypatch, code
):
    monkeypatch.setattr(
        facade,
        "_httpx_sync_client",
        lambda **kwargs: httpx.Client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    400,
                    json={
                        "detail": {
                            "code": code,
                            "message": "synthetic-secret",
                            "recovery": "synthetic-private-url",
                        }
                    },
                )
            ),
            **kwargs,
        ),
    )
    desktop_model_status_client.cookies.set("session_id", "synthetic-session-71")
    response = desktop_model_status_client.get("/api/conversation/model-status")
    assert response.status_code == 400
    assert response.json()["detail"]["code"] == code
    assert response.json()["detail"]["recovery"] == "choose_chat_model_or_follow_platform"
    assert "synthetic-" not in response.text


@pytest.mark.parametrize("uid", [71, 72])
def test_preference_recovery_uses_own_session_authorization(
    desktop_model_status_client, monkeypatch, uid
):
    observed = []

    def respond(request):
        observed.append(request)
        assert request.method == "PUT" and request.url.path == "/api/llm/preferences"
        assert request.headers["Authorization"] == f"Bearer synthetic-owned-{uid}"
        assert json.loads(request.content) == {"mode": "platform"}
        receipt = {"ok": True, "api_key": "synthetic-secret"}
        if uid == 72:
            receipt["preferences"] = {"mode": "platform"}
        return httpx.Response(200, json=receipt)

    monkeypatch.setattr(
        facade,
        "_httpx_sync_client",
        lambda **kwargs: httpx.Client(**(kwargs | {"transport": httpx.MockTransport(respond)})),
    )
    desktop_model_status_client.cookies.set("session_id", f"synthetic-session-{uid}")
    result = desktop_model_status_client.put(
        "/api/conversation/model-preference",
        json={"mode": "platform"},
        headers={"Authorization": "Bearer forged", "X-User-ID": "999"},
    )
    assert result.status_code == 200 and result.json() == {"ok": True}
    assert len(observed) == 1


@pytest.mark.parametrize("session", [None, "synthetic-session-73"])
def test_preference_recovery_requires_market_bound_session(
    desktop_model_status_client, monkeypatch, session
):
    outgoing = Mock(side_effect=AssertionError("No market update without bound local identity"))
    monkeypatch.setattr(facade, "_httpx_sync_client", outgoing)
    if session:
        desktop_model_status_client.cookies.set("session_id", session)
    result = desktop_model_status_client.put(
        "/api/conversation/model-preference", json={"mode": "platform"}
    )
    assert result.status_code == 401
    outgoing.assert_not_called()


def test_preference_recovery_rejects_arbitrary_mutations(desktop_model_status_client, monkeypatch):
    outgoing = Mock(side_effect=AssertionError("Recovery cannot alter models or another account"))
    monkeypatch.setattr(facade, "_httpx_sync_client", outgoing)
    desktop_model_status_client.cookies.set("session_id", "synthetic-session-71")
    result = desktop_model_status_client.put(
        "/api/conversation/model-preference", json={"mode": "platform", "user_id": 72}
    )
    assert result.status_code == 400
    outgoing.assert_not_called()


@pytest.mark.parametrize("mode", ["sync", "async", "stream", "async-stream"])
@pytest.mark.asyncio
async def test_expired_snapshot_ends_turn_without_reselect_or_secret_echo(request_market, mode):
    methods = []

    def respond(request):
        methods.append(request.method)
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "provider": "xiaomi",
                    "model": "chat",
                    "key_source": "platform",
                    "config_revision": "old",
                    "route_token": "synthetic-token",
                },
            )
        return httpx.Response(409, json={"detail": "synthetic-secret synthetic-token"})

    adapter = request_market(respond).adapter
    try:
        with pytest.raises(ValueError, match="重新发送") as failure:
            if mode == "sync":
                adapter.chat_completion_sync([])
            elif mode == "async":
                await adapter.chat_completion([])
            elif mode == "stream":
                list(adapter.stream_chat_completion_sync([]))
            else:
                [item async for item in adapter.stream_chat_completion([])]
        assert "synthetic-" not in str(failure.value)
        assert methods == ["GET", "POST"]
        assert adapter.last_route_metadata.get("route_state") == "selected"
    finally:
        await adapter.close()


@pytest.mark.parametrize("status", [200, 429])
@pytest.mark.asyncio
async def test_audited_snapshot_preserves_pin_raw_receipt_and_safe_failure(
    request_market, monkeypatch, status
):
    identity = {
        "provider": "xiaomi",
        "model": "flash",
        "route_source": "platform_default",
        "key_source": "platform",
        "config_revision": "r1",
    }
    body = (
        {"content": "synthetic reply", **identity}
        if status == 200
        else {
            "detail": {
                **identity,
                "route_state": "failed",
                "error": "synthetic-private-upstream-quota",
            }
        }
    )
    raw = json.dumps(body, indent=2).encode()
    requests, captured = [], []

    class Response(httpx.Response):
        def json(self, **kwargs):
            assert captured == [(raw, status, "synthetic-audit-request")]
            return super().json(**kwargs)

    def respond(request):
        requests.append(request.method)
        if request.method == "GET":
            return httpx.Response(
                200, json={"ok": True, **identity, "route_token": "synthetic-snapshot"}
            )
        payload = json.loads(request.content)
        assert payload["route_token"] == "synthetic-snapshot"
        assert payload["key_source"] == "platform" and payload["config_revision"] == "r1"
        assert payload["allow_failover"] is False
        assert "_reviewed_excel_audit_response" not in payload
        return Response(status, content=raw, headers={"x-request-id": "synthetic-audit-request"})

    current = request_market(respond).adapter
    discovery = Mock(side_effect=AssertionError("pinned audit cannot discover backup"))
    monkeypatch.setattr(current, "_list_chat_failover_candidates_sync", discovery)
    try:
        call = current.chat_completion(
            [], _reviewed_excel_audit_response=lambda *args: captured.append(args)
        )
        if status >= 400:
            with pytest.raises(ValueError) as failure:
                await call
            assert "synthetic-private" not in str(failure.value)
            assert current.last_route_metadata["route_state"] == "failed"
        else:
            result = await call
            assert result["choices"][0]["message"]["content"] == "synthetic reply"
        assert captured == [(raw, status, "synthetic-audit-request")]
        assert requests == ["GET", "POST"]
        discovery.assert_not_called()
    finally:
        await current.close()


def test_explicit_alias_sends_and_reuses_canonical_snapshot_route(request_market):
    methods = []

    def respond(request):
        methods.append(request.method)
        if request.method == "GET":
            assert dict(request.url.params) == {"provider": "xiaomi", "model": "mimo-v2.5"}
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "provider": "xiaomi",
                    "model": "mimo-v2.6-flash",
                    "key_source": "platform",
                    "config_revision": "current",
                    "route_token": "synthetic-alias-token",
                },
            )
        payload = json.loads(request.content)
        assert (payload["provider"], payload["model"]) == ("xiaomi", "mimo-v2.6-flash")
        assert payload["route_token"] == "synthetic-alias-token"
        return httpx.Response(
            200, json={"content": "reply", "provider": "xiaomi", "model": "mimo-v2.6-flash"}
        )

    client = request_market(respond)
    for _ in range(2):
        client.chat.completions.create(messages=[], model="xiaomi/mimo-v2.5")
    assert client.default_model == "mimo-v2.6-flash"
    assert methods == ["GET", "POST", "POST"]


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("outcome", ["completed", "failed", "cancelled"])
@pytest.mark.asyncio
async def test_stream_route_selection_requires_a_terminal_gateway_receipt(
    request_market, asynchronous, outcome
):
    identity = {
        "provider": "xiaomi",
        "model": "flash",
        "route_source": "platform_default",
        "key_source": "platform",
        "config_revision": "r1",
    }

    def respond(request):
        if request.method == "GET":
            return httpx.Response(
                200, json={"ok": True, **identity, "route_token": "private-snapshot"}
            )
        selected = (
            "event: meta\ndata: " + json.dumps({**identity, "route_state": "selected"}) + "\n\n"
        )
        if outcome == "cancelled":
            return httpx.Response(200, text=selected)
        event = "done" if outcome == "completed" else "error"
        terminal = {**identity, "route_state": outcome, "ok": outcome == "completed", "status": 401}
        return httpx.Response(
            200, text=selected + f"event: {event}\ndata: " + json.dumps(terminal) + "\n\n"
        )

    adapter = request_market(respond).adapter
    try:
        if asynchronous:
            stream = adapter.stream_chat_completion([])
            selected = json.loads(await anext(stream))
            assert selected["route_metadata"]["route_state"] == "selected"
            if outcome == "cancelled":
                await stream.aclose()
            elif outcome == "failed":
                with pytest.raises(ValueError):
                    [chunk async for chunk in stream]
            else:
                [chunk async for chunk in stream]
        else:
            stream = adapter.stream_chat_completion_sync([])
            selected = json.loads(next(stream))
            assert selected["route_metadata"]["route_state"] == "selected"
            if outcome == "cancelled":
                stream.close()
            elif outcome == "failed":
                with pytest.raises(ValueError):
                    list(stream)
            else:
                list(stream)
        expected = "selected" if outcome == "cancelled" else outcome
        assert adapter.last_route_metadata == {**identity, "route_state": expected}
        assert "private-snapshot" not in json.dumps(adapter.last_route_metadata)
    finally:
        await adapter.close()


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.asyncio
async def test_sync_route_failure_receipt_comes_only_from_gateway_error_identity(
    request_market, asynchronous
):
    identity = {
        "provider": "xiaomi",
        "model": "flash",
        "route_source": "platform_default",
        "key_source": "platform",
        "config_revision": "r1",
    }

    def respond(request):
        if request.method == "GET":
            return httpx.Response(
                200, json={"ok": True, **identity, "route_token": "private-snapshot"}
            )
        return httpx.Response(
            401,
            json={
                "detail": {**identity, "route_state": "failed", "api_key_masked": "private-mask"}
            },
        )

    adapter = request_market(respond).adapter
    try:
        with pytest.raises(ValueError):
            if asynchronous:
                await adapter.chat_completion([])
            else:
                adapter.chat_completion_sync([])
        assert adapter.last_route_metadata == {**identity, "route_state": "failed"}
        assert "private-" not in json.dumps(adapter.last_route_metadata)
    finally:
        await adapter.close()


@pytest.mark.parametrize(
    "status, body",
    [
        (302, b'{"ok":true}'),
        (202, b'{"ok":true}'),
        (200, b""),
        (200, b"[]"),
        (200, b'{"ok":false}'),
        (200, b'{"ok":"true"}'),
        (200, b'{"ok":true,"preferences":null}'),
        (200, b'{"ok":true,"preferences":{"mode":"explicit"}}'),
    ],
)
def test_preference_recovery_requires_confirmed_save(
    desktop_model_status_client, monkeypatch, status, body
):
    respond = Mock(return_value=httpx.Response(status, content=body))
    monkeypatch.setattr(
        facade,
        "_httpx_sync_client",
        lambda **kwargs: httpx.Client(**(kwargs | {"transport": httpx.MockTransport(respond)})),
    )
    desktop_model_status_client.cookies.set("session_id", "synthetic-session-71")
    result = desktop_model_status_client.put(
        "/api/conversation/model-preference", json={"mode": "platform"}
    )
    assert result.status_code == 502
    respond.assert_called_once()
