"""企业 Mod 权益：宿主桥接始终可用，客户 Mod 仅对绑定市场账号可见。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import threading
import time
import weakref
from contextlib import contextmanager
from contextvars import Context, ContextVar
from dataclasses import dataclass
from typing import Any

from app.enterprise.market_entitlement_client import (
    _market_user_id_from_access_token,
    fetch_entitled_client_mod_ids_for_market_user,
    fetch_entitled_client_mod_ids_from_market,
    parse_mod_ids_from_market_payload,
)
from app.mod_sdk.industry_mod_aliases import is_retired_runtime_mod_id
from app.mod_sdk.platform_shell import PROTECTED_CLIENT_MOD_IDS
from app.mod_sdk.product_skus import bundled_mod_ids_for_sku, resolve_product_sku
from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)
RECOVERABLE_IMPORT_ERRORS = (ImportError, AttributeError, *RECOVERABLE_ERRORS)

# 进程内缓存：登录成功后由 legacy_auth 写入；登出清空
_cached_market_user_id: int | None = None
_cached_market_username: str = ""
_cached_entitled_client_mod_ids: set[str] | None = None
_cached_account_kind: str = "enterprise"
_cached_market_is_admin: bool = False
_MAX_ENTITLEMENT_SYNC_SESSIONS = 512
_entitlement_sync_at_by_session: dict[str, float] = {}
_reloaded_entitlement_ids_by_session: dict[str, bytes] = {}
_sync_tracking_lock = threading.RLock()
_sync_cleanup_handle: asyncio.TimerHandle | None = None
_sync_cleanup_loop: asyncio.AbstractEventLoop | None = None
_sync_cleanup_pending = False
_sync_cleanup_deadline: float | None = None


class _SessionSyncLock(asyncio.Lock):
    retired = False


_session_sync_locks: weakref.WeakValueDictionary[str, _SessionSyncLock] = (
    weakref.WeakValueDictionary()
)


@dataclass
class _SessionSyncFrame:
    session_id: str
    lock: _SessionSyncLock
    identity: tuple[Any, ...] | None = None


_active_sync_frame: ContextVar[_SessionSyncFrame | None] = ContextVar(
    "active_entitlement_sync", default=None
)


@dataclass(frozen=True)
class _EntitlementState:
    user_id: int | None = None
    username: str = ""
    mod_ids: frozenset[str] = frozenset()
    account_kind: str = "enterprise"
    is_admin: bool = False


_request_entitlements: ContextVar[_EntitlementState | None] = ContextVar(
    "request_entitlements", default=None
)


_personal_plan_request: ContextVar[bool] = ContextVar("personal_plan_request", default=False)

PERSONAL_MOD_INSTALL_DENIED = "个人免费版不支持安装或更新 Mod，请开通企业软件及相应业务授权。"


def personal_mod_install_blocked() -> bool:
    """Software SKU and authenticated personal-plan scope are independent vetoes."""
    return (
        resolve_product_sku() == "personal"
        or _personal_plan_request.get()
        or _current_entitlements().account_kind == "personal"
    )


def session_has_personal_plan(session_id: str) -> bool:
    from sqlalchemy import or_

    from app.db.models.user import Session as UserSession
    from app.db.models.user import User
    from app.infrastructure.billing.saas_plans import PERSONAL_PLAN_ID
    from app.security.web_jwt import resolve_user_from_web_jwt
    from app.utils.time import utc_now_naive

    with _session_row_db_context() as db:
        personal = (
            db.query(UserSession.id)
            .join(User, User.id == UserSession.user_id)
            .filter(
                UserSession.session_id == session_id,
                UserSession.expires_at > utc_now_naive(),
                or_(
                    User.account_tier == "personal",
                    User.tier == "personal",
                    User.account_license_plan_id == PERSONAL_PLAN_ID,
                ),
            )
            .first()
            is not None
        )
    if personal:
        return True
    user = resolve_user_from_web_jwt(session_id)
    if user is not None:
        return _user_has_personal_plan(user)
    return mobile_token_has_personal_plan(session_id)


def _user_has_personal_plan(user: Any) -> bool:
    from app.infrastructure.billing.saas_plans import PERSONAL_PLAN_ID

    return (
        getattr(user, "account_tier", None) == "personal"
        or getattr(user, "tier", None) == "personal"
        or getattr(user, "account_license_plan_id", None) == PERSONAL_PLAN_ID
    )


def mobile_token_has_personal_plan(token: str) -> bool:
    from app.db.models.user import User
    from app.fastapi_routes.mobile_auth_support import mobile_user_from_jwt_payload
    from app.security.mobile_jwt import verify_mobile_jwt

    # A valid mobile access token can identify a host user without a local
    # session row. This is only a plan veto, never a new authentication grant.
    payload = verify_mobile_jwt(token) or {}
    try:
        legacy = mobile_user_from_jwt_payload(payload) if payload.get("typ") is None else None
        uid = (
            int(payload.get("user_id") or 0)
            if payload.get("typ") == "access"
            else (legacy.id if legacy is not None else 0)
        )
    except (TypeError, ValueError):
        return False
    if uid > 0:
        with _session_row_db_context() as db:
            user = db.get(User, uid)
            return bool(user and user.is_active and _user_has_personal_plan(user))
    return False


@contextmanager
def request_entitlement_scope(*, personal_plan: bool = False):
    """Start each HTTP request without inheriting another account's rights."""
    token = _request_entitlements.set(_EntitlementState())
    personal_token = _personal_plan_request.set(personal_plan)
    try:
        yield
    finally:
        _request_entitlements.reset(token)
        _personal_plan_request.reset(personal_token)


