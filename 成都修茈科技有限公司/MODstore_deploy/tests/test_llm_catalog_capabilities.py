from __future__ import annotations

import pytest

from modstore_server import llm_catalog, llm_catalog_merged
from modstore_server.infrastructure import http_clients
from modstore_server.llm_gateway_contract import codex_route_contract


class _Response:
    status_code = 200

    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


class _Client:
    def __init__(self, payload):
        self.payload = payload
        self.calls = []

    async def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        payload = self.payload(url, kwargs) if callable(self.payload) else self.payload
        return _Response(payload)


@pytest.mark.asyncio
async def test_openrouter_requests_all_output_modalities_and_keeps_metadata(
    monkeypatch,
):
    def payload(url, _kwargs):
        if url.endswith("/videos/models"):
            return {"data": [{"id": "vendor/video-model", "name": "Video Model"}]}
        return {
            "data": [
                {
                    "id": "vendor/audio-model",
                    "architecture": {
                        "input_modalities": ["text"],
                        "output_modalities": ["audio"],
                    },
                    "supported_voices": ["voice-a"],
                }
            ]
        }

    client = _Client(payload)
    monkeypatch.setattr(http_clients, "get_external_client", lambda: client)

    records, error = await llm_catalog._fetch_openai_compatible_records(
        "https://openrouter.ai/api/v1",
        "secret",
        provider="openrouter",
    )

    assert error is None
    records_by_id = {row["id"]: row for row in records}
    assert records_by_id["vendor/audio-model"]["architecture"]["output_modalities"] == ["audio"]
    assert records_by_id["vendor/video-model"]["architecture"]["output_modalities"] == ["video"]
    assert client.calls[0][1]["params"] == {"output_modalities": "all"}
    assert client.calls[1][0].endswith("/videos/models")


