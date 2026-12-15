"""LLM chat service port.

Future state: replaced by an HTTP client to a dedicated LLM service. Today the
default implementation simply forwards to ``llm_chat_proxy.chat_dispatch`` so
existing behaviour is preserved.
"""

from __future__ import annotations

import os
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from threading import Lock
from typing import Any, Dict, List, Optional

from modstore_server.operational_errors import RECOVERABLE_ERRORS


@dataclass(frozen=True)
class LlmChatRequest:
    provider: str
    model: str
    messages: List[Dict[str, str]]
    api_key: str = ""
    base_url: Optional[str] = None
    max_tokens: Optional[int] = None
    user_id: Optional[int] = None
    extras: Dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class LlmChatResponse:
    ok: bool
    content: str = ""
    usage: Dict[str, Any] = field(default_factory=dict)
    error: str = ""
    status: Optional[int] = None
    raw: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, payload: Dict[str, Any]) -> LlmChatResponse:
        return cls(
            ok=bool(payload.get("ok")),
            content=str(payload.get("content") or ""),
            usage=dict(payload.get("usage") or {}),
            error=str(payload.get("error") or ""),
            status=payload.get("status"),
            raw=dict(payload.get("raw") or {}),
        )


class LlmChatClient(ABC):
    @abstractmethod
    async def chat(self, request: LlmChatRequest) -> LlmChatResponse: ...

    async def chat_stream(self, request: LlmChatRequest) -> AsyncIterator[dict[str, Any]]:
        """Stream tokens / usage events; default falls back to non-streaming :meth:`chat`."""

        res = await self.chat(request)
        if res.ok and res.content:
            yield {"type": "delta", "delta": res.content}
        if res.usage:
            yield {"type": "usage", "usage": res.usage}
        if not res.ok:
            yield {"type": "error", "error": res.error or "upstream error"}


class InProcessLlmChatClient(LlmChatClient):
    """Default port wired to the existing ``llm_chat_proxy``."""

    async def chat(self, request: LlmChatRequest) -> LlmChatResponse:
        from modstore_server.llm_chat_proxy import chat_dispatch

        result = await chat_dispatch(
            request.provider,
            api_key=request.api_key,
            base_url=request.base_url,
            model=request.model,
            messages=list(request.messages),
            max_tokens=request.max_tokens,
        )
        return LlmChatResponse.from_dict(result)

    async def chat_stream(self, request: LlmChatRequest) -> AsyncIterator[dict[str, Any]]:
        from modstore_server.llm_chat_proxy import chat_dispatch_stream

        async for ev in chat_dispatch_stream(
            request.provider,
            api_key=request.api_key,
            base_url=request.base_url,
            model=request.model,
            messages=list(request.messages),
            max_tokens=request.max_tokens,
        ):
            yield ev