def _current_entitlements() -> _EntitlementState:
    scoped = _request_entitlements.get()
    if scoped is not None:
        return scoped
    # Preserve non-request startup/desktop compatibility. HTTP never falls back.
    return _EntitlementState(
        _cached_market_user_id,
        _cached_market_username,
        frozenset(_cached_entitled_client_mod_ids or ()),
        _cached_account_kind,
        _cached_market_is_admin,
    )


def _entitlement_sync_ttl_seconds() -> float:
    try:
        value = float(os.getenv("XCAGI_ENTITLEMENT_SYNC_TTL_SECONDS", "300"))
        return max(0.0, value) if math.isfinite(value) else 300.0
    except ValueError:
        return 300.0


def _entitlement_tracking_lifetime_seconds() -> float:
    # Keep only bounded bookkeeping through a normal refresh boundary; the
    # authorization freshness check continues to use the original TTL.
    ttl = _entitlement_sync_ttl_seconds()
    return max(1.0, ttl + min(ttl, 300.0))


def _entitlement_fingerprint(ids: set[str]) -> bytes:
    digest = hashlib.sha256()
    for mod_id in sorted(ids):
        data = mod_id.encode("utf-8", errors="surrogatepass")
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)
    return digest.digest()


def _prune_sync_tracking(now: float) -> None:
    # Refresh order is timestamp order. Only expired heads are visited, never
    # all live sessions on each request. Fingerprints contain no grant payload.
    lifetime = _entitlement_tracking_lifetime_seconds()
    while _entitlement_sync_at_by_session:
        sid = next(iter(_entitlement_sync_at_by_session))
        if now - _entitlement_sync_at_by_session[sid] < lifetime:
            break
        _entitlement_sync_at_by_session.pop(sid, None)
        _reloaded_entitlement_ids_by_session.pop(sid, None)


def _run_sync_cleanup() -> None:
    global _sync_cleanup_handle, _sync_cleanup_deadline
    with _sync_tracking_lock:
        _sync_cleanup_handle = None
        _sync_cleanup_deadline = None
        _prune_sync_tracking(time.monotonic())
        _schedule_sync_cleanup()


