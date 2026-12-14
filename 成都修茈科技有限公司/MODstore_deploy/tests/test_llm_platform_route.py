"""Platform-required routes preserve account choices and bind actual billed dispatch."""

import json
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from modstore_server import llm_key_resolver as keys
from modstore_server.llm_crypto import encrypt_secret
from tests.platform_model_support import (
    BASE,
    KEY,
    NEXT_KEY,
)
from tests.platform_model_support import database as database
from tests.platform_model_support import isolated as isolated
from tests.platform_model_support import (
    save,
)
from tests.platform_model_support import upstream as upstream


@pytest.fixture(autouse=True)
def loaded_model_registry(isolated):
    from modstore_server.llm_litellm_router import _load_litellm

    # Load SDK client subclasses before upstream replaces httpx.AsyncClient.
    _load_litellm()


@pytest.fixture
def chat_client(database):
    from modstore_server import llm_api

    app = FastAPI()
    app.include_router(llm_api.router)
    app.dependency_overrides[llm_api.get_db] = lambda: database
    app.dependency_overrides[llm_api._get_current_user] = lambda: SimpleNamespace(id=1)
    with TestClient(app) as client:
        yield client


@pytest.mark.parametrize("mode", ["explicit", "byok"])
def test_platform_only_http_route_dispatches_bound_platform_key_without_changing_account(
    database, chat_client, upstream, monkeypatch, mode
):
    from modstore_server import llm_billed_chat, llm_billed_once
    from modstore_server.llm_billing_values import WalletHold
    from modstore_server.models import User, UserLlmCredential

    base = "https://token-plan-cn.xiaomimimo.com/v1"
    save("xiaomi", base_url=base, model="mimo-v2.6-flash")
    user = database.get(User, 1)
    user.default_llm_json = json.dumps(
        {"mode": mode, "provider": "xiaomi", "model": "mimo-v2.6-pro"}
    )
    credential = UserLlmCredential(
        user_id=1,
        provider="xiaomi",
        api_key_encrypted=encrypt_secret("synthetic-personal-key"),
        base_url_encrypted=encrypt_secret("https://personal.example.invalid/v1"),
    )
    database.add(credential)
    database.commit()
    before = (
        user.default_llm_json,
        credential.api_key_encrypted,
        credential.base_url_encrypted,
    )
    personal = chat_client.get("/api/llm/resolve-chat-default").json()
    assert personal["key_source"] == "user_override" and personal["model"] == "mimo-v2.6-pro"
    monkeypatch.setattr(keys, "resolve_credentials", Mock(side_effect=AssertionError("BYOK read")))
    response = chat_client.get("/api/llm/resolve-chat-default", params={"platform_only": "true"})
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    route = response.json()
    assert route["key_source"] == "platform" and route["model"] == "mimo-v2.6-flash"
    assert route["recipient"]["id"] == "xiaomi-mimo-cn"
    assert route["route_token"] and route["config_revision"]
    save(
        "xiaomi",
        base_url=BASE,
        model="mimo-v2.6-pro",
        api_key=NEXT_KEY,
        expected_revision=route["config_revision"],
    )
    wallet = SimpleNamespace(
        preauthorize=AsyncMock(return_value=WalletHold("synthetic-hold", Decimal(".01"), True)),
        settle=AsyncMock(),
        release=AsyncMock(),
    )
    monkeypatch.setattr(llm_billed_once, "JavaWalletClient", lambda **kwargs: wallet)
    monkeypatch.setattr(llm_billed_once, "enforce_risk_limits", Mock())
    monkeypatch.setattr(llm_billed_once, "estimate_preauthorization", lambda *args: Decimal(".01"))
    monkeypatch.setattr(llm_billed_once, "calculate_charge", lambda *args: Decimal(".01"))
    monkeypatch.setattr(
        llm_billed_once,
        "usage_from_response",
        lambda *args: SimpleNamespace(total_tokens=2),
    )
    monkeypatch.setattr(llm_billed_once, "save_success_log", lambda *args, **kwargs: 11)
    for module in (llm_billed_chat, llm_billed_once):
        monkeypatch.setattr(
            module,
            "resolve_chat_route_snapshot",
            Mock(side_effect=AssertionError("route re-read")),
        )
    result = chat_client.post(
        "/api/llm/chat",
        json={**route, "messages": [{"role": "user", "content": "synthetic"}]},
    )
    assert result.status_code == 200
    receipt = result.json()
    assert receipt["key_source"] == "platform" and receipt["billed"] is True
    assert receipt["config_revision"] == route["config_revision"]
    wallet.preauthorize.assert_awaited_once()
    wallet.settle.assert_awaited_once()
    assert len(upstream["requests"]) == 1
    request = upstream["requests"][0]
    assert request.headers["api-key"] == KEY
    assert request.headers["host"] == "token-plan-cn.xiaomimimo.com"
    assert json.loads(request.content)["model"] == route["model"]
    assert KEY not in response.text + result.text
    database.refresh(user)
    database.refresh(credential)
    assert (
        user.default_llm_json,
        credential.api_key_encrypted,
        credential.base_url_encrypted,
    ) == before