@pytest.mark.asyncio
@pytest.mark.parametrize("models_fails", [False, True])
async def test_litellm_keeps_last_verified_codex_capabilities_when_discovery_degrades(
    monkeypatch, tmp_path, models_fails
):
    import httpx

    from modstore_server import platform_model_config

    monkeypatch.setenv("MODSTORE_LLM_MASTER_KEY", "test-only-hmac-secret")
    monkeypatch.setenv("MODSTORE_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setattr(llm_catalog, "_cache", {})
    monkeypatch.setattr(llm_catalog, "_last_force_refresh", {})
    monkeypatch.setattr(platform_model_config, "configured_model", lambda *args: None)
    monkeypatch.setattr(llm_catalog, "_merge_fallback", lambda provider, ids: sorted(set(ids)))
    verified = {
        "source": "litellm_model_info",
        "upstream_vendor": "minimax",
        "response_model": "MiniMax-M2.7",
        "context_window": 204800,
        "max_output_tokens": 131072,
        "resolved_model": "anthropic/MiniMax-M2.7",
    }
    deployment = {
        "model_name": "gateway-code",
        "model_info": {
            "upstream_vendor": "minimax",
            "response_model": "MiniMax-M2.7",
            "context_window": 204800,
            "max_output_tokens": 131072,
        },
        "litellm_params": {"model": "anthropic/MiniMax-M2.7"},
    }
    good = {
        "data": [{"id": "gateway-code"}, {"id": "asset-a", "type": "embedding"}],
    }

    class DiscoveryClient:
        def __init__(self, phase):
            self.phase = phase

        async def get(self, url, **kwargs):
            if url.endswith("/models"):
                if self.phase == "degraded" and models_fails:
                    raise httpx.ReadTimeout("temporary", request=httpx.Request("GET", url))
                return _Response(good)
            if self.phase == "degraded":
                raise httpx.ReadTimeout("temporary", request=httpx.Request("GET", url))
            if self.phase == "removed":
                return _Response({"data": []})
            return _Response({"data": [deployment]})

    monkeypatch.setattr(llm_catalog_merged, "_catalog_client", lambda key: DiscoveryClient("good"))
    first = await llm_catalog.get_models_for_credentials(
        0, "litellm", api_key="platform-secret", base_url="http://127.0.0.1:14000/v1"
    )
    row = next(item for item in first["models_detailed"] if item["id"] == "gateway-code")
    assert row["model_capabilities"] == verified
    assert codex_route_contract("litellm", "gateway-code", row["model_capabilities"])

    monkeypatch.setattr(
        llm_catalog_merged, "_catalog_client", lambda key: DiscoveryClient("degraded")
    )
    second = await llm_catalog.get_models_for_credentials(
        0,
        "litellm",
        api_key="platform-secret",
        base_url="http://127.0.0.1:14000/v1",
        force_refresh=True,
    )
    row = next(item for item in second["models_detailed"] if item["id"] == "gateway-code")
    assert row["model_capabilities"] == verified
    assert codex_route_contract("litellm", "gateway-code", row["model_capabilities"])
    embedding = next(item for item in second["models_detailed"] if item["id"] == "asset-a")
    assert embedding["category"] == "embedding"
    assert embedding["runtime_selectable"] is False
    assert "asset-a" not in second["runtime_models"]

    # A successful metadata response which removes the deployment must not
    # be overridden by the old snapshot, including during the next outage.
    monkeypatch.setattr(
        llm_catalog_merged, "_catalog_client", lambda key: DiscoveryClient("removed")
    )
    removed = await llm_catalog.get_models_for_credentials(
        17, "litellm", api_key="platform-secret", base_url="http://127.0.0.1:14000/v1"
    )
    removed_row = next(item for item in removed["models_detailed"] if item["id"] == "gateway-code")
    assert (removed_row.get("model_capabilities") or {}).get("source") != "litellm_model_info"

    monkeypatch.setattr(
        llm_catalog_merged, "_catalog_client", lambda key: DiscoveryClient("degraded")
    )
    later = await llm_catalog.get_models_for_credentials(
        18, "litellm", api_key="platform-secret", base_url="http://127.0.0.1:14000/v1"
    )
    later_row = next(item for item in later["models_detailed"] if item["id"] == "gateway-code")
    assert (later_row.get("model_capabilities") or {}).get("source") != "litellm_model_info"
    assert "asset-a" not in later["runtime_models"]


@pytest.mark.asyncio
async def test_litellm_snapshot_membership_is_credential_scoped(monkeypatch, tmp_path):
    import httpx

    from modstore_server import platform_model_config

    monkeypatch.setenv("MODSTORE_LLM_MASTER_KEY", "test-only-hmac-secret")
    monkeypatch.setenv("MODSTORE_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setattr(llm_catalog, "_cache", {})
    monkeypatch.setattr(llm_catalog, "_last_force_refresh", {})
    monkeypatch.setattr(platform_model_config, "configured_model", lambda *args: None)
    monkeypatch.setattr(llm_catalog, "_merge_fallback", lambda provider, ids: sorted(set(ids)))
    capabilities = {
        "source": "litellm_model_info",
        "upstream_vendor": "deepseek",
        "response_model": "deepseek-chat",
        "context_window": 131072,
        "max_output_tokens": 8192,
        "resolved_model": "deepseek/deepseek-chat",
    }
    llm_catalog_merged._persist_verified_capabilities(
        "litellm",
        "https://gateway.example/v1",
        [{"id": "private-alias", "model_capabilities": capabilities}],
        api_key="credential-a",
        visible_model_ids=["private-alias"],
    )

    class UnavailableClient:
        async def get(self, url, **kwargs):
            raise httpx.ReadTimeout("temporary", request=httpx.Request("GET", url))

    monkeypatch.setattr(llm_catalog_merged, "_catalog_client", lambda api_key: UnavailableClient())
    other = await llm_catalog.get_models_for_credentials(
        2,
        "litellm",
        api_key="credential-b",
        base_url="https://gateway.example/v1",
        force_refresh=True,
    )
    assert other["models"] == []
    assert "private-alias" not in other["runtime_models"]

    same = await llm_catalog.get_models_for_credentials(
        1,
        "litellm",
        api_key="credential-a",
        base_url="https://gateway.example/v1",
        force_refresh=True,
    )
    assert same["models"] == ["private-alias"]


@pytest.mark.asyncio
async def test_litellm_authoritative_empty_catalog_clears_snapshot_membership(
    monkeypatch, tmp_path
):
    import httpx

    from modstore_server import platform_model_config

    monkeypatch.setenv("MODSTORE_LLM_MASTER_KEY", "test-only-hmac-secret")
    monkeypatch.setenv("MODSTORE_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setattr(llm_catalog, "_cache", {})
    monkeypatch.setattr(llm_catalog, "_last_force_refresh", {})
    monkeypatch.setattr(platform_model_config, "configured_model", lambda *args: None)
    monkeypatch.setattr(llm_catalog, "_merge_fallback", lambda provider, ids: sorted(set(ids)))
    llm_catalog_merged._persist_verified_capabilities(
        "litellm",
        "https://gateway.example/v1",
        [],
        api_key="credential-a",
        visible_model_ids=["removed-alias"],
    )

    class Response:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {"data": []}

    class EmptyClient:
        async def get(self, url, **kwargs):
            return Response()

    monkeypatch.setattr(llm_catalog_merged, "_catalog_client", lambda api_key: EmptyClient())
    empty = await llm_catalog.get_models_for_credentials(
        1,
        "litellm",
        api_key="credential-a",
        base_url="https://gateway.example/v1",
        force_refresh=True,
    )
    assert empty["error"] == "empty model list" and empty["models"] == []

    class TimeoutClient:
        async def get(self, url, **kwargs):
            raise httpx.ReadTimeout("temporary", request=httpx.Request("GET", url))

    monkeypatch.setattr(llm_catalog_merged, "_catalog_client", lambda api_key: TimeoutClient())
    degraded = await llm_catalog.get_models_for_credentials(
        1,
        "litellm",
        api_key="credential-a",
        base_url="https://gateway.example/v1",
        force_refresh=True,
    )
    assert degraded["models"] == [] and "removed-alias" not in degraded["runtime_models"]


@pytest.mark.asyncio
async def test_litellm_auth_rejection_never_uses_snapshot_membership(monkeypatch, tmp_path):
    from modstore_server import platform_model_config

    monkeypatch.setenv("MODSTORE_LLM_MASTER_KEY", "test-only-hmac-secret")
    monkeypatch.setenv("MODSTORE_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setattr(llm_catalog, "_cache", {})
    monkeypatch.setattr(llm_catalog, "_last_force_refresh", {})
    monkeypatch.setattr(platform_model_config, "configured_model", lambda *args: None)
    monkeypatch.setattr(llm_catalog, "_merge_fallback", lambda provider, ids: sorted(set(ids)))
    llm_catalog_merged._persist_verified_capabilities(
        "litellm",
        "https://gateway.example/v1",
        [],
        api_key="revoked-key",
        visible_model_ids=["private-alias"],
    )

    class Forbidden:
        status_code = 403

        def raise_for_status(self):
            import httpx

            request = httpx.Request("GET", "https://gateway.example/v1/models")
            httpx.Response(403, request=request).raise_for_status()

    class DeniedClient:
        async def get(self, url, **kwargs):
            return Forbidden()

    monkeypatch.setattr(llm_catalog_merged, "_catalog_client", lambda api_key: DeniedClient())
    result = await llm_catalog.get_models_for_credentials(
        1,
        "litellm",
        api_key="revoked-key",
        base_url="https://gateway.example/v1",
        force_refresh=True,
    )
    assert result["models"] == []
    assert "403" in result["error"]


@pytest.mark.asyncio
async def test_google_keeps_supported_generation_methods_and_embedding_models(
    monkeypatch,
):
    client = _Client(
        {
            "models": [
                {
                    "name": "models/text-embedding-future",
                    "displayName": "Future Embedding",
                    "supportedGenerationMethods": ["embedContent"],
                    "inputTokenLimit": 2048,
                }
            ]
        }
    )
    monkeypatch.setattr(http_clients, "get_external_client", lambda: client)

    records, error = await llm_catalog._fetch_google_records("secret")

    assert error is None
    assert records[0]["id"] == "text-embedding-future"
    assert records[0]["supportedGenerationMethods"] == ["embedContent"]


def test_detailed_catalog_prefers_remote_metadata_over_fallback():
    rows = llm_catalog._models_detailed(
        "dashscope",
        ["qwen-max"],
        [
            {
                "id": "qwen-max",
                "type": "chat",
                "display_name": "Qwen Max Dynamic",
                "context_length": 131072,
            }
        ],
    )

    assert rows[0]["display_name"] == "Qwen Max Dynamic"
    assert rows[0]["provider_metadata"]["context_window"] == 131072
    assert rows[0]["capability_source"] == "provider_metadata"
    assert rows[0]["runtime_selectable"] is True


def test_together_top_level_array_response_is_supported():
    items = llm_catalog._openai_style_items(
        [{"id": "vendor/chat", "type": "chat", "display_name": "Vendor Chat"}]
    )

    assert items == [{"id": "vendor/chat", "type": "chat", "display_name": "Vendor Chat"}]


@pytest.mark.asyncio
async def test_siliconflow_type_filters_become_declared_capabilities(monkeypatch):
    def payload(_url, kwargs):
        model_type = (kwargs.get("params") or {}).get("type")
        if not model_type:
            return {"data": []}
        return {"data": [{"id": f"vendor/{model_type}-model"}]}

    client = _Client(payload)
    monkeypatch.setattr(http_clients, "get_external_client", lambda: client)

    records, error = await llm_catalog._fetch_openai_compatible_records(
        "https://api.siliconflow.cn/v1",
        "secret",
        provider="siliconflow",
    )

    assert error is None
    assert {row["type"] for row in records} == {"text", "image", "audio", "video"}
    detailed = llm_catalog._models_detailed("siliconflow", [row["id"] for row in records], records)
    by_category = {row["category"]: row for row in detailed}
    assert by_category["image"]["capability_source"] == "provider_metadata"
    assert by_category["video"]["runtime_selectable"] is False


def test_runtime_model_list_excludes_media_models():
    detailed = llm_catalog._models_detailed("openai", ["gpt-4o", "gpt-4o-mini-tts", "sora-2"])

    assert llm_catalog._runtime_model_ids(detailed) == ["gpt-4o"]


@pytest.mark.asyncio
async def test_gateway_alias_limits_use_all_visible_deployments_and_hide_credentials(monkeypatch):
    import json

    from modstore_server import llm_litellm_router

    monkeypatch.setattr(llm_litellm_router, "model_limits", lambda *_: {})

    def deployment(alias, input_limit, model="openai/endpoint-code"):
        return {
            "model_name": alias,
            "litellm_params": {"model": model, "api_key": "secret", "api_base": "private"},
            "model_info": {
                "max_input_tokens": input_limit,
                "max_output_tokens": 4096,
                "supports_vision": input_limit is not None,
            },
        }

    def payload(url, _kwargs):
        if url.endswith("/model/info"):
            return {
                "data": [
                    deployment("code-alias", 131072),
                    deployment("code-alias", 65536),
                    deployment("unknown-alias", 131072),
                    deployment("unknown-alias", None, "other/model"),
                    deployment("invisible-alias", 999999),
                    {"model_name": {"invalid": True}},
                ]
            }
        return {"data": [{"id": "code-alias"}, {"id": "unknown-alias"}]}

    client = _Client(payload)
    monkeypatch.setattr(http_clients, "get_external_client", lambda: client)
    records, error = await llm_catalog._fetch_openai_compatible_records(
        "https://gateway.example/prefix/v1", "catalog-key", provider="litellm"
    )
    assert error is None
    detailed = llm_catalog._models_detailed("litellm", [row["id"] for row in records], records)
    by_id = {row["id"]: row["model_capabilities"] for row in detailed}
    operations = {row["id"]: row["capabilities"]["operations"] for row in detailed}
    assert "vision" in operations["code-alias"]
    assert "vision" not in operations["unknown-alias"]
    assert by_id["code-alias"] == {
        "max_input_tokens": 65536,
        "max_output_tokens": 4096,
        "resolved_model": "openai/endpoint-code",
        "source": "litellm_model_info",
    }
    assert by_id["unknown-alias"] == {"max_output_tokens": 4096, "source": "litellm_model_info"}
    assert "invisible-alias" not in by_id
    assert client.calls[1][0] == "https://gateway.example/prefix/model/info"
    assert client.calls[1][1]["headers"] == {"Authorization": "Bearer catalog-key"}
    assert "secret" not in json.dumps(detailed) and "api_base" not in json.dumps(detailed)


@pytest.mark.asyncio
async def test_unavailable_gateway_model_info_preserves_declared_models_metadata(monkeypatch):
    import httpx

    def payload(url, _kwargs):
        if url.endswith("/model/info"):
            raise httpx.HTTPStatusError(
                "unavailable", request=httpx.Request("GET", url), response=httpx.Response(403)
            )
        return {"data": [{"id": "code-alias", "max_input_tokens": 65536}]}

    client = _Client(payload)
    monkeypatch.setattr(http_clients, "get_external_client", lambda: client)
    records, error = await llm_catalog._fetch_openai_compatible_records(
        "https://gateway.example/v1", "catalog-key", provider="litellm"
    )
    assert error is None and records[0]["max_input_tokens"] == 65536


@pytest.mark.asyncio
async def test_missing_deployment_limit_stays_unknown_even_for_a_known_shared_base_model(
    monkeypatch,
):
    from modstore_server import llm_litellm_router

    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    litellm = pytest.importorskip("litellm")
    monkeypatch.setattr(llm_litellm_router, "_load_litellm", lambda: litellm)
    assert llm_litellm_router.model_limits("openai", "gpt-4o")["max_input_tokens"] > 4096

    def payload(url, _kwargs):
        if url.endswith("/model/info"):
            return {
                "data": [
                    {
                        "model_name": "code-alias",
                        "litellm_params": {"model": "openai/gpt-4o"},
                        "model_info": info,
                    }
                    for info in (
                        {"max_input_tokens": 4096, "max_output_tokens": 2048},
                        {"max_output_tokens": 2048},
                    )
                ]
            }
        return {"data": [{"id": "code-alias", "resolved_model": "openai/gpt-4o"}]}

    monkeypatch.setattr(http_clients, "get_external_client", lambda: _Client(payload))
    records, error = await llm_catalog._fetch_openai_compatible_records(
        "https://gateway.example/v1", "catalog-key", provider="litellm"
    )
    assert error is None
    detailed = llm_catalog._models_detailed("litellm", ["code-alias"], records)
    assert detailed[0]["model_capabilities"] == {
        "max_output_tokens": 2048,
        "source": "litellm_model_info",
    }
    assert "max_input_tokens" not in detailed[0]["provider_metadata"]
    assert "resolved_model" not in detailed[0]["provider_metadata"]


@pytest.mark.asyncio
@pytest.mark.parametrize("nested", [False, True])
async def test_models_smaller_capacity_is_preserved_when_model_info_is_larger(monkeypatch, nested):
    small = {"context_window": 8192, "max_input_tokens": 4096, "max_output_tokens": 2048}

    def payload(url, _kwargs):
        if url.endswith("/model/info"):
            return {
                "data": [
                    {
                        "model_name": "code-alias",
                        "litellm_params": {"model": "openai/gpt-4o"},
                        "model_info": {
                            "context_window": 128000,
                            "max_input_tokens": 126000,
                            "max_output_tokens": 8192,
                        },
                    }
                ]
            }
        return {
            "data": [{"id": "code-alias", **({"model_capabilities": small} if nested else small)}]
        }

    monkeypatch.setattr(http_clients, "get_external_client", lambda: _Client(payload))
    records, error = await llm_catalog._fetch_openai_compatible_records(
        "https://gateway.example/v1", "catalog-key", provider="litellm"
    )
    assert error is None
    detailed = llm_catalog._models_detailed("litellm", ["code-alias"], records)
    assert detailed[0]["model_capabilities"] == {
        **small,
        "resolved_model": "openai/gpt-4o",
        "source": "litellm_model_info",
    }


@pytest.mark.asyncio
async def test_model_capability_cache_is_scoped_to_account_endpoint_and_operation(monkeypatch):
    llm_catalog.clear_all_catalog_cache()
    calls = []

    async def fetch(base_url, _key, **_kwargs):
        calls.append(base_url)
        return (
            [{"id": "code-alias", "max_input_tokens": 65536 if "/a/" in base_url else 4096}],
            None,
        )

    monkeypatch.setattr(llm_catalog, "_fetch_openai_compatible_records", fetch)
    for user, base, discover in [(1, "a", False), (2, "a", False), (1, "b", False), (1, "b", True)]:
        block = await llm_catalog.get_models_for_credentials(
            user,
            "litellm",
            api_key="same-key",
            base_url=f"https://gateway.example/{base}/v1",
            discover_operations=discover,
        )
        assert block["models_detailed"][0]["model_capabilities"]["max_input_tokens"] == (
            65536 if base == "a" else 4096
        )
    assert len(calls) == 4
    await llm_catalog.get_models_for_credentials(
        1,
        "litellm",
        api_key="same-key",
        base_url="https://gateway.example/b/v1",
        discover_operations=True,
    )
    assert len(calls) == 4
    llm_catalog.clear_all_catalog_cache()