def _reschedule_sync_cleanup() -> None:
    global _sync_cleanup_pending
    with _sync_tracking_lock:
        _sync_cleanup_pending = False
        _prune_sync_tracking(time.monotonic())
        _schedule_sync_cleanup()


def _schedule_sync_cleanup() -> None:
    """One housekeeping callback on the host's existing event loop."""
    global _sync_cleanup_handle, _sync_cleanup_loop, _sync_cleanup_pending, _sync_cleanup_deadline
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = _sync_cleanup_loop
        if (
            loop is not None
            and loop.is_running()
            and not loop.is_closed()
            and not _sync_cleanup_pending
        ):
            _sync_cleanup_pending = True
            try:
                loop.call_soon_threadsafe(_reschedule_sync_cleanup, context=Context())
            except RuntimeError:
                _sync_cleanup_pending = False
        return
    if _sync_cleanup_loop is not loop:
        if _sync_cleanup_handle is not None:
            _sync_cleanup_handle.cancel()
        _sync_cleanup_handle = None
        _sync_cleanup_deadline = None
        _sync_cleanup_loop = loop
        _sync_cleanup_pending = False
    if not _entitlement_sync_at_by_session:
        # Keep at most one already-scheduled callback through logout/login
        # bursts instead of accumulating cancelled handles in the loop heap.
        if _sync_cleanup_handle is None:
            _sync_cleanup_loop = None
        return
    first = next(iter(_entitlement_sync_at_by_session.values()))
    deadline = first + _entitlement_tracking_lifetime_seconds()
    delay = max(0.0, deadline - time.monotonic())
    if (
        _sync_cleanup_handle is None
        or _sync_cleanup_handle.cancelled()
        or _sync_cleanup_deadline is None
        or deadline < _sync_cleanup_deadline
    ):
        if _sync_cleanup_handle is not None:
            _sync_cleanup_handle.cancel()
        _sync_cleanup_deadline = deadline
        _sync_cleanup_handle = loop.call_later(delay, _run_sync_cleanup, context=Context())


def forget_session_entitlement_sync(session_id: str) -> None:
    """Forget only a confirmed retired session and fence its in-flight refresh."""
    sid = (session_id or "").strip()
    if not sid:
        return
    with _sync_tracking_lock:
        frame = _active_sync_frame.get()
        if frame is not None and frame.session_id == sid:
            frame.lock.retired = True
            if _session_sync_locks.get(sid) is not frame.lock:
                return  # Late cleanup cannot retire a replacement refresh.
        lock = _session_sync_locks.pop(sid, None)
        if lock is not None:
            lock.retired = True
        _entitlement_sync_at_by_session.pop(sid, None)
        _reloaded_entitlement_ids_by_session.pop(sid, None)
        _schedule_sync_cleanup()


def clear_entitlement_sync_tracking() -> None:
    """Host shutdown/global reset only; durable grants and history are untouched."""
    global _sync_cleanup_handle, _sync_cleanup_loop, _sync_cleanup_pending, _sync_cleanup_deadline
    with _sync_tracking_lock:
        for lock in list(_session_sync_locks.values()):
            lock.retired = True
        _session_sync_locks.clear()
        _entitlement_sync_at_by_session.clear()
        _reloaded_entitlement_ids_by_session.clear()
        if _sync_cleanup_handle is not None:
            _sync_cleanup_handle.cancel()
        _sync_cleanup_handle = None
        _sync_cleanup_loop = None
        _sync_cleanup_pending = False
        _sync_cleanup_deadline = None


def _record_entitlement_sync(sid: str, fingerprint: bytes | None = None) -> None:
    with _sync_tracking_lock:
        frame = _active_sync_frame.get()
        if frame is not None and frame.lock.retired:
            return
        _prune_sync_tracking(time.monotonic())
        _entitlement_sync_at_by_session.pop(sid, None)
        _entitlement_sync_at_by_session[sid] = time.monotonic()
        if fingerprint is not None:
            _reloaded_entitlement_ids_by_session[sid] = fingerprint
        while len(_entitlement_sync_at_by_session) > _MAX_ENTITLEMENT_SYNC_SESSIONS:
            oldest = next(iter(_entitlement_sync_at_by_session))
            _entitlement_sync_at_by_session.pop(oldest, None)
            _reloaded_entitlement_ids_by_session.pop(oldest, None)
        _schedule_sync_cleanup()


