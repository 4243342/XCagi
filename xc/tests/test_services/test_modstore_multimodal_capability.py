from __future__ import annotations

import json

import httpx
import pytest

from app.domain.shared_services.conversation import modstore_adapter
from app.domain.shared_services.conversation.modstore_adapter import _catalog_model_vision_support


def test_catalog_marks_regular_llm_as_text_only() -> None:
    catalog = {
        "providers": [
            {
                "provider": "xiaomi",
                "models_detailed": [
                    {
                        "id": "mimo-v2.5-pro",
                        "category": "llm",
                        "capability": {"effective_category": "llm"},
                    }
                ],
            }
        ]
    }
    assert _catalog_model_vision_support(catalog, "xiaomi", "mimo-v2.5-pro") is False


def test_catalog_allows_vlm_and_known_vision_name() -> None:
    catalog = {
        "providers": [
            {
                "provider": "openai",
                "models_detailed": [{"id": "visual-model", "category": "vlm"}],
            }
        ]
    }
    assert _catalog_model_vision_support(catalog, "openai", "visual-model") is True
    assert _catalog_model_vision_support({}, "openai", "gpt-4o") is True


@pytest.mark.parametrize("vision_ack", [True, False])
def test_desktop_sends_native_image_only_after_account_vision_route(monkeypatch, vision_ack):
    requests = []
    adapter = modstore_adapter.ModstorePlatformAdapter(
        platform_url="https://example.test",
        auth_token="account-token",
    )
    adapter._use_account_default = True
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}
    messages = [{"role": "user", "content": [image]}]

    def respond(request):
        requests.append(request)
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "provider": "openai",
                    "model": "vision-model",
                    "route_token": "pinned-token",
                    "operation": "vision" if vision_ack else "chat",
                },
            )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text='data: {"content":"native image"}\n\ndata: [DONE]\n\n',
        )

    monkeypatch.setattr(
        modstore_adapter,
        "_httpx_sync_client",
        lambda **kwargs: httpx.Client(
            transport=httpx.MockTransport(respond),
            **kwargs,
        ),
    )
    if not vision_ack:
        with pytest.raises(ValueError):
            adapter.chat_completion_sync(messages)
        assert len(requests) == 1
        return
    result = adapter.chat_completion_sync(messages)
    assert result["choices"][0]["message"]["content"] == "native image"
    assert requests[0].url.params["operation"] == "vision"
    assert requests[1].url.path == "/api/llm/chat/stream"
    data = json.loads(requests[1].content)
    assert data["messages"] == messages
    assert data["model"] == "vision-model"
    assert data["route_token"] == "pinned-token"
    assert data["allow_failover"] is False


def test_vision_route_falls_back_when_platform_reports_upstream_failure(monkeypatch):
    from app.domain.shared_services.conversation import modstore_adapter as adapter_module

    adapter = adapter_module.ModstorePlatformAdapter(
        platform_url="https://vision-fallback.test", auth_token="vision-account"
    )
    adapter._use_account_default = True
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}
    messages = [{"role": "user", "content": [image]}]
    requests = []

    def respond(request):
        requests.append(request)
        if request.method == "GET" and request.url.path == "/api/llm/resolve-chat-default":
            if request.url.params.get("model") == "xcmax-vision":
                return httpx.Response(
                    200,
                    json={
                        "provider": "litellm",
                        "model": "xcmax-vision",
                        "route_token": "vision-token",
                        "key_source": "platform",
                        "operation": "vision",
                    },
                )
            return httpx.Response(
                200,
                json={
                    "provider": "litellm",
                    "model": "xcmax-doubao-code",
                    "route_token": "broken-token",
                    "key_source": "platform",
                    "operation": "vision",
                },
            )
        if request.method == "GET" and request.url.path == "/api/llm/catalog":
            return httpx.Response(
                200,
                json={
                    "providers": [
                        {
                            "provider": "litellm",
                            "models_detailed": [
                                {"id": "xcmax-doubao-code", "category": "vlm"},
                                {"id": "xcmax-vision", "category": "vlm"},
                            ],
                        }
                    ]
                },
            )
        if request.method == "POST" and request.url.path == "/api/llm/chat/stream":
            payload = json.loads(request.content)
            if payload["model"] == "xcmax-doubao-code":
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    text=(
                        'event: meta\ndata: {"ok":true,"provider":"litellm","model":"xcmax-doubao-code","route_state":"selected"}\n\n'
                        'event: error\ndata: {"ok":false,"message":"模型供应商请求失败，请检查密钥、模型、额度或服务状态",'
                        '"error":"模型供应商请求失败，请检查密钥、模型、额度或服务状态","provider":"litellm",'
                        '"model":"xcmax-doubao-code","route_state":"failed","status":403}\n\n'
                    ),
                )
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                text='data: {"content":"备用视觉回答"}\n\ndata: [DONE]\n\n',
            )
        raise AssertionError(f"unexpected request {request.method} {request.url}")

    monkeypatch.setattr(
        adapter_module,
        "_httpx_sync_client",
        lambda **kwargs: httpx.Client(transport=httpx.MockTransport(respond), **kwargs),
    )
    result = adapter.chat_completion_sync(messages)
    assert result["choices"][0]["message"]["content"] == "备用视觉回答"
    posts = [request for request in requests if request.method == "POST"]
    assert [json.loads(request.content)["model"] for request in posts] == [
        "xcmax-doubao-code",
        "xcmax-vision",
    ]
    assert json.loads(posts[1].content)["route_token"] == "vision-token"
    assert json.loads(posts[1].content)["allow_failover"] is False


def test_vision_permission_denial_does_not_change_route(monkeypatch):
    from app.domain.shared_services.conversation import modstore_adapter as adapter_module

    adapter = adapter_module.ModstorePlatformAdapter(
        platform_url="https://vision-denied.test", auth_token="vision-account"
    )
    adapter._use_account_default = True
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}
    messages = [{"role": "user", "content": [image]}]
    requests = []

    def respond(request):
        requests.append(request)
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "provider": "litellm",
                    "model": "xcmax-doubao-code",
                    "route_token": "denied-token",
                    "key_source": "platform",
                    "operation": "vision",
                },
            )
        return httpx.Response(403, json={"detail": {"code": "MODEL_ACCESS_DENIED"}})

    monkeypatch.setattr(
        adapter_module,
        "_httpx_sync_client",
        lambda **kwargs: httpx.Client(transport=httpx.MockTransport(respond), **kwargs),
    )
    with pytest.raises(ValueError):
        adapter.chat_completion_sync(messages)
    posts = [request for request in requests if request.method == "POST"]
    assert len(posts) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [402, 429])
async def test_confirmed_image_rejection_keeps_its_definitive_status(monkeypatch, status):
    from fastapi import HTTPException

    adapter = modstore_adapter.ModstorePlatformAdapter(
        platform_url="https://example.test", auth_token="account-token"
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"ok": False, "status": status})
        )
    ) as client:

        async def get_client():
            return client

        monkeypatch.setattr(adapter, "_get_client", get_client)
        with pytest.raises(HTTPException) as exc:
            await adapter.generate_image({"prompt": "test", "client_request_id": "image-test-key"})
        assert exc.value.status_code == status
