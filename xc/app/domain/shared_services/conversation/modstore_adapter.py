"""Market LLM adapter: credential, catalog, completion and stream assembly."""

from __future__ import annotations

import asyncio
import hashlib as hashlib
import json as json
import logging
import os
import re as re
import threading
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import aclosing, contextmanager
from pathlib import Path
from types import SimpleNamespace as SimpleNamespace
from typing import Any, Dict, List, Optional, Self

import httpx

from app.application.market_llm import (
    account_queries,
    authentication,
    catalog,
    completions,
    multimodal,
    responses,
    routing,
    streaming,
)
from app.application.market_llm.authentication import _strip_bearer_prefix as _strip_bearer_prefix
from app.application.market_llm.catalog import _VISION_HINT_RE as _VISION_HINT_RE
from app.application.market_llm.catalog import (
    _catalog_model_vision_support as _catalog_model_vision_support,
)
from app.application.market_llm.protocols import (
    ChatInput,
    CompletionPorts,
    Connection,
    PreparedChatRoute,
    ResponsePorts,
    StreamPorts,
)
from app.application.market_llm.responses import (
    neuro_notify_ai_model_roundtrip as neuro_notify_ai_model_roundtrip,
)
from app.infrastructure import modstore_transport as _transport
from app.infrastructure.llm.modstore_chat_failover import is_market_chat_failoverable
from app.utils.operational_errors import RECOVERABLE_ERRORS as RECOVERABLE_ERRORS

from app.application.market_llm.openai_client import (
    ModstoreOpenAICompatibleClient,
    _ModstoreOpenAIChat as _ModstoreOpenAIChat,
    _ModstoreOpenAICompletions as _ModstoreOpenAICompletions,
)
from .stream_content_guard import _stream_payload_has_content

logger = logging.getLogger(__name__)
_market_sse_payload_has_content = responses._market_sse_payload_has_content
_normalize_stream_choice = responses._normalize_stream_choice
_platform_stream_payload_to_openai_chunk = responses._platform_stream_payload_to_openai_chunk
_to_openai_object = responses._to_openai_object
_httpx_sync_client = _transport.httpx_sync_client
_iter_transport_sse_data_payloads = _transport.iter_market_sse_data_payloads
_aiter_transport_sse_data_payloads = _transport.aiter_market_sse_data_payloads
_iter_market_transport_plans = _transport.iter_market_transport_plans
_market_connect_attempts = _transport.market_connect_attempts
_market_connect_timeout = _transport.market_connect_timeout
_CATALOG_CACHE_TTL_SECONDS = 300.0
_CATALOG_CACHE: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
_CATALOG_CACHE_LOCK = threading.Lock()


def _response_status_code(response: Any, default: int = 200) -> int:
    return responses._response_status_code(response, default)


def _iter_market_sse_data_payloads(response: Any) -> Iterator[str]:
    yield from _iter_transport_sse_data_payloads(
        response, payload_has_content=_market_sse_payload_has_content
    )


async def _aiter_market_sse_data_payloads(response: httpx.Response) -> AsyncIterator[str]:
    async for data in _aiter_transport_sse_data_payloads(
        response, payload_has_content=_market_sse_payload_has_content
    ):
        yield data


def configured_platform_url() -> str:
    return (
        os.environ.get("XCAGI_MARKET_BASE_URL", "").strip()
        or os.environ.get("MODSTORE_PLATFORM_URL", "").strip()
        or "https://xiu-ci.com"
    ).rstrip("/")


