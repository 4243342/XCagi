"""app/services/conversation/modstore_adapter 纯函数单测。"""

from __future__ import annotations

import json

import httpx
import pytest


@pytest.fixture
def local_inference_receiver():
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    state = {"posts": 0, "delay": 0}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            state["posts"] += 1
            threading.Event().wait(state["delay"])
            try:
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")
            except BrokenPipeError:
                pass

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/api/llm/chat/stream", state
    finally:
        server.shutdown()
        server.server_close()
        worker.join(5)


def test_connect_failures_retry_before_the_single_post(local_inference_receiver, monkeypatch):
    import httpcore

    from app.infrastructure.modstore_transport import httpx_sync_client

    monkeypatch.delenv("XCAGI_MARKET_PROXY", raising=False)
    monkeypatch.setenv("XCAGI_MARKET_CONNECT_ATTEMPTS", "3")
    url, state = local_inference_receiver
    with httpx_sync_client(timeout=2) as client:
        backend = client._transport._pool._network_backend
        connect = backend.connect_tcp
        attempts = []

        def flaky_connect(*args, **kwargs):
            attempts.append(1)
            if len(attempts) < 3:
                raise httpcore.ConnectError("synthetic pre-send failure")
            return connect(*args, **kwargs)

        monkeypatch.setattr(backend, "connect_tcp", flaky_connect)
        assert client.post(url, json={"synthetic": True}).status_code == 200
    assert len(attempts) == 3
    assert state["posts"] == 1


def test_read_timeout_never_replays_a_sent_post(local_inference_receiver, monkeypatch):
    from app.infrastructure.modstore_transport import httpx_sync_client

    monkeypatch.delenv("XCAGI_MARKET_PROXY", raising=False)
    url, state = local_inference_receiver
    state["delay"] = 0.2
    with httpx_sync_client(timeout=0.03) as client, pytest.raises(httpx.ReadTimeout):
        client.post(url, json={"synthetic": True})
    assert state["posts"] == 1


@pytest.mark.asyncio
async def test_official_market_http_egress_uses_xcagi_address(monkeypatch, tmp_path):
    from starlette.requests import Request

    from app.application import market_account
    from app.application.elt.llm_session_provider import SessionMarketProvider
    from app.domain.shared_services.conversation.modstore_adapter import ModstorePlatformAdapter
    from app.fastapi_routes import ai_assistant_tts, voice_routes

    base_url = "https://xiu-ci.com"
    address = "192.0.2.10"
    monkeypatch.setenv("XCAGI_MARKET_BASE_URL", base_url)
    monkeypatch.setenv("XCAGI_MARKET_LOCAL_ADDRESS", address)
    monkeypatch.setenv("HTTPS_PROXY", "http://environment-proxy.invalid")
    monkeypatch.delenv("XCAGI_MARKET_PROXY", raising=False)
    monkeypatch.setenv("XCAGI_LLM_CHAT_FAILOVER", "0")
    monkeypatch.setenv("XCAGI_TTS_PLATFORM_ONLY", "1")
    monkeypatch.setattr(ai_assistant_tts, "_session_market_token", lambda request: "test-token")
    monkeypatch.setattr(voice_routes, "_asr_wav", lambda path: (b"RIFF", 1.0))
    replies = {
        "/api/account/me": {"json": {"id": 71}},
        "/api/llm/chat/requests/test-call": {"json": {"state": "completed"}},
        "/api/llm/chat/stream": {"text": 'data: {"delta":"ok"}\n\ndata: [DONE]\n\n'},
        "/api/workbench/asr": {"json": {"provider": "mimo", "text": "ok"}},
        "/api/workbench/tts": {
            "content": b"audio",
            "headers": {"Content-Type": "audio/wav", "x-tts-provider": "mimo"},
        },
    }
    calls = []

    def respond(request):
        assert request.url.host == "xiu-ci.com"
        assert request.headers["Authorization"] == "Bearer test-token"
        calls.append(request.url.path)
        return httpx.Response(200, **replies[request.url.path])

    market_transport = httpx.MockTransport(respond)

    def transport_factory(**kwargs):
        assert kwargs["local_address"] == address
        assert kwargs["trust_env"] is False
        return market_transport

    def client_factory(client_type):
        def create_client(**kwargs):
            assert kwargs.get("transport") is market_transport
            assert kwargs.get("trust_env") is False
            assert kwargs.get("proxy") is None
            return client_type(**kwargs)

        return create_client

    monkeypatch.setattr(httpx, "HTTPTransport", transport_factory)
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", transport_factory)
    monkeypatch.setattr(httpx, "Client", client_factory(httpx.Client))
    monkeypatch.setattr(httpx, "AsyncClient", client_factory(httpx.AsyncClient))
    account = market_account._http_transport()
    assert await account.request("GET", "/api/account/me", authorization="test-token") == {"id": 71}
    elt = SessionMarketProvider(71, "test-token", timeout_seconds=5)
    assert await elt.lookup_call("test-call") == {"supported": True, "state": "completed"}
    chat = ModstorePlatformAdapter(platform_url=base_url, auth_token="test-token", user_id=71)
    try:
        messages = [{"role": "user", "content": "test"}]
        result = chat.chat_completion_sync(messages, model="test/model")
        assert result["choices"][0]["message"]["content"] == "ok"
        assert [
            part async for part in chat.stream_chat_completion(messages, model="test/model")
        ] == ['{"delta":"ok"}']
    finally:
        await chat.close()
    request = Request({"type": "http", "headers": []})
    assert (await voice_routes._platform_transcribe(request, tmp_path / "test.wav", None))[
        "text"
    ] == "ok"
    assert ai_assistant_tts._platform_mimo_audio(request, "test", None, None)["provider"] == "mimo"
    assert sorted(calls) == sorted([*replies, "/api/llm/chat/stream"])