@pytest.mark.parametrize(
    "selection",
    [
        {"provider": "xiaomi"},
        {"model": "mimo-v2.6-flash"},
        {"provider": "xiaomi", "model": "mimo-v2.6-flash"},
    ],
)
def test_platform_only_rejects_explicit_selection(chat_client, selection):
    response = chat_client.get(
        "/api/llm/resolve-chat-default", params={"platform_only": "true", **selection}
    )
    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "PLATFORM_ROUTE_CONFLICT"


@pytest.mark.parametrize(
    "mode,provider,model,code",
    [
        ("explicit", "xiaomi", "mimo-v2.5-asr", "INVALID_CHAT_PREFERENCE"),
        ("explicit", "xiaomi", "gpt-image-1", "INVALID_CHAT_PREFERENCE"),
        ("byok", "xiaomi", "mimo-v2.6-flash", "NO_BYOK_CHAT_MODEL"),
        ("byok", "xiaomi", "gpt-image-1", "NO_BYOK_CHAT_MODEL"),
        ("byok", "retired-provider", "old-model", "INVALID_CHAT_PREFERENCE"),
    ],
)
@pytest.mark.parametrize("endpoint", ["resolve-chat-default", "chat", "chat/stream"])
def test_saved_invalid_route_blocks_http_billing_until_explicit_recovery(
    database, chat_client, monkeypatch, mode, provider, model, code, endpoint
):
    from modstore_server import llm_api
    from modstore_server.models import User

    save("xiaomi", base_url=BASE, model="mimo-v2.6-flash")
    user = database.get(User, 1)
    before = json.dumps({"mode": mode, "provider": provider, "model": model})
    user.default_llm_json = before
    database.commit()
    billed = [
        AsyncMock(side_effect=AssertionError("invalid route reached billing")) for _ in range(2)
    ]
    monkeypatch.setattr(llm_api, "run_billed_llm_chat", billed[0])
    monkeypatch.setattr(llm_api, "stream_billed_llm_chat", billed[1])
    response = (
        chat_client.get(f"/api/llm/{endpoint}")
        if endpoint == "resolve-chat-default"
        else chat_client.post(
            f"/api/llm/{endpoint}",
            json={"model": "auto", "messages": [{"role": "user", "content": "synthetic"}]},
        )
    )
    assert response.status_code == 400
    assert response.json()["detail"]["code"] == code
    assert "route_token" not in response.text
    database.refresh(user)
    assert user.default_llm_json == before
    recovery = chat_client.put("/api/llm/preferences", json={"mode": "platform"})
    assert recovery.status_code == 200
    restored = chat_client.get("/api/llm/resolve-chat-default")
    assert restored.status_code == 200
    route = restored.json()
    assert route["model"] == "mimo-v2.6-flash" and route["key_source"] == "platform"
    assert route["route_token"]
    for entry in billed:
        entry.assert_not_called()


def test_chat_default_openapi_exposes_optional_platform_only(chat_client):
    operation = chat_client.app.openapi()["paths"]["/api/llm/resolve-chat-default"]["get"]
    query = {p["name"]: p for p in operation["parameters"] if p["in"] == "query"}
    assert set(query) == {"provider", "model", "platform_only", "operation", "runtime"}
    assert query["operation"]["schema"]["default"] == "chat"
    assert query["runtime"]["required"] is False
    assert query["runtime"]["schema"] == {
        "type": "string",
        "pattern": "^(|codex)$",
        "default": "",
        "title": "Runtime",
    }
    assert query["platform_only"]["required"] is False
    assert query["platform_only"]["schema"] == {
        "type": "boolean",
        "default": False,
        "title": "Platform Only",
    }


@pytest.mark.asyncio
async def test_platform_only_without_platform_never_falls_back_to_owned_key(database):
    from modstore_server import llm_api
    from modstore_server.models import User, UserLlmCredential

    user = database.get(User, 1)
    before = json.dumps({"mode": "byok", "provider": "xiaomi", "model": "mimo-v2.6-flash"})
    user.default_llm_json = before
    database.add(
        UserLlmCredential(
            user_id=1,
            provider="xiaomi",
            api_key_encrypted=encrypt_secret("synthetic-personal-key"),
        )
    )
    database.commit()
    assert (await llm_api.resolve_default_llm_route(database, 1))["key_source"] == "user_override"
    with pytest.raises(HTTPException) as error:
        await llm_api.resolve_default_llm_route(database, 1, platform_only=True)
    assert error.value.status_code == 400
    assert error.value.detail["code"] == "NO_PLATFORM_CHAT_MODEL"
    database.refresh(user)
    assert user.default_llm_json == before