def is_client_mod_id(mod_id: str) -> bool:
    mid = (mod_id or "").strip()
    return mid in PROTECTED_CLIENT_MOD_IDS


def host_mod_ids_for_enterprise() -> frozenset[str]:
    return frozenset(bundled_mod_ids_for_sku("enterprise"))


def enterprise_mod_filter_active() -> bool:
    return resolve_product_sku() == "enterprise"


def get_cached_entitled_client_mod_ids() -> set[str] | None:
    """None 表示非企业版或未登录绑定；set 表示允许加载/展示的客户 Mod id。"""
    if not enterprise_mod_filter_active():
        return None
    return set(_current_entitlements().mod_ids)


def get_cached_market_identity() -> tuple[int | None, str]:
    state = _current_entitlements()
    return state.user_id, state.username


def clear_session_entitlements(session_id: str | None = None) -> None:
    global _cached_market_user_id, _cached_market_username, _cached_entitled_client_mod_ids
    global _cached_account_kind, _cached_market_is_admin
    if session_id is not None:
        forget_session_entitlement_sync(session_id)
    if _request_entitlements.get() is not None:
        _request_entitlements.set(_EntitlementState())
        return
    _cached_market_user_id = None
    _cached_market_username = ""
    _cached_entitled_client_mod_ids = None
    _cached_account_kind = "enterprise"
    _cached_market_is_admin = False
    if session_id is None:
        clear_entitlement_sync_tracking()


def set_session_entitlements(
    *,
    market_user_id: int | None,
    market_username: str,
    entitled_client_mod_ids: set[str],
    account_kind: str = "enterprise",
    market_is_admin: bool = False,
) -> None:
    global _cached_market_user_id, _cached_market_username, _cached_entitled_client_mod_ids
    global _cached_account_kind, _cached_market_is_admin
    if _request_entitlements.get() is not None:
        _request_entitlements.set(
            _EntitlementState(
                market_user_id,
                (market_username or "").strip(),
                frozenset(entitled_client_mod_ids),
                (account_kind or "enterprise").strip() or "enterprise",
                bool(market_is_admin),
            )
        )
        return
    _cached_market_user_id = market_user_id
    _cached_market_username = (market_username or "").strip()
    _cached_entitled_client_mod_ids = set(entitled_client_mod_ids)
    _cached_account_kind = (account_kind or "enterprise").strip() or "enterprise"
    _cached_market_is_admin = bool(market_is_admin)


def _session_row_db_context():
    from app.db import session as session_module

    get_host_db = getattr(session_module, "get_host_db", None)
    get_db = getattr(session_module, "get_db", None)
    if callable(get_host_db) and (
        hasattr(get_host_db, "mock_calls")
        or getattr(get_host_db, "__module__", "") != "app.db.session"
    ):
        return get_host_db()
    if callable(get_db) and (
        hasattr(get_db, "mock_calls") or getattr(get_db, "__module__", "") != "app.db.session"
    ):
        return get_db()
    if callable(get_host_db):
        return get_host_db()
    return get_db()


def _session_sync_identity(sid: str) -> tuple[Any, ...] | None:
    """Fence a real durable session without retaining its grants or credentials."""
    try:
        from app.db.models.user import Session as UserSession
        from app.infrastructure.session.session_manager import session_has_expired

        with _session_row_db_context() as db:
            row = db.query(UserSession).filter(UserSession.session_id == sid).first()
            if row is None:
                return None
            valid = bool(row.user and row.user.is_active) and not session_has_expired(db, row)
            return (valid, row.id, row.user_id, row.created_at)
    except RECOVERABLE_ERRORS:
        # The original token resolver/restore remain the authorization boundary
        # for callers without a durable local row, including legacy callers.
        return None