from app.domain.shared_services.conversation.modstore_adapter import (
    _iter_market_sse_data_payloads,
    _iter_market_transport_plans,
    _market_connect_attempts,
    _market_connect_timeout,
    _normalize_stream_choice,
    _platform_stream_payload_to_openai_chunk,
    _strip_bearer_prefix,
    _to_openai_object,
)
from app.infrastructure.llm.modstore_response_normalize import normalize_market_chat_response
from app.infrastructure.modstore_transport import (
    MarketModelError,
    aiter_market_sse_data_payloads,
    safe_route_metadata,
)

ROUTE = {
    "provider": "xiaomi",
    "model": "mimo-v2.6-flash",
    "route_source": "platform_default",
    "key_source": "platform",
    "config_revision": "revision-2",
}


class TestModstoreAdapterHelpers:
    def test_strip_bearer_prefix(self) -> None:
        assert _strip_bearer_prefix("Bearer abc") == "abc"
        assert _strip_bearer_prefix("token") == "token"

    def test_to_openai_object_nested(self) -> None:
        obj = _to_openai_object({"a": 1, "b": [{"c": 2}]})
        assert obj.a == 1
        assert obj.b[0].c == 2

    def test_normalize_stream_choice_with_delta(self) -> None:
        choice = {"index": 0, "delta": {"content": "hi"}, "finish_reason": None}
        assert _normalize_stream_choice(choice) == choice

    def test_normalize_stream_choice_from_message(self) -> None:
        choice = {"index": 0, "message": {"content": "hello"}, "finish_reason": "stop"}
        out = _normalize_stream_choice(choice)
        assert out["delta"]["content"] == "hello"

    def test_platform_stream_done_returns_none(self) -> None:
        assert _platform_stream_payload_to_openai_chunk("[DONE]") is None

    def test_platform_stream_plain_text(self) -> None:
        out = _platform_stream_payload_to_openai_chunk("hello")
        assert out["choices"][0]["delta"]["content"] == "hello"

    def test_platform_stream_json_choices(self) -> None:
        payload = '{"choices":[{"message":{"content":"x"},"finish_reason":null}]}'
        out = _platform_stream_payload_to_openai_chunk(payload)
        assert out is not None
        assert out["choices"][0]["delta"]["content"] == "x"

    def test_platform_stream_error_raises(self) -> None:
        with pytest.raises(ValueError, match="模型服务请求失败"):
            _platform_stream_payload_to_openai_chunk('{"type":"error","message":"boom"}')

    def test_iter_market_sse_preserves_meta_and_surfaces_done_content(self) -> None:
        class _Resp:
            def iter_lines(self):
                return iter(
                    [
                        "event: meta",
                        'data: {"ok": true, "provider": "xiaomi"}',
                        "event: done",
                        'data: {"ok": true, "content": "最终回复"}',
                    ]
                )

        payloads = list(_iter_market_sse_data_payloads(_Resp()))
        assert json.loads(payloads[0]) == {"route_metadata": {"provider": "xiaomi"}}
        assert "最终回复" in payloads[1]

    def test_iter_market_sse_yields_delta(self) -> None:
        class _Resp:
            def iter_lines(self):
                return iter(
                    [
                        "event: delta",
                        'data: {"delta": "hello"}',
                        "event: done",
                        'data: {"ok": true, "content": "hello"}',
                    ]
                )

        payloads = list(_iter_market_sse_data_payloads(_Resp()))
        # 平台 done 恒带全文；已有内容 delta 时不再转发，否则 UI 重复（"2"→"22"）。
        assert payloads == ['{"delta": "hello"}']

    def test_iter_market_sse_surfaces_done_content_after_empty_delta(self) -> None:
        class _Resp:
            def iter_lines(self):
                return iter(
                    [
                        "event: delta",
                        'data: {"delta": ""}',
                        "event: done",
                        'data: {"ok": true, "content": "最终回复"}',
                    ]
                )

        payloads = list(_iter_market_sse_data_payloads(_Resp()))
        # 空 delta 不算内容，done 全文仍需兜底（部分供应商只在 done 放正文）。
        assert len(payloads) == 2
        assert payloads[0] == '{"delta": ""}'
        assert "最终回复" in payloads[1]

    def test_iter_market_sse_surfaces_processing_status(self) -> None:
        class _Resp:
            def iter_lines(self):
                return iter(
                    [
                        "event: status",
                        'data: {"state": "processing", "request_id": "llm_same"}',
                        "event: delta",
                        'data: {"delta": "一次"}',
                        "event: done",
                        'data: {"ok": true, "content": "一次"}',
                    ]
                )

        payloads = list(_iter_market_sse_data_payloads(_Resp()))
        assert json.loads(payloads[0]) == {"status": "processing", "request_id": "llm_same"}
        assert payloads[1] == '{"delta": "一次"}'

    def test_market_connect_timeout_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("XCAGI_MARKET_CONNECT_TIMEOUT", raising=False)
        assert _market_connect_timeout() == 20.0
        monkeypatch.setenv("XCAGI_MARKET_CONNECT_TIMEOUT", "8")
        assert _market_connect_timeout() == 8.0

    def test_iter_market_transport_plans_includes_fallback(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("XCAGI_MARKET_CONNECT_ATTEMPTS", "2")
        monkeypatch.setenv("XCAGI_MARKET_FALLBACK_PROXY", "http://127.0.0.1:7890")
        plans = list(_iter_market_transport_plans())
        assert plans == [
            (None, 1, 2),
            (None, 2, 2),
            ("http://127.0.0.1:7890", 1, 2),
            ("http://127.0.0.1:7890", 2, 2),
        ]
        assert _market_connect_attempts() == 2


@pytest.mark.parametrize("choices", [False, True])
def test_completion_metadata_uses_executed_route_and_omits_credentials(choices):
    raw = {
        **ROUTE,
        "content": "完成",
        "api_key": "fixture-secret",
        "api_key_masked": "fixture-mask",
        "base_url": "https://fixture.invalid",
    }
    if choices:
        raw["choices"] = [{"message": {"content": "完成"}}]
    result = normalize_market_chat_response(raw, "old-provider", "old-model")
    assert result["model"] == ROUTE["model"]
    assert result["route_metadata"] == ROUTE
    assert {key: result["_modstore_meta"][key] for key in ROUTE} == ROUTE
    assert "fixture-secret" not in json.dumps(result)
    assert "fixture-mask" not in json.dumps(result)
    assert "fixture.invalid" not in json.dumps(result)


@pytest.mark.parametrize("done_content", ["", "完成"])
@pytest.mark.asyncio
async def test_sync_async_stream_identity_survives_without_duplicate_content(done_content):
    # Metadata is additive; final full text must not replay an emitted delta.
    private = {**ROUTE, "api_key": "fixture-secret", "route_token": "fixture-token"}
    text = (
        f"event: meta\ndata: {json.dumps(private)}\n\n"
        'event: delta\ndata: {"delta":"完成"}\n\n'
        f"event: done\ndata: {json.dumps({**private, 'content': done_content})}\n\n"
    )
    response = httpx.Response(200, text=text)
    sync = list(_iter_market_sse_data_payloads(response))
    asynchronous = [
        data
        async for data in aiter_market_sse_data_payloads(
            httpx.Response(200, text=text),
            payload_has_content=lambda data: bool(json.loads(data).get("delta")),
        )
    ]
    assert sync == asynchronous
    chunks = [_platform_stream_payload_to_openai_chunk(data) for data in sync]
    assert chunks[0] == {"choices": [], "route_metadata": ROUTE}
    assert chunks[-1] == {"choices": [], "route_metadata": ROUTE}
    assert [c["choices"][0]["delta"]["content"] for c in chunks if c["choices"]] == ["完成"]
    assert all("fixture-secret" not in data and "fixture-token" not in data for data in sync)


def test_route_metadata_rejects_nested_objects_and_private_fields():
    assert safe_route_metadata({"route_metadata": {**ROUTE, "api_key": "private"}}) == ROUTE
    assert safe_route_metadata({"provider": {"api_key": "private"}, "config_revision": True}) == {}
    assert safe_route_metadata(None) == {}


@pytest.mark.parametrize("state", ["selected", "completed", "failed", "other", {"key": "private"}])
def test_route_state_is_whitelisted_without_inventing_success(state):
    metadata = safe_route_metadata({**ROUTE, "route_state": state})
    assert metadata == {
        **ROUTE,
        **(
            {"route_state": state}
            if isinstance(state, str) and state in {"selected", "completed", "failed"}
            else {}
        ),
    }
    result = normalize_market_chat_response({**ROUTE, "route_state": state}, "old", "old")
    assert result["route_metadata"] == metadata
    normalized = normalize_market_chat_response({"content": "legacy"}, "requested", "requested")
    assert normalized["route_metadata"] == {}


@pytest.mark.parametrize("terminal", ["completed", "failed"])
@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.asyncio
async def test_stream_route_state_moves_from_selected_to_observed_outcome(terminal, mode):
    selected = {**ROUTE, "route_state": "selected"}
    ended = {**ROUTE, "route_state": terminal}
    text = (
        f"event: meta\ndata: {json.dumps(selected)}\n\n"
        'event: delta\ndata: {"delta":"part"}\n\n'
        f"event: {'done' if terminal == 'completed' else 'error'}\ndata: "
        f"{json.dumps({**ended, 'content': 'part', 'status': 503, 'api_key': 'private'})}\n\n"
    )
    received = []

    async def collect():
        response = httpx.Response(200, text=text)
        if mode == "sync":
            for data in _iter_market_sse_data_payloads(response):
                received.append(_platform_stream_payload_to_openai_chunk(data))
        else:
            async for data in aiter_market_sse_data_payloads(
                response, payload_has_content=lambda data: bool(json.loads(data).get("delta"))
            ):
                received.append(_platform_stream_payload_to_openai_chunk(data))

    if terminal == "failed":
        with pytest.raises(MarketModelError) as error:
            await collect()
        assert error.value.route_metadata == ended
        assert "private" not in str(error.value)
    else:
        await collect()
        assert received[-1]["route_metadata"] == ended
    assert received[0]["route_metadata"] == selected
    assert [item["choices"][0]["delta"]["content"] for item in received if item["choices"]] == [
        "part"
    ]


def test_http_and_openai_errors_only_preserve_safe_failed_route():
    detail = {**ROUTE, "route_state": "selected", "api_key_masked": "private-mask"}
    error = MarketModelError({"status": 503, "detail": detail})
    assert error.route_metadata == {**ROUTE, "route_state": "failed"}
    with pytest.raises(MarketModelError) as chunk_error:
        _platform_stream_payload_to_openai_chunk(json.dumps({"type": "error", **detail}))
    assert chunk_error.value.route_metadata == error.route_metadata
    assert MarketModelError({"status": 503}).route_metadata == {}


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.asyncio
async def test_stream_processing_status_arrives_before_next_body_read(asynchronous):
    from app.application.market_llm.streaming import _acompletion_payloads, _completion_payloads

    delivered = False

    class Response:
        def iter_lines(self):
            yield "event: status"
            yield 'data: {"state":"processing"}'
            assert delivered, "processing heartbeat was buffered until the next network read"
            yield ""
            yield "event: delta"
            yield 'data: {"delta":"reply"}'

        async def aiter_lines(self):
            for line in self.iter_lines():
                yield line

    if asynchronous:
        source = _acompletion_payloads(
            Response(),
            lambda response: aiter_market_sse_data_payloads(
                response, payload_has_content=lambda _: True
            ),
        )
        first = await anext(source)
    else:
        source = _completion_payloads(Response(), _iter_market_sse_data_payloads)
        first = next(source)
    assert json.loads(first) == {"status": "processing"}
    delivered = True
    remaining = [chunk async for chunk in source] if asynchronous else list(source)
    assert remaining == ['{"delta":"reply"}']