async def chat_dispatch_via_session(
    session: Any,
    user_id: int,
    provider: str,
    model: str,
    messages: list[dict[str, Any]],
    *,
    max_tokens: Optional[int] = None,
    forbid_reasoning_fallback: bool = False,
) -> dict[str, Any]:
    """Resolve BYOK / platform keys via ``llm_key_resolver`` then call ``chat_dispatch``.

    Keeps ``employee_executor`` / ``workflow_nl_graph`` off direct ``llm_*`` imports.
    """

    # 后台 loop 平台作用域：强制平台 Key + 零配额，绝不计入任何用户。
    # 这是统一兜底——无论调用来自路由器、cognition 还是其它路径，只要处于作用域内，
    # 都改走平台 only；无平台 Key 时干净失败而不是回落到用户配额（避免钱漏）。
    try:
        from modstore_server.platform_llm_scope import platform_llm_scope_active

        _platform_scope = platform_llm_scope_active()
    except RECOVERABLE_ERRORS:
        _platform_scope = False
    if _platform_scope:
        p_prov, p_mdl = resolve_platform_bench_llm()
        if not p_prov or not p_mdl:
            return {
                "ok": False,
                "error": (
                    "平台未配置可用 LLM（后台 loop 已跳过以避免计入用户配额；"
                    "请配置平台 API Key 或 MODSTORE_EMPLOYEE_BENCH_PROVIDER / "
                    "MODSTORE_EMPLOYEE_BENCH_MODEL）"
                ),
                "status": "platform_llm_unconfigured",
            }
        return await chat_dispatch_via_platform_only(p_prov, p_mdl, messages, max_tokens=max_tokens)

    from modstore_server.llm_chat_proxy import chat_dispatch
    from modstore_server.llm_key_resolver import (
        OAI_COMPAT_OPENAI_STYLE_PROVIDERS,
        resolve_api_key,
        resolve_base_url,
    )

    api_key, _source = resolve_api_key(session, user_id, provider)
    if not api_key:
        return {"ok": False, "error": f"missing api key for provider: {provider}"}
    base_url = None
    if provider in OAI_COMPAT_OPENAI_STYLE_PROVIDERS:
        base_url = resolve_base_url(session, user_id, provider)

    uid = int(user_id or 0)
    if uid > 0:
        from modstore_server.quota_middleware import require_llm_credit

        require_llm_credit(session, uid, 1)

    result = await chat_dispatch(
        provider,
        api_key=api_key,
        base_url=base_url,
        model=model,
        messages=messages,
        max_tokens=max_tokens,
        forbid_reasoning_fallback=forbid_reasoning_fallback,
    )
    if uid > 0 and result.get("ok"):
        # 统一计费：按 token 算出 ¥ 金额从钱包扣（计次配额已退役）。
        try:
            from modstore_server.llm_billing import (
                calculate_charge,
                usage_from_response,
            )
            from modstore_server.quota_middleware import consume_llm_credit

            usage = usage_from_response(
                result.get("usage") or {}, messages, str(result.get("content") or "")
            )
            charge = calculate_charge(session, provider, model, usage)
            consume_llm_credit(session, uid, 1, charge=charge)
        except RECOVERABLE_ERRORS:
            pass
    return dict(result)


# ── Platform-only bench helpers ───────────────────────────────────────────────

# Sensible default model per provider when no env override is given.
_BENCH_DEFAULT_MODELS: dict[str, str] = {
    "deepseek": "deepseek-chat",
    "openai": "gpt-4o-mini",
    "anthropic": "claude-3-5-haiku-20241022",
    "google": "gemini-2.0-flash",
    "siliconflow": "deepseek-ai/DeepSeek-V3",
    "dashscope": "qwen-turbo",
    "moonshot": "moonshot-v1-8k",
    # 与官方 /models 及旧型号兼容表一致。
    "xiaomi": "mimo-v2.6-pro",
    # MiniMax OpenAI-compatible API current general agent model.
    "minimax": "MiniMax-M2.7",
    "doubao": "doubao-1-5-lite-32k-240828",
    "wenxin": "ernie-4.0-turbo-8k",
    "hunyuan": "hunyuan-lite",
    "zhipu": "glm-4-flash",
    "xunfei": "generalv3.5",
    "yi": "yi-lightning",
    "stepfun": "step-2-16k",
    "baichuan": "Baichuan4",
    "sensetime": "nova-ptc-xl-v2",
    "groq": "llama-3.3-70b-versatile",
    "together": "meta-llama/Llama-3-8b-chat-hf",
    "openrouter": "openai/gpt-4o-mini",
    # 统一网关首选主力编码模型；其余网关模型仍可从模型池选择。
    "litellm": "xcmax-kimi-code",
}


async def _resolve_platform_gateway_default(
    preferred_models: tuple[str, ...] = (),
) -> tuple[str, str] | tuple[None, None]:
    from fastapi import HTTPException

    if preferred_models:
        from modstore_server.llm_runtime_route import platform_model_catalog

        catalog = await platform_model_catalog("litellm")
        block = (catalog.get("providers") or [{}])[0]
        available = set(block.get("runtime_models") or [])
        for model in preferred_models:
            if model in available:
                return "litellm", model

    from modstore_server.llm_api import resolve_default_llm_route
    from modstore_server.models import get_session_factory

    with get_session_factory()() as session:
        try:
            route = await resolve_default_llm_route(session, 0, platform_only=True)
        except HTTPException:
            # The canonical resolver rejected every eligible platform chat route.
            # Do not invent a gateway model that is absent from its runtime catalog.
            return None, None
    return str(route["provider"]), str(route["model"])


