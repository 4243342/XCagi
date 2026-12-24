from __future__ import annotations

from typing import Any

import pytest

from app.infrastructure.llm import invoke


class _Provider:
    def __init__(self, provider_id: str) -> None:
        self.provider_id = provider_id
        self.calls: list[dict[str, Any]] = []

    async def chat_completion(self, messages, **kwargs):
        self.calls.append({"messages": messages, **kwargs})
        return {"choices": [{"message": {"content": "{}"}}]}


@pytest.mark.asyncio
async def test_disable_reasoning_maps_to_xiaomi_thinking_parameter(monkeypatch) -> None:
    provider = _Provider("xiaomi")
    monkeypatch.setattr(invoke, "get_active_provider", lambda **_kwargs: provider)

    await invoke.chat_completion_openai_format(
        [{"role": "user", "content": "return json"}],
        reasoning_enabled=False,
    )

    assert provider.calls[0]["thinking"] == {"type": "disabled"}


@pytest.mark.asyncio
async def test_disable_reasoning_is_not_forwarded_to_other_providers(monkeypatch) -> None:
    provider = _Provider("openai_compatible")
    monkeypatch.setattr(invoke, "get_active_provider", lambda **_kwargs: provider)

    await invoke.chat_completion_openai_format(
        [{"role": "user", "content": "return json"}],
        reasoning_enabled=False,
    )

    assert "thinking" not in provider.calls[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("already_wrapped", [False, True])
async def test_explicit_owner_provider_is_traced_once_without_rerouting(
    monkeypatch, already_wrapped
):
    from app.infrastructure.llm import instrumented_provider as ip
    from app.neuro_bus.tracer import TraceContext

    provider = _Provider("owner-model")
    spans = []
    monkeypatch.setenv("XCAGI_GENAI_TRACE_ENABLED", "1")
    monkeypatch.setattr(
        ip.InstrumentedProvider, "_persist", staticmethod(lambda span: spans.append(span.to_dict()))
    )

    def forbidden(**kwargs):
        pytest.fail("A bound provider must not be resolved again")

    monkeypatch.setattr(invoke, "get_active_provider", forbidden)
    with TraceContext("a" * 32, "b" * 16, request_id="owner-request"):
        bound = ip.InstrumentedProvider(provider) if already_wrapped else provider
        await invoke.chat_completion_openai_format([], provider=bound, model="authorized")
    assert len(provider.calls) == len(spans) == 1
    assert spans[0]["trace_id"] == "a" * 32
    assert spans[0]["attributes"]["request_id"] == "owner-request"
    assert spans[0]["attributes"]["gen_ai.request.model"] == "authorized"


@pytest.mark.asyncio
async def test_legacy_transport_uncertainty_is_not_an_empty_success(monkeypatch):
    import httpx

    from app.infrastructure.llm.providers import deepseek_legacy as legacy

    error = httpx.ReadTimeout("receipt lost")
    calls = []

    def lose_response(request):
        calls.append(request)
        raise error

    client_type = httpx.AsyncClient
    monkeypatch.setattr(
        legacy.httpx,
        "AsyncClient",
        lambda **kwargs: client_type(transport=httpx.MockTransport(lose_response), **kwargs),
    )
    provider = legacy.DeepSeekLegacyProvider(
        api_key="synthetic-fixture", api_url="http://localhost/v1", model="authorized"
    )
    with pytest.raises(httpx.ReadTimeout) as caught:
        await provider.chat_completion([])
    assert caught.value is error and len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["platform", "external", "no_token", "other_endpoint"])
async def test_document_completion_preserves_the_callers_route_on_an_active_loop(
    tmp_path, monkeypatch, route
):
    from types import SimpleNamespace

    from app.domain.shared_services.conversation.modstore_adapter import (
        ModstoreOpenAICompatibleClient,
        ModstorePlatformAdapter,
    )
    from app.infrastructure.billing import model_usage as ledger
    from app.infrastructure.llm import client

    calls = []

    def complete(**request):
        calls.append(request)
        return {
            "choices": [{"message": {"content": "{}"}}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2},
            "xcagi": {
                "request_id": "document-1",
                "billed": True,
                "provider": "account",
                "model": "chosen",
            },
        }

    if route == "external":
        owner = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=complete)))
    else:
        adapter = ModstorePlatformAdapter(
            auth_token="" if route == "no_token" else "test-only",
            platform_url="https://different.invalid" if route == "other_endpoint" else None,
        )
        adapter.chat_completion_sync = complete
        owner = ModstoreOpenAICompatibleClient(adapter)
    monkeypatch.setenv("MODEL_USAGE_LEDGER_PATH", str(tmp_path / "receipts.json"))
    monkeypatch.setenv("MODEL_USAGE_WALLET_BACKEND", "local")
    ledger.set_model_wallet_balance("anonymous", 10)
    monkeypatch.setenv("XCAGI_GENAI_TRACE_ENABLED", "0")
    monkeypatch.setenv("XCAGI_GUARDRAILS_ENABLED", "0")
    with client.request_llm_mode("online"), client.llm_client_scope(owner, "chosen"):
        value = client.create_document_completion(
            messages=[{"role": "user", "content": "report"}], timeout=3
        )
        assert value.choices[0].message.content == "{}"
        assert [call["model"] for call in calls] == ["chosen"]
        if route == "external":
            assert calls[0]["response_format"] == {"type": "json_object"}
        else:
            assert "response_format" not in calls[0]
        assert calls[0]["timeout"] == 3
    (entry,) = ledger.list_model_usage_entries()
    assert entry["total_tokens"] == 5
    if route == "platform":
        assert (entry["usage_key"], entry["wallet_backend"]) == ("document-1", "audit")
        assert ledger.get_model_wallet("anonymous")["balance_units"] == 10
    else:
        assert entry["usage_key"] != "document-1"
        assert entry["billing_status"] == "debited"
        assert ledger.get_model_wallet("anonymous")["balance_units"] == 9


def test_host_and_mod_callers_use_the_model_gateway_or_provider():
    import ast
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    transports = {
        # The SDK provider owns the physical request. Both goal review clients
        # point back to the run-bound gateway and require settled SQL evidence.
        "app/infrastructure/llm/providers/openai_sdk_provider.py",
        "app/application/agent_runtime/goal_verifier.py",
        "app/application/agent_runtime/goal_verification_task.py",
    }
    raw_endpoints = (
        ".chat.completions.create",
        ".chat.completions.with_streaming_response.create",
        ".responses.create",
    )
    bypasses = []
    for tree in ("app", "mods", "mods_admin"):
        source_root = root / tree
        assert source_root.is_dir(), f"Missing production source directory: {tree}"
        for path in source_root.rglob("*.py"):
            relative = path.relative_to(root)
            if relative.as_posix() in transports or "tests" in relative.parts:
                continue
            source = path.read_text(encoding="utf-8-sig")
            if "create" not in source or not ("completions" in source or "responses" in source):
                continue
            for node in ast.walk(ast.parse(source, filename=str(relative))):
                if isinstance(node, ast.Call) and ast.unparse(node.func).endswith(raw_endpoints):
                    bypasses.append(f"{relative}:{node.lineno}")
    assert not bypasses, bypasses
