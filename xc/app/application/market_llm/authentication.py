"""Resolve explicitly configured or account-scoped market credentials."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from logging import Logger
from typing import Any, Protocol, cast

from fastapi import Request

from app.utils.operational_errors import RECOVERABLE_ERRORS

from .protocols import Connection


class LatestToken(Protocol):
    def __call__(self, user_id: int | None = None) -> str: ...


@dataclass(frozen=True)
class SessionPorts:
    session_id: Callable[[Request], str]
    token: Callable[[str], str]
    owner: Callable[[str], int | None]
    latest: LatestToken


@dataclass(frozen=True)
class Credential:
    token: str
    source: str


def authenticated_agent_session_id(context: dict[str, Any]) -> str:
    """Resolve a live sealed actor's login session or raise the public permission error."""
    from app.db import HostSessionLocal
    from app.db.models.user import Session
    from app.infrastructure.auth.agent_mod_scope import AgentModAuthorizationError, _bound_actor
    from app.utils.time import utc_now_naive

    try:
        actor = _bound_actor(context)
    except AgentModAuthorizationError as exc:
        raise PermissionError(str(exc)) from exc
    if context.get("local_user_id") not in (None, actor.id, str(actor.id)):
        raise PermissionError("当前会话账号不匹配")
    # A runtime session_id identifies a chat, not an authenticated login.
    with HostSessionLocal() as db:
        row = db.get(Session, context["_actor_authorization"]["session_row_id"])
        if row is None or row.user_id != actor.id or row.expires_at <= utc_now_naive():
            raise PermissionError("登录会话已失效")
        return cast(str, row.session_id)


def load_session_ports() -> SessionPorts:
    from app.application.market_account import (
        _user_id_from_session,
        latest_session_market_token,
        session_id_from_request,
        session_market_token,
    )

    return SessionPorts(
        session_id_from_request,
        session_market_token,
        _user_id_from_session,
        latest_session_market_token,
    )


def _strip_bearer_prefix(value: str) -> str:
    token = (value or "").strip()
    if token.lower().startswith("bearer "):
        return token[7:].strip()
    return token


def resolve_credential(
    explicit: str,
    environment: str,
    session_id: str | None,
    request: object,
    load: Callable[[], SessionPorts],
    logger: Logger,
) -> Credential:
    if explicit:
        return Credential(explicit, "kwargs")
    # Session-bound calls must not silently inherit a process-wide env token
    # (#2619 request-model isolation).
    bound = bool(session_id or request)
    if environment and not bound:
        return Credential(environment, "env")
    if not bound:
        return Credential(environment or "", "env")
    empty = Credential("", "session")
    try:
        ports = load()
        sid = session_id or (ports.session_id(cast(Request, request)) if request else "")
        if not sid:
            return empty
        token = ports.token(sid)
        if token:
            return Credential(token, "session")
        # An unresolved session must never turn into the repository's global
        # latest-token query. Only a known owner can borrow their own token.
        owner = ports.owner(sid)
        if owner is not None:
            token = ports.latest(user_id=owner)
            if token:
                return Credential(token, "session")
    except ImportError as exc:
        logger.error("无法导入market_account模块: %s", exc)
    except RECOVERABLE_ERRORS as exc:
        logger.error("从Session获取Token失败: %s", exc, exc_info=True)
    return empty


def refresh_credential(
    session_id: str | None,
    request: object,
    load: Callable[[], SessionPorts],
    logger: Logger,
) -> str:
    try:
        ports = load()
        sid = session_id or (ports.session_id(cast(Request, request)) if request else "")
        if not sid:
            logger.warning("refresh_token_from_session: 无有效Session ID")
            return ""
        return _strip_bearer_prefix(ports.token(sid))
    except RECOVERABLE_ERRORS as exc:
        logger.error("刷新Token失败: %s", exc, exc_info=True)
        return ""


def validate_demo_destination(connection: Connection) -> None:
    try:
        from app.application.market_account import _is_local_market_base
        from app.application.surface_audit_demo_account import is_local_demo_market_token
    except ImportError:
        return
    if is_local_demo_market_token(connection.auth_token) and not _is_local_market_base(
        connection.platform_url
    ):
        raise ValueError(
            "当前会话为本地演示令牌，无法调用官网 LLM。请设置 XCAGI_USE_REMOTE_MARKET=1 重启后端并重新登录。"
        )