def resolve_platform_bench_llm() -> tuple[str, str] | tuple[None, None]:
    """Resolve provider + model for bench evaluation using platform keys only.

    With the unified gateway configured, only runtime-selectable models from
    the desktop's existing gateway catalog are eligible. Employee route state
    and environment preferences may select a member of that pool, not another
    provider. Without the gateway, retain the legacy deployment precedence.

    Returns ``(provider, model)`` or ``(None, None)`` when no platform key is
    available.  Never touches user BYOK credentials.
    """
    import os

    from modstore_server.llm_key_resolver import KNOWN_PROVIDERS, platform_api_key

    # Runtime route is persisted under MODSTORE_RUNTIME_DIR and read on every
    # resolution, so all API/scheduler workers observe an operator or
    # llm-ops-engineer switch without process restart.
    try:
        from modstore_server.llm_runtime_route import current_runtime_route

        runtime = current_runtime_route()
    except RECOVERABLE_ERRORS:
        runtime = None
    runtime_prov = str((runtime or {}).get("provider") or "").strip()
    runtime_model = str((runtime or {}).get("model") or "").strip()
    env_prov = (os.environ.get("MODSTORE_EMPLOYEE_BENCH_PROVIDER") or "").strip()
    env_mdl = (os.environ.get("MODSTORE_EMPLOYEE_BENCH_MODEL") or "").strip()

    if platform_api_key("litellm"):
        from modstore_server.runtime_async import run_coro_sync

        preferred = tuple(
            model
            for provider, model in ((runtime_prov, runtime_model), (env_prov, env_mdl))
            if provider == "litellm" and model
        )
        route: tuple[str, str] | tuple[None, None] = run_coro_sync(
            _resolve_platform_gateway_default(preferred)
        )
        return route

    if runtime_prov in KNOWN_PROVIDERS and runtime_model and platform_api_key(runtime_prov):
        return runtime_prov, runtime_model

    from modstore_server.platform_model_config import default_config, stored_config

    env_route = bool(env_prov and env_mdl and platform_api_key(env_prov))
    configured_default = default_config()
    if configured_default:
        return configured_default["provider"], configured_default["model"]

    if env_route:
        return env_prov, env_mdl

    for prov in KNOWN_PROVIDERS:
        if not platform_api_key(prov):
            continue
        saved = stored_config(prov)
        mdl = (
            (saved["model"] if saved else "")
            or (env_mdl if env_prov == prov else "")
            or _BENCH_DEFAULT_MODELS.get(prov, "")
        )
        if mdl:
            return prov, mdl

    return None, None