@pytest.mark.asyncio
@pytest.mark.parametrize("platform_only", [False, True])
async def test_empty_gateway_does_not_fall_back_to_legacy_platform(
    database, monkeypatch, platform_only
):
    from modstore_server import llm_api, llm_catalog

    save("openai", model="legacy-chat")
    monkeypatch.setenv("LITELLM_MASTER_KEY", "synthetic-gateway-key")
    catalog = AsyncMock(return_value={"models": ["legacy-chat"], "runtime_models": []})
    monkeypatch.setattr(llm_catalog, "get_models_for_credentials", catalog)

    with pytest.raises(HTTPException) as error:
        await llm_api.resolve_default_llm_route(database, 1, platform_only=platform_only)

    assert error.value.detail["code"] == "NO_PLATFORM_CHAT_MODEL"
    assert "统一网关" in error.value.detail["message"]
    assert [call.args[1] for call in catalog.await_args_list] == ["litellm"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "runtime_models",
    [None, ["text-embedding-3-small", "xcmax-kimi-code"], []],
    ids=["legacy-platform", "gateway-priority", "empty-gateway"],
)
async def test_xiaoc_cognition_uses_canonical_platform_route(database, monkeypatch, runtime_models):
    from modstore_server import llm_catalog, strategic_portfolio_usage, xiaoc_life_runtime

    save("openai", model="gpt-4o-mini")
    if runtime_models is not None:
        monkeypatch.setenv("LITELLM_MASTER_KEY", "synthetic-gateway-key")
    catalog = AsyncMock(
        return_value={
            "models": ["text-embedding-3-small", "xcmax-kimi-code"],
            "runtime_models": runtime_models,
        }
    )
    monkeypatch.setattr(llm_catalog, "get_models_for_credentials", catalog)
    monkeypatch.setattr(keys, "resolve_credentials", Mock(side_effect=AssertionError("BYOK read")))
    admission = AsyncMock(return_value=None)
    monkeypatch.setattr(strategic_portfolio_usage, "planning_admission", admission)
    ports = xiaoc_life_runtime.CyclePorts({"owner_user_id": 1, "domain": "enterprise", "state": {}})
    monkeypatch.setattr(ports, "active", lambda: None)
    blocked = (
        "platform_model_not_configured"
        if runtime_models == []
        else "platform_quota_unknown_or_exhausted"
    )
    with pytest.raises(xiaoc_life_runtime.LifeBlocked, match=blocked):
        await ports.decide({})

    if runtime_models == []:
        admission.assert_not_awaited()
    else:
        expected = (
            ("openai", "gpt-4o-mini") if runtime_models is None else ("litellm", "xcmax-kimi-code")
        )
        admission.assert_awaited_once_with(*expected, owner_user_id=1, diagnostics={})
    assert [call.args[1] for call in catalog.await_args_list] == (
        [] if runtime_models is None else ["litellm"]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime_models", [["text-embedding-3-small", "xcmax-kimi-code"], []])
async def test_scaffold_uses_gateway_chat_catalog_and_preserves_empty_runtime_catalog(
    database, monkeypatch, runtime_models
):
    from modstore_server import llm_catalog, mod_scaffold_runner

    save("xiaomi", model="mimo-v2.6-flash")
    monkeypatch.setenv("LITELLM_MASTER_KEY", "synthetic-gateway-key")
    catalog = AsyncMock(
        return_value={
            "models": ["text-embedding-3-small", "xcmax-kimi-code"],
            "runtime_models": runtime_models,
        }
    )
    monkeypatch.setattr(llm_catalog, "get_models_for_credentials", catalog)
    provider, model, error = await mod_scaffold_runner.resolve_llm_provider_model_auto(
        database, SimpleNamespace(id=1), None, None
    )

    if runtime_models:
        assert (provider, model, error) == ("litellm", "xcmax-kimi-code", None)
    else:
        assert provider is None and model is None and "统一网关" in error
    assert [call.args[1] for call in catalog.await_args_list] == ["litellm"]


@pytest.mark.asyncio
async def test_scaffold_preserves_explicit_byok_when_gateway_is_configured(database, monkeypatch):
    from modstore_server import llm_catalog, mod_scaffold_runner
    from modstore_server.models import User, UserLlmCredential

    monkeypatch.setenv("LITELLM_MASTER_KEY", "synthetic-gateway-key")
    user = database.get(User, 1)
    user.default_llm_json = json.dumps(
        {"mode": "byok", "provider": "xiaomi", "model": "mimo-v2.6-flash"}
    )
    database.add(
        UserLlmCredential(
            user_id=1,
            provider="xiaomi",
            api_key_encrypted=encrypt_secret("synthetic-personal-key"),
        )
    )
    database.commit()
    catalog = AsyncMock(side_effect=AssertionError("explicit BYOK must not query gateway"))
    monkeypatch.setattr(llm_catalog, "get_models_for_credentials", catalog)

    assert await mod_scaffold_runner.resolve_llm_provider_model_auto(
        database, user, None, None
    ) == ("xiaomi", "mimo-v2.6-flash", None)
    catalog.assert_not_awaited()