class ModstorePlatformAdapter:
    def __init__(
        self,
        platform_url: str | None = None,
        auth_token: str | None = None,
        user_id: int | None = None,
        default_provider: str = "xiaomi",
        default_model: str = "mimo-v2.6-flash",
        timeout: float = 150.0,
    ):
        self.platform_url = (platform_url or configured_platform_url()).rstrip("/")
        # None → env fallback; explicit "" means "no token" (session-bound isolation).
        self.auth_token = _strip_bearer_prefix(
            os.environ.get("MODSTORE_AUTH_TOKEN", "") if auth_token is None else auth_token
        )
        self.user_id = (
            self._parse_user_id(os.environ.get("MODSTORE_USER_ID", ""))
            if user_id is None
            else user_id
        )
        self.default_provider = os.environ.get("LLM_PROVIDER", default_provider).lower()
        self.default_model = os.environ.get("LLM_MODEL", default_model)
        self.timeout = timeout
        self._use_account_default = False
        self._account_default: tuple[Connection, tuple[str, str]] | None = None
        self._route_snapshots: dict[tuple[Connection, tuple[str, str]], dict[str, Any]] = {}
        self._route_aliases: dict[tuple[Connection, tuple[str, str]], tuple[str, str]] = {}
        self.last_route_metadata: dict[str, Any] = {}
        self._default_route_lock = threading.Lock()
        self._route_fallback_until = 0.0
        self._route_failures = 0
        self._source = "env"
        self._client: Optional[httpx.AsyncClient] = None
        self._client_loop_id: int | None = None
        logger.info(
            "初始化修茈市场平台代理: %s, default=%s/%s, user_id=%s",
            self.platform_url,
            self.default_provider,
            self.default_model,
            self.user_id,
        )

    @staticmethod
    def _parse_user_id(value: str) -> Optional[int]:
        if not value:
            return None
        try:
            return int(value.strip())
        except (ValueError, TypeError):
            return None

    @classmethod
    def from_session(cls, session_id: str | None = None, request: Any = None, **kwargs) -> Self:
        platform_url = (
            kwargs.get("platform_url")
            or os.environ.get("XCAGI_MARKET_BASE_URL")
            or os.environ.get("MODSTORE_PLATFORM_URL", "https://xiu-ci.com")
        ).rstrip("/")
        credential = authentication.resolve_credential(
            kwargs.get("auth_token", ""),
            os.environ.get("MODSTORE_AUTH_TOKEN", "").strip(),
            session_id,
            request,
            authentication.load_session_ports,
            logger,
        )
        instance = cls(
            platform_url=platform_url,
            auth_token=credential.token,
            **{
                key: value
                for key, value in kwargs.items()
                if key not in ("platform_url", "auth_token")
            },
        )
        instance._source = credential.source
        instance._use_account_default = not any(
            kwargs.get(key) for key in ("default_provider", "default_model")
        )
        for key in ("default_provider", "default_model"):
            if kwargs.get(key):
                value = str(kwargs[key]).strip()
                setattr(instance, key, value.lower() if key == "default_provider" else value)
        # Request/session scoped construction must not inherit the host account id.
        if (session_id or request) and "user_id" not in kwargs:
            instance.user_id = None
        return instance

    @classmethod
    def from_request(cls, request: Any, **kwargs) -> Self:
        return cls.from_session(request=request, **kwargs)

    def refresh_token_from_session(
        self, session_id: str | None = None, request: Any = None
    ) -> bool:
        """Refresh future calls; active requests retain their credential snapshot."""
        token = authentication.refresh_credential(
            session_id, request, authentication.load_session_ports, logger
        )
        if not token:
            return False
        self.auth_token = token
        return True

    @property
    def provider_name(self) -> str:
        return f"modstore-{self.default_provider}"

    @property
    def model_name(self) -> str:
        return self.default_model

    @property
    def is_configured(self) -> bool:
        return bool(self.platform_url)

    async def _get_client(self) -> httpx.AsyncClient:
        """Keep HTTP connections within their originating event loop."""
        loop_id = id(asyncio.get_running_loop())
        client = self._client
        bound = self._client_loop_id
        if client is None or client.is_closed or (bound is not None and bound != loop_id):
            if client is not None and not client.is_closed:
                try:
                    await client.aclose()
                except RuntimeError:
                    pass
            client = _transport.httpx_async_client(timeout=self.timeout)
            self._client = client
            self._client_loop_id = loop_id
        return client

    def _build_headers(self) -> Dict[str, str]:
        return self._connection().headers()

    def _list_chat_failover_candidates_sync(
        self, primary_provider: str, primary_model: str, connection: Connection | None = None
    ) -> list[tuple[str, str]]:
        connection = connection or self._connection()
        route = (primary_provider, primary_model)
        if self._pinned_snapshot(connection, route):
            return [route]
        cached = self._account_default
        return routing.FailoverDiscovery(
            connection,
            self._catalog_gateway(connection).read_sync,
            _httpx_sync_client,
            {"provider": cached[1][0], "model": cached[1][1]}
            if cached is not None and cached[0] == connection
            else None,
        ).candidates(*route)

    def _post_market_chat_sync(
        self,
        *,
        provider: str,
        model: str,
        messages: List[Dict[str, Any]],
        temperature: float,
        max_tokens: int,
        allow_failover: bool,
        extra: Dict[str, Any] | None = None,
        connection: Connection | None = None,
    ) -> Dict[str, Any]:
        return completions.post_sync(
            connection or self._connection(),
            (provider, model),
            ChatInput(messages, temperature, max_tokens, extra or {}),
            allow_failover,
            _httpx_sync_client,
            self._response_ports(),
        )

    def _normalize_response(
        self, raw_response: Dict[str, Any], provider: str, model: str
    ) -> Dict[str, Any]:
        result = responses.normalize_market_chat_response(raw_response, provider, model)
        metadata = routing.route_metadata(result.get("route_metadata") or {})
        if metadata:
            self.last_route_metadata = metadata
        return result

    def _route_snapshot_key(self, connection: Connection) -> str:
        return f"{getattr(connection, 'platform_url', '')}|{self.user_id or ''}"

    def _route_snapshot_path(self) -> Path | None:
        raw = os.environ.get("XCAGI_ROUTE_SNAPSHOT_PATH", "").strip()
        if raw.lower() in {"0", "off", "none"}:
            return None
        if not raw:
            # 测试默认不落盘，避免不同用例共享同一份路由快照。
            if os.environ.get("PYTEST_CURRENT_TEST"):
                return None
            from app.utils.path_io.path_utils import get_app_data_dir

            raw = str(Path(get_app_data_dir()) / "llm_route_snapshot.json")
        return Path(raw)

    def _load_route_snapshot(self, connection: Connection) -> dict[str, Any] | None:
        """Read the last route identity with a 30-minute expiry."""
        path = self._route_snapshot_path()
        if path is None:
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        saved = payload.get(self._route_snapshot_key(connection))
        if not isinstance(saved, dict):
            return None
        saved_at = float(saved.get("saved_at") or 0)
        if time.time() - saved_at > 30 * 60:
            return None
        if not saved.get("provider") or not saved.get("model"):
            return None
        return saved

    def _save_route_snapshot(self, connection: Connection, snapshot: dict[str, Any]) -> None:
        path = self._route_snapshot_path()
        if path is None:
            return
        try:
            payload: dict[str, Any] = {}
            if path.is_file():
                loaded = json.loads(path.read_text(encoding="utf-8"))
                payload = loaded if isinstance(loaded, dict) else {}
            payload[self._route_snapshot_key(connection)] = {
                key: snapshot.get(key)
                for key in ("provider", "model", "route_source", "config_revision")
            } | {"saved_at": time.time()}
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            tmp.replace(path)
        except OSError as exc:
            logger.warning("路由快照写入失败（不影响本轮对话）: %s", exc)

    def resolve_default_route(self, connection: Connection | None = None) -> tuple[str, str]:
        if not self._use_account_default:
            return self.default_provider, self.default_model
        with self._default_route_lock:
            connection = connection or self._connection()
            if self._account_default is None or self._account_default[0] != connection:
                saved = self._load_route_snapshot(connection)
                if saved is not None:
                    route = str(saved["provider"]), str(saved["model"])
                    self._route_snapshots[(connection, route)] = {
                        key: value for key, value in saved.items() if key != "saved_at"
                    }
                    self._account_default = (connection, route)
                    return route
                if time.monotonic() < self._route_fallback_until:
                    return self.default_provider, self.default_model
                try:
                    snapshot = routing.resolve_account_route(connection, _httpx_sync_client)
                except httpx.HTTPError as exc:
                    # Back off transport failures only; explicit platform refusals propagate.
                    self._route_failures += 1
                    backoff = min(300, 30 * (2 ** (self._route_failures - 1)))
                    self._route_fallback_until = time.monotonic() + backoff
                    logger.warning(
                        "平台默认模型路由暂不可用（连续 %s 次），%ss 内不再探测，回退到 %s/%s: %s",
                        self._route_failures,
                        backoff,
                        self.default_provider,
                        self.default_model,
                        exc,
                    )
                    return self.default_provider, self.default_model
                route = snapshot["provider"], snapshot["model"]
                self._route_snapshots[(connection, route)] = snapshot
                self._account_default = (connection, route)
                self._route_fallback_until = 0.0
                self._route_failures = 0
                self._save_route_snapshot(connection, snapshot)
            return self._account_default[1]

    def follow_platform_default(self) -> None:
        routing.follow_platform_default(self._connection(), _httpx_sync_client)

    def resolve_default_route_metadata(self) -> dict[str, Any]:
        connection = self._connection()
        route = self.resolve_default_route(connection)
        return routing.route_metadata(
            self._route_snapshots.get((connection, route))
            or {"provider": route[0], "model": route[1], "route_source": "explicit"}
        )

    def _pinned_snapshot(self, connection: Connection, route: tuple[str, str]) -> dict[str, Any]:
        snapshot = self._route_snapshots.get((connection, route)) or {}
        return snapshot if snapshot.get("key_source") or snapshot.get("route_token") else {}

    def _vision_snapshot(self, connection, provider, model, messages):
        from app.application.workflow.multimodal_user_content import messages_have_image_parts

        if (
            self._use_account_default
            and not provider
            and not model
            and messages_have_image_parts(messages)
        ):
            return routing.resolve_account_route(connection, _httpx_sync_client, operation="vision")
        return None

    def _chat_input(self, prepared, messages, temperature, max_tokens, extra):
        snapshot = prepared.snapshot
        extra = dict(extra or {})
        # Template callers may explicitly allow text-route failover.
        force_failover = extra.get("allow_failover") is True
        if snapshot:
            self.last_route_metadata = {
                **routing.route_metadata(snapshot),
                "route_state": "selected",
            }
            extra = {
                **extra,
                **{
                    key: snapshot[key]
                    for key in ("route_token", "key_source", "config_revision")
                    if key in snapshot
                },
            }
            if prepared.native_vision or not force_failover:
                extra["allow_failover"] = False
        return ChatInput(messages, temperature, max_tokens, extra, prepared.native_vision)

    def _prepare_chat_route(
        self,
        messages,
        provider=None,
        model=None,
        *,
        fallback_model=None,
        prepared: PreparedChatRoute | None = None,
        connection=None,
    ) -> PreparedChatRoute:
        connection = connection or self._connection()
        authentication.validate_demo_destination(connection)
        if prepared is not None:
            if not isinstance(prepared, PreparedChatRoute):
                raise _transport.MarketModelError({"status": 409})
            prepared.assert_valid(connection, provider, model)
            return prepared
        vision = self._vision_snapshot(connection, provider, model, messages)
        route = (
            (vision["provider"], vision["model"])
            if vision
            else self._resolve_provider_model(
                provider, model or fallback_model, connection=connection
            )
        )
        prepared = PreparedChatRoute(
            connection,
            route,
            dict(vision or self._verified_snapshot(connection, route)),
            bool(vision),
        )
        prepared.assert_valid(connection)
        return prepared

    async def prepare_chat_route(
        self, messages, provider=None, model=None, *, fallback_model=None
    ) -> PreparedChatRoute:
        prepared = await asyncio.to_thread(
            self._prepare_chat_route,
            messages,
            provider,
            model,
            fallback_model=fallback_model,
            connection=self._connection(),
        )
        prepared.assert_valid(self._connection())
        return prepared

    async def prepare_chat_failover_routes(
        self, primary: PreparedChatRoute
    ) -> AsyncIterator[PreparedChatRoute]:
        """Revalidate platform candidates without changing the account's selected default."""
        primary.assert_valid(self._connection())
        if (
            primary.native_vision
            or primary.snapshot.get("key_source") != "platform"
            or primary.snapshot.get("route_source")
            not in {"platform_gateway", "platform_configuration", "fallback"}
            or not completions._allows_failover(ChatInput([], extra={"allow_failover": True}))
        ):
            return
        connection = primary.connection
        discovery = routing.FailoverDiscovery(
            connection,
            self._catalog_gateway(connection).read_sync,
            _httpx_sync_client,
            {"provider": primary.route[0], "model": primary.route[1]},
        )
        routes = await asyncio.to_thread(discovery.candidates, *primary.route)
        primary.assert_valid(self._connection())
        seen = {primary.route}
        for route in routes:
            if route in seen:
                continue
            primary.assert_valid(self._connection())
            snapshot = await asyncio.to_thread(
                routing.resolve_account_route, connection, _httpx_sync_client, route
            )
            primary.assert_valid(self._connection())
            if snapshot.get("key_source") != "platform" or snapshot.get("route_source") not in {
                "explicit",
                "platform_gateway",
                "platform_configuration",
                "fallback",
            }:
                raise _transport.MarketModelError({"status": 403})
            prepared = PreparedChatRoute(
                connection, (snapshot["provider"], snapshot["model"]), snapshot
            )
            prepared.assert_valid(self._connection())
            if prepared.route in seen:
                seen.add(route)
                continue
            seen.update((route, prepared.route))
            yield prepared

    @contextmanager
    def _route_observation(self):
        try:
            yield
        except _transport.MarketModelError as exc:
            metadata = routing.route_metadata(getattr(exc, "route_metadata", {}))
            if metadata:
                self.last_route_metadata = metadata
            raise

    def _observe_stream_payload(self, data: str) -> str:
        try:
            payload = json.loads(data)
        except (ValueError, TypeError):
            return data
        if isinstance(payload, dict):
            metadata = routing.route_metadata(payload.get("route_metadata") or payload)
            if metadata:
                self.last_route_metadata = metadata
        return data

    def _resolve_provider_model(
        self,
        provider: str | None = None,
        model: str | None = None,
        *,
        connection: Connection | None = None,
    ) -> tuple[str, str]:
        if self._use_account_default and not provider and not model:
            return self.resolve_default_route(connection)
        cached = self._account_default
        cached_provider = (
            cached[1][0]
            if cached and cached[0] == (connection or self._connection()) and model == cached[1][1]
            else None
        )
        effective_provider = (provider or cached_provider or self.default_provider).lower()
        effective_model = model or self.default_model
        if provider is None and isinstance(effective_model, str) and ("/" in effective_model):
            left, right = effective_model.split("/", 1)
            if left.strip() and right.strip():
                effective_provider = left.strip().lower()
                effective_model = right.strip()
        route = effective_provider, effective_model
        connection = connection or self._connection()
        requested_route = route
        route = self._route_aliases.get((connection, route), route)
        if (
            cached
            and cached[0] == connection
            and cached[1] != route
            and self._pinned_snapshot(connection, cached[1])
        ):
            raise _transport.MarketModelError({"status": 409})
        if self._use_account_default:
            connection = connection or self._connection()
            with self._default_route_lock:
                cached = self._account_default
                if (
                    cached
                    and cached[0] == connection
                    and cached[1] != route
                    and self._pinned_snapshot(connection, cached[1])
                ):
                    raise _transport.MarketModelError({"status": 409})
                if (connection, route) not in self._route_snapshots:
                    snapshot = routing.resolve_account_route(connection, _httpx_sync_client, route)
                    route = snapshot["provider"], snapshot["model"]
                    self._route_snapshots[(connection, route)] = snapshot
                    self._route_aliases[(connection, requested_route)] = route
                self._account_default = (connection, route)
        return route

    async def resolve_chat_route(
        self, provider: str | None, model: str | None, connection: Connection | None = None
    ) -> tuple[str, str]:
        return await asyncio.to_thread(
            self._resolve_provider_model, provider, model, connection=connection
        )

    def _verified_snapshot(self, connection, route):
        snapshot = self._route_snapshots.get((connection, route)) or {}
        if (
            self._use_account_default
            and "model_capabilities" not in snapshot
            and not self._pinned_snapshot(connection, route)
        ):
            # Disk snapshots contain identity only; revalidate before any model call.
            snapshot = routing.resolve_account_route(connection, _httpx_sync_client, route)
            PreparedChatRoute(connection, route, snapshot).assert_valid(connection)
            with self._default_route_lock:
                self._route_snapshots[(connection, route)] = snapshot
                self._account_default = (connection, route)
        return snapshot

    async def resolve_model_capabilities(
        self, provider: str, model: str, *, prepared_route=None
    ) -> dict[str, Any]:
        connection, route = self._connection(), (provider, model)
        snapshot = (
            self._prepare_chat_route([], provider, model, prepared=prepared_route).snapshot
            if prepared_route is not None
            else await asyncio.to_thread(self._verified_snapshot, connection, route)
        )
        capabilities = catalog.public_model_capabilities(snapshot.get("model_capabilities"))
        if not capabilities:
            value = await self._catalog_gateway(connection).read_async()
            capabilities = catalog.model_capabilities(value or {}, provider, model)
        if self._connection() != connection:
            raise _transport.MarketModelError({"status": 409})
        return capabilities

    def _catalog_cache_key(self) -> tuple[str, str]:
        return catalog.cache_key(self._connection())

    def _cached_catalog(self) -> dict[str, Any] | None:
        return self._catalog_cache().read(self._catalog_cache_key())

    def _remember_catalog(self, catalog: dict[str, Any]) -> None:
        self._catalog_cache().remember(self._catalog_cache_key(), catalog)

    def _model_vision_support_sync(self, provider: str, model: str) -> bool | None:
        value = self._catalog_gateway().read_sync()
        return _catalog_model_vision_support(value or {}, provider, model)

    async def _model_vision_support(self, provider: str, model: str) -> bool | None:
        value = await self._catalog_gateway().read_async()
        return _catalog_model_vision_support(value or {}, provider, model)

    def _prepare_messages_sync(
        self, messages: List[Dict[str, Any]], provider: str, model: str
    ) -> List[Dict[str, Any]]:
        return multimodal.prepare_sync(messages, (provider, model), self._model_vision_support_sync)

    async def _prepare_messages(
        self, messages: List[Dict[str, Any]], provider: str, model: str
    ) -> List[Dict[str, Any]]:
        return await multimodal.prepare_async(
            messages, (provider, model), self._model_vision_support
        )

    def _absorb_stream_payload(
        self,
        data: str,
        status_cb,
        pieces: list[str],
        ending: dict | None = None,
        reasoning: list[str] | None = None,
    ) -> None:
        responses.absorb_stream_payload(
            data,
            status_cb,
            pieces,
            ending,
            reasoning,
            payload_has_content=_stream_payload_has_content,
        )

    def _normalize_collected(
        self,
        pieces: list[str],
        provider,
        model,
        ending: dict,
        max_tokens: int,
        reasoning: str = "",
    ) -> Dict[str, Any]:
        return responses.normalize_collected_stream(
            pieces,
            provider,
            model,
            ending,
            max_tokens,
            reasoning,
            route=self.last_route_metadata,
            default_provider=self.default_provider,
            default_model=self.default_model,
        )

    async def chat_completion(
        self,
        messages: List[Dict[str, Any]],
        temperature: float = 0.7,
        max_tokens: int = 2000,
        provider: str | None = None,
        model: str | None = None,
        **kwargs,
    ) -> Dict[str, Any]:
        kwargs.pop("_stream_status", None)
        status_cb = kwargs.get("_processing_status")
        pieces: list[str] = []
        reasoning: list[str] = []
        ending: dict = {}
        async for data in self.stream_chat_completion(
            messages, temperature, max_tokens, provider, model, **kwargs
        ):
            self._absorb_stream_payload(data, status_cb, pieces, ending, reasoning)
        return self._normalize_collected(
            pieces, provider, model, ending, max_tokens, "".join(reasoning)
        )

    def _vision_fallback_routes(
        self, connection: Connection, primary: PreparedChatRoute
    ) -> list[PreparedChatRoute]:
        """平台视觉主路线在上游失败时，按同一账户目录选择其他可见的视觉路线。"""
        if not primary.native_vision:
            return []
        catalog_payload = self._catalog_gateway(connection).read_sync() or {}
        data = (
            catalog_payload.get("data")
            if isinstance(catalog_payload.get("data"), dict)
            else catalog_payload
        )
        providers = data.get("providers") if isinstance(data, dict) else None
        if not isinstance(providers, list):
            return []
        candidates: list[tuple[str, str]] = []
        seen_candidates = {primary.route}
        for block in providers:
            if not isinstance(block, dict):
                continue
            provider = str(block.get("provider") or "").strip().lower()
            if not provider:
                continue
            for row in block.get("models_detailed") or []:
                if not isinstance(row, dict):
                    continue
                model = str(row.get("id") or "").strip()
                if not model or (provider, model) in seen_candidates:
                    continue
                capability = row.get("capability") if isinstance(row.get("capability"), dict) else {}
                category = str(row.get("category") or "").strip().lower()
                effective = str(capability.get("effective_category") or "").strip().lower()
                if (
                    category != "vlm"
                    and effective != "vlm"
                    and _catalog_model_vision_support(catalog_payload, provider, model) is not True
                ):
                    continue
                seen_candidates.add((provider, model))
                candidates.append((provider, model))
        fallbacks: list[PreparedChatRoute] = []
        seen_routes = {primary.route}
        for provider, model in candidates:
            if len(fallbacks) >= 2:
                break
            try:
                snapshot = routing.resolve_account_route(
                    connection,
                    _httpx_sync_client,
                    route=(provider, model),
                    operation="vision",
                )
                if snapshot.get("key_source") != primary.snapshot.get("key_source"):
                    continue
                route = (str(snapshot.get("provider") or "").lower(), str(snapshot.get("model") or ""))
                if not all(route) or route in seen_routes:
                    continue
                alternative = PreparedChatRoute(connection, route, snapshot, True)
                alternative.assert_valid(connection)
            except (ValueError, httpx.HTTPError, *RECOVERABLE_ERRORS):
                continue
            seen_routes.add(route)
            fallbacks.append(alternative)
        return fallbacks

    @staticmethod
    def _stream_data_has_visible_answer(data: str) -> bool:
        """Only meta/usage frames may be followed by a safe retry before any answer text."""
        try:
            payload = json.loads(data)
        except (ValueError, TypeError):
            return True
        if not isinstance(payload, dict):
            return False
        if payload and set(payload) <= {"route_metadata", "replayed", "usage", "finish_reason"}:
            return False
        return _stream_payload_has_content(payload)

    @staticmethod
    def _is_vision_upstream_route_failure(exc: Exception) -> bool:
        """平台把上游供应商故障也包装成 403；只有这种明确故障才切换视觉备用路线。"""
        if not isinstance(exc, _transport.MarketModelError) or exc.status_code != 403:
            return False
        metadata = getattr(exc, "route_metadata", {}) or {}
        if (
            isinstance(metadata, dict)
            and metadata.get("route_state") == "failed"
            and metadata.get("provider")
            and metadata.get("model")
        ):
            # 流式接口以 HTTP 200 发送 error 事件，只保留公开路由身份。
            return True
        response = getattr(exc, "response", None)
        if response is None:
            return False
        try:
            data = response.json()
        except (ValueError, TypeError):
            return False
        detail = data.get("detail") if isinstance(data, dict) else None
        if not isinstance(detail, dict) or detail.get("route_state") != "failed":
            return False
        message = f"{detail.get('message') or ''} {detail.get('error') or ''}"
        return "模型供应商请求失败" in message

    async def stream_chat_completion(
        self,
        messages: List[Dict[str, Any]],
        temperature: float = 0.7,
        max_tokens: int = 2000,
        provider: str | None = None,
        model: str | None = None,
        **kwargs,
    ):
        guarded = "_prepared_chat_route" in kwargs
        prepared = await asyncio.to_thread(
            self._prepare_chat_route,
            messages,
            provider,
            model,
            prepared=kwargs.pop("_prepared_chat_route", None),
            connection=self._connection(),
        )
        if guarded:
            prepared.assert_valid(self._connection())
        attempts = [prepared]
        discovered = False
        while attempts:
            current = attempts.pop(0)
            emitted = False
            source = streaming.stream_async(
                current.connection,
                current.route,
                self._chat_input(current, messages, temperature, max_tokens, kwargs),
                self._stream_ports(current.connection),
            )
            try:
                with self._route_observation():
                    async with aclosing(source) as chunks:
                        async for chunk in chunks:
                            observed = self._observe_stream_payload(chunk)
                            emitted = emitted or self._stream_data_has_visible_answer(observed)
                            yield observed
                return
            except _transport.MarketModelError as exc:
                if emitted or not self._is_vision_upstream_route_failure(exc):
                    raise
                if not discovered:
                    discovered = True
                    attempts.extend(
                        await asyncio.to_thread(self._vision_fallback_routes, current.connection, current)
                    )
                if not attempts:
                    raise
                logger.warning(
                    "[Modstore] 视觉路线供应商失败，切换备用视觉模型 %s/%s -> %s/%s",
                    *current.route,
                    *attempts[0].route,
                )

    def chat_completion_sync(
        self,
        messages: List[Dict[str, Any]],
        temperature: float = 0.7,
        max_tokens: int = 2000,
        provider: str | None = None,
        model: str | None = None,
        **kwargs,
    ) -> Dict[str, Any]:
        kwargs.pop("_stream_status", None)
        status_cb = kwargs.get("_processing_status")
        pieces: list[str] = []
        reasoning: list[str] = []
        ending: dict = {}
        for data in self.stream_chat_completion_sync(
            messages, temperature, max_tokens, provider, model, **kwargs
        ):
            self._absorb_stream_payload(data, status_cb, pieces, ending, reasoning)
        return self._normalize_collected(
            pieces, provider, model, ending, max_tokens, "".join(reasoning)
        )

    def stream_chat_completion_sync(
        self,
        messages: List[Dict[str, Any]],
        temperature: float = 0.7,
        max_tokens: int = 2000,
        provider: str | None = None,
        model: str | None = None,
        **kwargs,
    ) -> Iterator[str]:
        prepared = self._prepare_chat_route(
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
                self._chat_input(current, messages, temperature, max_tokens, kwargs),
                self._stream_ports(current.connection),
            )
            try:
                with self._route_observation():
                    for data in source:
                        observed = self._observe_stream_payload(data)
                        emitted = emitted or self._stream_data_has_visible_answer(observed)
                        yield observed
                return
            except _transport.MarketModelError as exc:
                if emitted or not self._is_vision_upstream_route_failure(exc):
                    raise
                if not discovered:
                    discovered = True
                    attempts.extend(self._vision_fallback_routes(current.connection, current))
                if not attempts:
                    raise
                logger.warning(
                    "[Modstore] 视觉路线供应商失败，切换备用视觉模型 %s/%s -> %s/%s",
                    *current.route,
                    *attempts[0].route,
                )

    async def generate_image(self, body: dict[str, Any]) -> dict[str, Any]:
        from fastapi import HTTPException

        connection = self._connection()
        authentication.validate_demo_destination(connection)
        client = await self._get_client()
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

    async def get_available_providers(self) -> List[Dict[str, Any]]:
        return await account_queries.available_providers(
            self._connection(), self._get_client, logger
        )

    async def get_credential_status(self, provider: str | None = None) -> Dict[str, Any]:
        return await account_queries.credential_status(
            self._connection(), provider or self.default_provider, self._get_client
        )

    async def close(self):
        client, self._client = (self._client, None)
        self._client_loop_id = None
        if client is not None and (not client.is_closed):
            await client.aclose()

    def __repr__(self) -> str:
        configured = "✅" if self.is_configured else "❌"
        source = getattr(self, "_source", "unknown")
        token_len = len(self.auth_token or "")
        return f"<ModstorePlatformAdapter {configured} url={self.platform_url}, default={self.default_provider}/{self.default_model}, source={source}, token={'*' * min(token_len, 8)} ({token_len} chars), user={self.user_id}>"

    def authenticated_billing_connection(self) -> Connection | None:
        if self.auth_token and self.platform_url == configured_platform_url():
            return self._connection()
        return None

    def _connection(self) -> Connection:
        return Connection(
            self.platform_url, _strip_bearer_prefix(self.auth_token), self.user_id, self.timeout
        )

    def _catalog_cache(self) -> catalog.CatalogCache:
        return catalog.CatalogCache(
            _CATALOG_CACHE, _CATALOG_CACHE_LOCK, time.monotonic, _CATALOG_CACHE_TTL_SECONDS
        )

    def _catalog_gateway(self, connection: Connection | None = None) -> catalog.CatalogGateway:
        return catalog.CatalogGateway(
            connection or self._connection(),
            self._catalog_cache(),
            _httpx_sync_client,
            self._get_client,
            logger,
        )

    def _response_ports(self) -> ResponsePorts:
        return ResponsePorts(
            self._normalize_response, neuro_notify_ai_model_roundtrip, time.perf_counter, logger
        )

    def _completion_ports(self, connection: Connection) -> CompletionPorts:
        return CompletionPorts(
            lambda provider, model: self._list_chat_failover_candidates_sync(
                provider, model, connection
            ),
            self._prepare_messages_sync,
            self._prepare_messages,
            lambda **kwargs: self._post_market_chat_sync(connection=connection, **kwargs),
            self._get_client,
            is_market_chat_failoverable,
            self._response_ports(),
            _response_status_code,
        )

    def _stream_ports(self, connection: Connection) -> StreamPorts:
        return StreamPorts(
            lambda provider, model: self._list_chat_failover_candidates_sync(
                provider, model, connection
            ),
            self._prepare_messages_sync,
            self._prepare_messages,
            _httpx_sync_client,
            self._get_client,
            _iter_market_sse_data_payloads,
            _aiter_market_sse_data_payloads,
            is_market_chat_failoverable,
            _market_connect_timeout,
            _response_status_code,
            logger,
        )