async def chat_dispatch_via_platform_only(
    provider: str,
    model: str,
    messages: list[dict[str, Any]],
    *,
    max_tokens: Optional[int] = None,
    allow_fallback: bool = True,
) -> dict[str, Any]:
    """Call ``chat_dispatch`` using the server-side platform API key only.

    Does not consult user BYOK credentials.  Used for bench evaluation so
    costs are attributed to the platform, not individual users. Route health
    probes disable the employee fallback to test only the requested route.
    """
    from modstore_server.llm_chat_proxy import chat_dispatch
    from modstore_server.llm_key_resolver import (
        OAI_COMPAT_OPENAI_STYLE_PROVIDERS,
        platform_api_key,
        platform_base_url,
    )

    api_key = platform_api_key(provider)
    if not api_key:
        return {
            "ok": False,
            "error": f"no platform api key configured for provider: {provider}",
        }

    base_url = None
    if provider in OAI_COMPAT_OPENAI_STYLE_PROVIDERS:
        base_url = platform_base_url(provider)

    fallback_kwargs: dict[str, Any] = {}
    # The gateway owns its internal routing; do not secretly fall back to a
    # separately configured provider after a gateway request.
    fallback_enabled = (
        provider != "litellm"
        and allow_fallback
        and os.environ.get("MODSTORE_EMPLOYEE_PLATFORM_FALLBACK_ENABLED", "1").strip().lower()
        not in {"0", "false", "no", "off"}
    )
    fallback_provider = (
        os.environ.get("MODSTORE_EMPLOYEE_PLATFORM_FALLBACK_PROVIDER", "minimax").strip()
        or "minimax"
    )
    fallback_model = os.environ.get(
        "MODSTORE_EMPLOYEE_PLATFORM_FALLBACK_MODEL", ""
    ).strip() or _BENCH_DEFAULT_MODELS.get(fallback_provider, "")
    fallback_key = (
        platform_api_key(fallback_provider)
        if fallback_enabled and fallback_provider != provider and fallback_model
        else None
    )
    if fallback_key:
        try:
            fallback_timeout = float(
                os.environ.get("MODSTORE_EMPLOYEE_PLATFORM_FALLBACK_TIMEOUT_SECONDS", "20")
            )
        except ValueError:
            fallback_timeout = 20.0
        # The employee executor has its own outer timeout (45s by default).
        # Keep enough time for the fallback request while rejecting unsafe values.
        fallback_timeout = min(35.0, max(1.0, fallback_timeout))
        fallback_kwargs = {
            "timeout_fallback_s": fallback_timeout,
            "fallback_provider": fallback_provider,
            "fallback_model": fallback_model,
            "fallback_api_key": fallback_key,
            "fallback_base_url": (
                platform_base_url(fallback_provider)
                if fallback_provider in OAI_COMPAT_OPENAI_STYLE_PROVIDERS
                else None
            ),
        }

    from modstore_server.llm_chat_proxy import normalize_model
    from modstore_server.strategic_planning_admission import MANAGEMENT_SOURCES
    from modstore_server.strategic_portfolio_usage import (
        complete_platform_call,
        platform_call_reservation,
        prepare_platform_call,
    )

    format_kwargs: dict[str, Any] = {}
    model = normalize_model(provider, model, base_url)
    reservation = prepare_platform_call(provider, model, messages, max_tokens)
    if reservation is not None:
        max_tokens = reservation["max_tokens"]
        # A hidden second provider call has no separate budget reservation.
        # The strategic runtime may select another approved route on a new call.
        fallback_kwargs = {}
        # Opt in only on the management route whose JSON support was verified.
        if (
            provider == "litellm"
            and model == "xcmax-xiaomi-fast"
            and reservation.get("kind") == "strategic_planning"
            and reservation.get("admission", {}).get("budget_source") in MANAGEMENT_SOURCES
        ):
            format_kwargs = {
                "response_format": {"type": "json_object"},
                "forbid_reasoning_fallback": True,
            }
    result = None
    try:
        call = chat_dispatch(
            provider,
            api_key=api_key,
            base_url=base_url,
            model=model,
            messages=messages,
            max_tokens=max_tokens,
            **format_kwargs,
            **fallback_kwargs,
        )
        if reservation is not None:
            import asyncio

            with platform_call_reservation(reservation):
                result = await asyncio.wait_for(call, timeout=reservation["timeout_seconds"])
        else:
            result = await call
    finally:
        # Preserve cancellation/error propagation while retaining unresolved usage.
        complete_platform_call(reservation, result)
    if result.get("_fallback_used") and fallback_kwargs:
        result.setdefault("_fallback_provider", fallback_provider)
        result.setdefault("_fallback_model", fallback_model)
    return dict(result)


_LOCK = Lock()
_default: LlmChatClient | None = None


def get_default_llm_client() -> LlmChatClient:
    global _default
    with _LOCK:
        if _default is None:
            _default = InProcessLlmChatClient()
        return _default


def set_default_llm_client(client: Optional[LlmChatClient]) -> None:
    global _default
    with _LOCK:
        _default = client


__all__ = [
    "InProcessLlmChatClient",
    "LlmChatClient",
    "LlmChatRequest",
    "LlmChatResponse",
    "chat_dispatch_via_platform_only",
    "chat_dispatch_via_session",
    "get_default_llm_client",
    "resolve_platform_bench_llm",
    "set_default_llm_client",
]