def _session_sync_is_current() -> bool:
    frame = _active_sync_frame.get()
    if frame is None:
        return True
    with _sync_tracking_lock:
        if frame.lock.retired:
            return False
    if frame.identity is not None:
        if not frame.identity[0] or _session_sync_identity(frame.session_id) != frame.identity:
            return False
    with _sync_tracking_lock:
        return not frame.lock.retired


def is_admin_account_session() -> bool:
    state = _current_entitlements()
    return state.account_kind == "admin" and state.is_admin


def is_mod_visible_for_enterprise(mod_id: str) -> bool:
    """企业版下是否允许暴露/加载该 Mod。"""
    mid = (mod_id or "").strip()
    if (
        not mid
        or _personal_plan_request.get()
        or _current_entitlements().account_kind == "personal"
    ):
        return False
    if resolve_product_sku() == "personal":
        from app.mod_sdk.product_skus import is_mod_blocked_for_sku

        return not is_mod_blocked_for_sku(mid, "personal")
    if not enterprise_mod_filter_active():
        return True
    if not is_client_mod_id(mid):
        return True
    if is_retired_runtime_mod_id(mid):
        return False
    # 开放引导行业包(coating-industry / attendance-industry 等随产品分发的中性行业 Mod)
    # 属于 onboarding 开放目录，企业版下始终可见，不与"已购客户 Mod 权益"挂钩。
    try:
        from app.mod_sdk.industry_seed import open_industry_seed_mod_ids

        if mid in set(open_industry_seed_mod_ids()):
            return True
    except RECOVERABLE_ERRORS:
        logger.debug("open onboarding industry visibility check skipped", exc_info=True)
    if is_admin_account_session():
        return True
    try:
        from app.mod_sdk.client_primary_erp import client_primary_mod_on_disk_visible

        if client_primary_mod_on_disk_visible(mid):
            return True
    except RECOVERABLE_ERRORS:
        logger.debug("client primary mod disk visibility check skipped", exc_info=True)
    entitled = get_cached_entitled_client_mod_ids()
    if entitled is None:
        return False
    if mid in entitled:
        return True
    try:
        from app.mod_sdk.industry_mod_aliases import canonical_mod_id

        canonical = canonical_mod_id(mid)
        if canonical and canonical == mid and canonical in {canonical_mod_id(x) for x in entitled}:
            return True
    except RECOVERABLE_ERRORS:
        logger.debug("enterprise entitlement alias check skipped", exc_info=True)
    return False


