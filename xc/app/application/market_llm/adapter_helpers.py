"""Image generation and factory helpers for ModstorePlatformAdapter."""

from __future__ import annotations

import logging
import os
from typing import Any, Optional

import httpx

from app.application.market_llm import authentication
from app.application.market_llm.openai_client import ModstoreOpenAICompatibleClient
from app.infrastructure import modstore_transport as _transport

logger = logging.getLogger(__name__)


async def generate_market_image(adapter: Any, body: dict[str, Any]) -> dict[str, Any]:
    from fastapi import HTTPException

    connection = adapter._connection()
    authentication.validate_demo_destination(connection)
    client = await adapter._get_client()
    try:
        response = await client.post(
            f"{connection.platform_url}/api/llm/image",
            headers=connection.headers(),
            json=body,
            timeout=httpx.Timeout(180.0, connect=15.0),
        )
        data = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(409, "生图结果待核对，请保留原请求键") from exc
    if response.status_code >= 400:
        detail = data.get("detail") if isinstance(data, dict) else None
        if response.status_code == 409 and isinstance(detail, dict):
            raise HTTPException(
                409,
                {
                    "message": str(detail.get("message") or "生图结果待核对"),
                    "request_id": str(detail.get("request_id") or ""),
                },
            )
        raise HTTPException(
            response.status_code,
            str(_transport.MarketModelError({"status": response.status_code})),
        )
    if not isinstance(data, dict) or data.get("ok") is not True:
        status = data.get("status") if isinstance(data, dict) else None
        if type(status) is int and status in {400, 401, 402, 403, 404, 413, 422, 429}:
            raise HTTPException(status, "生图请求被拒绝")
        raise HTTPException(502, "生图平台未返回可确认的结果")
    return data


def create_modstore_adapter_from_env(adapter_cls: type[Any]) -> Optional[Any]:
    platform_url = os.environ.get("MODSTORE_PLATFORM_URL", "").strip()
    if not platform_url:
        logger.debug("未检测到 MODSTORE_PLATFORM_URL，跳过平台模式")
        return None
    return adapter_cls()


def create_modstore_openai_client_from_request(
    request: Any, adapter_cls: type[Any]
) -> ModstoreOpenAICompatibleClient:
    scope = getattr(request, "scope", None)
    cached = scope.get("xcagi.modstore_client") if isinstance(scope, dict) else None
    if isinstance(cached, ModstoreOpenAICompatibleClient):
        return cached
    client = ModstoreOpenAICompatibleClient(adapter_cls.from_request(request=request))
    if isinstance(scope, dict):
        scope["xcagi.modstore_client"] = client
    return client


def request_route_metadata(request: Any) -> dict[str, Any]:
    scope = getattr(request, "scope", None)
    client = scope.get("xcagi.modstore_client") if isinstance(scope, dict) else None
    if isinstance(client, ModstoreOpenAICompatibleClient):
        return dict(client.adapter.last_route_metadata)
    return {}


def stream_chat_completion_sync(
    adapter: Any,
    messages: list[dict[str, Any]],
    temperature: float,
    max_tokens: int,
    provider: str | None,
    model: str | None,
    kwargs: dict[str, Any],
):
    from app.application.market_llm import streaming

    prepared = adapter._prepare_chat_route(
        messages, provider, model, prepared=kwargs.pop("_prepared_chat_route", None)
    )
    attempts = [prepared]
    discovered = False
    while attempts:
        current = attempts.pop(0)
        emitted = False
        source = streaming.stream_sync(
            current.connection,
            current.route,
            adapter._chat_input(current, messages, temperature, max_tokens, kwargs),
            adapter._stream_ports(current.connection),
        )
        try:
            with adapter._route_observation():
                for data in source:
                    observed = adapter._observe_stream_payload(data)
                    emitted = emitted or adapter._stream_data_has_visible_answer(observed)
                    yield observed
            return
        except _transport.MarketModelError as exc:
            if emitted or not adapter._is_vision_upstream_route_failure(exc):
                raise
            if not discovered:
                discovered = True
                attempts.extend(adapter._vision_fallback_routes(current.connection, current))
            if not attempts:
                raise
            logger.warning(
                "[Modstore] 视觉路线供应商失败，切换备用视觉模型 %s/%s -> %s/%s",
                *current.route,
                *attempts[0].route,
            )


async def stream_chat_completion_async(
    adapter: Any,
    messages: list[dict[str, Any]],
    temperature: float,
    max_tokens: int,
    provider: str | None,
    model: str | None,
    kwargs: dict[str, Any],
):
    import asyncio
    from contextlib import aclosing

    from app.application.market_llm import streaming

    guarded = "_prepared_chat_route" in kwargs
    prepared = await asyncio.to_thread(
        adapter._prepare_chat_route,
        messages,
        provider,
        model,
        prepared=kwargs.pop("_prepared_chat_route", None),
        connection=adapter._connection(),
    )
    if guarded:
        prepared.assert_valid(adapter._connection())
    attempts = [prepared]
    discovered = False
    while attempts:
        current = attempts.pop(0)
        emitted = False
        source = streaming.stream_async(
            current.connection,
            current.route,
            adapter._chat_input(current, messages, temperature, max_tokens, kwargs),
            adapter._stream_ports(current.connection),
        )
        try:
            with adapter._route_observation():
                async with aclosing(source) as chunks:
                    async for chunk in chunks:
                        observed = adapter._observe_stream_payload(chunk)
                        emitted = emitted or adapter._stream_data_has_visible_answer(observed)
                        yield observed
            return
        except _transport.MarketModelError as exc:
            if emitted or not adapter._is_vision_upstream_route_failure(exc):
                raise
            if not discovered:
                discovered = True
                attempts.extend(
                    await asyncio.to_thread(
                        adapter._vision_fallback_routes, current.connection, current
                    )
                )
            if not attempts:
                raise
            logger.warning(
                "[Modstore] 视觉路线供应商失败，切换备用视觉模型 %s/%s -> %s/%s",
                *current.route,
                *attempts[0].route,
            )