def create_modstore_adapter_from_env() -> Optional[ModstorePlatformAdapter]:
    platform_url = os.environ.get("MODSTORE_PLATFORM_URL", "").strip()

    if not platform_url:
        logger.debug("未检测到 MODSTORE_PLATFORM_URL，跳过平台模式")
        return None

    return ModstorePlatformAdapter()


def create_modstore_openai_client_from_request(request: Any) -> ModstoreOpenAICompatibleClient:
    # A single HTTP turn may enter the planner, classifier and nested tools.
    # Share only within that request; the next request resolves fresh configuration.
    scope = getattr(request, "scope", None)
    cached = scope.get("xcagi.modstore_client") if isinstance(scope, dict) else None
    if isinstance(cached, ModstoreOpenAICompatibleClient):
        return cached
    client = ModstoreOpenAICompatibleClient(ModstorePlatformAdapter.from_request(request=request))
    if isinstance(scope, dict):
        scope["xcagi.modstore_client"] = client
    return client


def request_route_metadata(request: Any) -> dict[str, Any]:
    scope = getattr(request, "scope", None)
    client = scope.get("xcagi.modstore_client") if isinstance(scope, dict) else None
    if isinstance(client, ModstoreOpenAICompatibleClient):
        return dict(client.adapter.last_route_metadata)
    return {}


ModstoreProxyAdapter = ModstorePlatformAdapter