def filter_mod_rows_for_enterprise(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not enterprise_mod_filter_active():
        return rows
    return [r for r in rows if is_mod_visible_for_enterprise(str(r.get("id") or ""))]


def filter_mod_id_list_for_enterprise(mod_ids: list[str]) -> list[str]:
    if not enterprise_mod_filter_active():
        return mod_ids
    return [m for m in mod_ids if is_mod_visible_for_enterprise(m)]


def _parse_mod_ids_from_market_payload(payload: Any) -> set[str]:
    return parse_mod_ids_from_market_payload(payload, is_client_mod_id=is_client_mod_id)


async def refresh_session_entitlements_from_market(
    *,
    market_token: str,
    market_user_id: int | None = None,
    market_username: str = "",
    session_id: str = "",
) -> set[str]:
    account_kind = "enterprise"
    market_is_admin = False
    imp_uid: int | None = None
    sid = (session_id or "").strip()
    if sid and session_has_personal_plan(sid):
        set_session_entitlements(
            market_user_id=market_user_id,
            market_username=market_username,
            entitled_client_mod_ids=set(),
        )
        return set()
    if sid:
        try:
            from app.application.session_account_meta import load_session_account_meta

            meta = load_session_account_meta(sid) or {}
            account_kind = str(meta.get("account_kind") or "enterprise")
            market_is_admin = bool(meta.get("market_is_admin"))
            if market_user_id is None and meta.get("market_user_id") is not None:
                market_user_id = int(meta["market_user_id"])
            imp = meta.get("impersonating_market_user_id")
            if imp is not None:
                imp_uid = int(imp)
        except RECOVERABLE_ERRORS:
            pass

    if market_user_id is None:
        market_user_id = _market_user_id_from_access_token(market_token)

    if account_kind == "admin" and market_is_admin and imp_uid is not None:
        client_ids = await fetch_entitled_client_mod_ids_for_market_user(market_token, imp_uid)
    elif account_kind == "admin" and market_is_admin:
        client_ids = set(PROTECTED_CLIENT_MOD_IDS)
    else:
        client_ids = await fetch_entitled_client_mod_ids_from_market(market_token)

    client_ids = _augment_entitled_for_username(market_username, client_ids)

    set_session_entitlements(
        market_user_id=market_user_id,
        market_username=market_username,
        entitled_client_mod_ids=client_ids,
        account_kind=account_kind,
        market_is_admin=market_is_admin,
    )
    return client_ids


def persist_entitlements_to_session_row(session_id: str, client_ids: set[str]) -> bool:
    """写入 sessions 表，便于重启后仍知 market 身份（客户 Mod 列表仍须重新拉取或缓存 JSON）。"""
    sid = (session_id or "").strip()
    if not sid:
        return False
    try:
        from app.db.models.user import Session as UserSession

        with _session_row_db_context() as db:
            row = db.query(UserSession).filter(UserSession.session_id == sid).first()
            if row is None:
                return False
            identity = _current_entitlements().user_id
            payload: dict[str, Any] = {
                "entitled_mod_ids_json": json.dumps(sorted(client_ids), ensure_ascii=False)
            }
            if identity is not None:
                payload["market_user_id"] = identity
            frame = _active_sync_frame.get()
            if frame is not None:
                from app.infrastructure.session.session_manager import session_has_expired

                if frame.lock.retired or session_has_expired(db, row):
                    return False
                if (
                    frame.identity is not None
                    and (True, row.id, row.user_id, row.created_at) != frame.identity
                ):
                    return False
                count = (
                    db.query(UserSession)
                    .filter(
                        UserSession.id == row.id,
                        UserSession.session_id == sid,
                        UserSession.user_id == row.user_id,
                        UserSession.created_at == row.created_at,
                        UserSession.expires_at == row.expires_at,
                        UserSession.verified_trial_expires_at == row.verified_trial_expires_at,
                    )
                    .update(payload, synchronize_session=False)
                )
                if count != 1:
                    return False
            else:
                for name, value in payload.items():
                    setattr(row, name, value)
            db.commit()
            return True
    except RECOVERABLE_ERRORS:
        logger.exception("persist_entitlements_to_session_row failed")
        return False


def restore_entitlements_from_session_row(session_id: str) -> bool:
    sid = (session_id or "").strip()
    if not sid or not enterprise_mod_filter_active():
        return False
    try:
        from app.db.models.user import Session as UserSession
        from app.infrastructure.session.session_manager import session_has_expired
        from app.utils.time import utc_now_naive

        with _session_row_db_context() as db:
            row = (
                db.query(UserSession)
                .filter(
                    UserSession.session_id == sid,
                    UserSession.expires_at > utc_now_naive(),
                )
                .first()
            )
            if (
                row is None
                or session_has_expired(db, row)
                or not row.user
                or not row.user.is_active
            ):
                clear_session_entitlements(sid)
                return False
            mid = getattr(row, "market_user_id", None)
            raw = getattr(row, "entitled_mod_ids_json", None) or "[]"
            ids = {str(x) for x in json.loads(raw) if str(x).strip()}
            account_kind = str(getattr(row, "account_kind", None) or "enterprise")
            market_is_admin = bool(getattr(row, "market_is_admin", False))
            set_session_entitlements(
                market_user_id=int(mid) if mid is not None else None,
                market_username=str(getattr(row, "impersonating_username", None) or ""),
                entitled_client_mod_ids=ids,
                account_kind=account_kind,
                market_is_admin=market_is_admin,
            )
            return True
    except RECOVERABLE_ERRORS:
        logger.exception("restore_entitlements_from_session_row failed")
        return False


def _session_username_for_entitlements(session_id: str) -> str:
    sid = (session_id or "").strip()
    if not sid:
        return ""
    try:
        from app.application.session_account_meta import load_session_account_meta

        meta = load_session_account_meta(sid) or {}
        imp = str(meta.get("impersonating_username") or "").strip()
        if imp:
            return imp
    except RECOVERABLE_ERRORS:
        pass
    try:
        from app.domain.shared_services.session_service import SessionService

        info = SessionService().validate_session(sid)
        username: str | None = None
        if info is None:
            pass
        elif isinstance(info, dict):
            username = info.get("username")
        else:
            username = getattr(info, "username", None)
        if username:
            return str(username).strip()
    except RECOVERABLE_ERRORS:
        pass
    return ""


def _augment_entitled_for_username(username: str, current: set[str] | None) -> set[str]:
    from app.enterprise.account_mod_binding import (
        augment_entitled_client_mod_ids_for_username,
    )

    return augment_entitled_client_mod_ids_for_username(username, current)


async def sync_entitlements_for_session(session_id: str, *, force: bool = False) -> set[str]:
    """企业版：优先用修茈市场 token 刷新 user_mods 权益；失败则回退 session 行缓存。"""
    sid = (session_id or "").strip()
    if not sid or not enterprise_mod_filter_active():
        return set()
    with _sync_tracking_lock:
        _schedule_sync_cleanup()
        lock = _session_sync_locks.get(sid)
        if lock is None:
            lock = _session_sync_locks[sid] = _SessionSyncLock()
    async with lock:
        token = _active_sync_frame.set(_SessionSyncFrame(sid, lock))
        try:
            if lock.retired:
                clear_session_entitlements(sid)
                return set()
            result = await _sync_entitlements_for_session(sid, force=force)
            if not _session_sync_is_current():
                clear_session_entitlements(sid)
                return set()
            return result
        finally:
            _active_sync_frame.reset(token)


async def _sync_entitlements_for_session(session_id: str, *, force: bool = False) -> set[str]:
    if _personal_plan_request.get() or not enterprise_mod_filter_active():
        return set()
    sid = (session_id or "").strip()
    if not sid:
        return set()
    from app.db.bootstrap.guarded import enabled

    if enabled():
        # Existing-only serving does not refresh market/account grants or reload
        # Mods. Read this session's durable grants, not another account's cache.
        if not restore_entitlements_from_session_row(sid):
            clear_session_entitlements(sid)
            return set()
        return set(get_cached_entitled_client_mod_ids() or set())
    cached_now = get_cached_entitled_client_mod_ids()
    with _sync_tracking_lock:
        last_sync = _entitlement_sync_at_by_session.get(sid, 0.0)
    if (
        not force
        and cached_now is not None
        and last_sync > 0
        and time.monotonic() - last_sync < _entitlement_sync_ttl_seconds()
    ):
        # The TTL belongs to this session; the process cache may belong to the
        # last account that made a request. Reload this session before reuse.
        if not restore_entitlements_from_session_row(sid):
            clear_session_entitlements(sid)
            return set()
        return set(get_cached_entitled_client_mod_ids() or set())
    frame = _active_sync_frame.get()
    if frame is not None:
        frame.identity = _session_sync_identity(sid)
        if frame.identity is not None and not frame.identity[0]:
            clear_session_entitlements(sid)
            return set()
    try:
        from app.application.market_account import resolve_valid_market_access_token

        tok = await resolve_valid_market_access_token(sid)
        if not _session_sync_is_current():
            clear_session_entitlements(sid)
            return set()
        local_username = _session_username_for_entitlements(sid)
        if tok:
            client_ids = await refresh_session_entitlements_from_market(
                market_token=tok,
                market_username=local_username,
                session_id=sid,
            )
            client_ids = _augment_entitled_for_username(local_username, client_ids)
            if not _session_sync_is_current():
                clear_session_entitlements(sid)
                return set()
            set_session_entitlements(
                market_user_id=_current_entitlements().user_id,
                market_username=local_username or _current_entitlements().username,
                entitled_client_mod_ids=client_ids,
                account_kind=_current_entitlements().account_kind,
                market_is_admin=_current_entitlements().is_admin,
            )
            if persist_entitlements_to_session_row(sid, client_ids) is False:
                if not restore_entitlements_from_session_row(sid):
                    clear_session_entitlements(sid)
                    return set()
                return set(get_cached_entitled_client_mod_ids() or set())
            entitlement_fingerprint = _entitlement_fingerprint(client_ids)
            with _sync_tracking_lock:
                previous_fingerprint = _reloaded_entitlement_ids_by_session.get(sid)
            reloaded = True
            if previous_fingerprint != entitlement_fingerprint:
                reloaded = await reload_enterprise_mods_after_login()
            if not _session_sync_is_current():
                clear_session_entitlements(sid)
                return set()
            if reloaded is True:
                _record_entitlement_sync(sid, entitlement_fingerprint)
            else:
                # Partial loading is not an applied-route receipt. Forget the
                # old fingerprint too: a failed change may have touched routes.
                # Keep the durable grants and active session lock, so the next
                # normal request can retry instead of treating this as logout.
                with _sync_tracking_lock:
                    _entitlement_sync_at_by_session.pop(sid, None)
                    _reloaded_entitlement_ids_by_session.pop(sid, None)
                    _schedule_sync_cleanup()
            return client_ids
        if not restore_entitlements_from_session_row(sid):
            clear_session_entitlements(sid)
            return set()
        cached = _augment_entitled_for_username(
            local_username, get_cached_entitled_client_mod_ids() or set()
        )
        if cached:
            set_session_entitlements(
                market_user_id=_current_entitlements().user_id,
                market_username=local_username or _current_entitlements().username,
                entitled_client_mod_ids=cached,
                account_kind=_current_entitlements().account_kind,
                market_is_admin=_current_entitlements().is_admin,
            )
        _record_entitlement_sync(sid)
        return cached
    except RECOVERABLE_ERRORS:
        logger.exception("sync_entitlements_for_session failed")
        if not restore_entitlements_from_session_row(sid):
            clear_session_entitlements(sid)
            return set()
        local_username = _session_username_for_entitlements(sid)
        cached = _augment_entitled_for_username(
            local_username, get_cached_entitled_client_mod_ids() or set()
        )
        _record_entitlement_sync(sid)
        return cached


async def reload_enterprise_mods_after_login() -> bool:
    """登录后按 entitlement 重新加载 Mod（避免启动时加载了全部客户 Mod）。"""
    if not enterprise_mod_filter_active():
        return True
    try:
        from app.fastapi_app import get_fastapi_app
        from app.infrastructure.mods.mod_manager import (
            get_mod_manager,
            load_mod_routes,
            mount_entitled_client_mod_api_routes,
        )

        mm = get_mod_manager()
        mm.load_all_mods()
        app = get_fastapi_app()
        load_mod_routes(app, mm)
        mount_entitled_client_mod_api_routes(app)
        return True
    except RECOVERABLE_ERRORS:
        logger.exception("reload_enterprise_mods_after_login failed")
        return False


async def sync_entitlements_from_request(request) -> None:
    """已登录会话在拉 Mod/引导 catalog 前同步市场权益。"""
    if not enterprise_mod_filter_active():
        return
    try:
        from app.infrastructure.auth.dependencies import session_id_from_request

        sid = session_id_from_request(request)
        if sid:
            await sync_entitlements_for_session(sid)
    except RECOVERABLE_ERRORS:
        logger.exception("sync_entitlements_from_request failed")
