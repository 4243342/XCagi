"""Explicit, revocable loopback grants for the 客来来 product module."""

from __future__ import annotations

import json
import os
import re
import secrets
import tempfile
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from app.desktop_runtime.desktop_runtime_paths import ensure_desktop_dirs
from app.domain.browser_policy import canonical_origin
from app.domain.shared_services import kellai_credentials as credentials
from app.mod_sdk.audit import write_audit_event
from app.utils.path_io.json_records import canonical_digest as evidence_hash
from app.utils.process_lock import exclusive_file_lock

PAIRING_TTL_MINUTES = 15
ALLOWED_SCOPES: tuple[dict[str, str], ...] = (
    {
        "id": "customer_profiles.read",
        "label": "读取客户档案",
        "description": "让 XCMAX AI 识别客户名称、来源、阶段和跟进摘要。",
    },
    {
        "id": "customer_conversations.read",
        "label": "读取客户会话",
        "description": "让 XCMAX AI 基于客来来中的客户消息生成建议。",
    },
    {
        "id": "channels.read",
        "label": "读取渠道连接与能力",
        "description": "读取客来来渠道的连接状态和实际收发能力，不读取渠道密钥。",
    },
    {
        "id": "messages.send",
        "label": "人工确认后发送消息",
        "description": "允许当前 XCMAX 账号向已授权客户发送消息，并查询发送回执；解除绑定立即停止后续发送。",
    },
)
DEFAULT_SCOPES = ("customer_profiles.read", "customer_conversations.read")
_SCOPE_IDS = frozenset(scope["id"] for scope in ALLOWED_SCOPES)


@contextmanager
def _locked():
    with exclusive_file_lock(str(_store_path()) + ".lock", blocking=True, reject_symlink=True):
        yield


def _audit(connection, action: str, outcome: str, scope: str = "") -> bool:
    return write_audit_event(
        connection.get("xcmax_user_id"),
        "kellai_credential_" + action,
        {
            "connection_id": str(connection.get("connection_id") or ""),
            "tenant_id": str(connection.get("xcmax_tenant_id") or ""),
            "scope": scope,
            "outcome": outcome,
        },
    )


def _audit_required(connection, action: str, outcome: str, scope: str = "") -> None:
    if not _audit(connection, action, outcome, scope):
        raise credentials.KellaiCredentialError("客来来凭据审计未确认")


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(value: datetime | None = None) -> str:
    return (value or _now()).isoformat()


def _store_path() -> Path:
    root = ensure_desktop_dirs(os.environ.get("XCAGI_DATA_DIR"))["root"]
    path = root / "config" / "kellai-binding.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _read() -> dict[str, Any]:
    path = _store_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"version": 2, "pending": None, "connection": None}
    except (OSError, ValueError):
        raise credentials.KellaiCredentialError("客来来绑定记录不可读") from None
    if not isinstance(raw, dict) or raw.get("version", 1) not in (1, 2):
        raise credentials.KellaiCredentialError("客来来绑定记录格式无效")
    for name, field in (("connection", "connection_id"), ("pending", "request_id")):
        entry = raw.get(name)
        if entry is not None and not (
            isinstance(entry, dict) and isinstance(entry.get(field), str) and entry[field]
        ):
            raise credentials.KellaiCredentialError("客来来绑定身份无效")
    cleanup = raw.get("credential_cleanup", [])
    if not isinstance(cleanup, list) or any(
        not isinstance(ref, str) or len(ref) != 64 for ref in cleanup
    ):
        raise credentials.KellaiCredentialError("客来来凭据清理记录无效")
    return raw


def _write(value: dict[str, Any]) -> None:
    path = _store_path()
    _secure(value, rewrite=False)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".kellai-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        if os.name == "posix":
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        Path(name).unlink(missing_ok=True)


def _secure(state, *, rewrite=True):
    changed = False
    for item, identity, key, ref_key, prefix in (
        (state.get("connection"), "connection_id", "access_token", "credential_ref", ""),
        (state.get("pending"), "request_id", "authorization_secret", "pairing_ref", "pairing:"),
    ):
        if not item:
            continue
        expected = credentials.reference(prefix + str(item[identity]))
        if key in item:
            if not isinstance(item[key], str) or not item[key]:
                raise credentials.KellaiCredentialError("客来来凭据记录格式无效")
            # Use deterministic refs so a failed metadata write is safe to retry.
            credentials.put(expected, item[key])
            if key == "access_token":
                _audit_required(item, "migration", "keyring_copy_verified")
            item[ref_key] = expected
            del item[key]
            changed = True
        if item.get(ref_key) != expected:
            raise credentials.KellaiCredentialError("客来来凭据引用无效")
    if changed:
        state["version"] = 2
        if rewrite:
            _write(state)


def _prepare(state, ref, secret):
    # A crash between the keyring and metadata commits leaves a cleanup
    # reference even when the new grant has never become active.
    pending = state.setdefault("credential_cleanup", [])
    if ref not in pending:
        pending.append(ref)
    _write(state)
    credentials.put(ref, secret)
    pending.remove(ref)


def _discard_pairing(state):
    pairing = state.get("pending")
    if pairing:
        ref = credentials.reference("pairing:" + str(pairing["request_id"]))
        pending = state.setdefault("credential_cleanup", [])
        if ref not in pending:
            pending.append(ref)
        state["pending"] = None


def _retire(state, connection):
    if connection:
        ref = credentials.reference(str(connection["connection_id"]))
        pending = state.setdefault("credential_cleanup", [])
        if ref not in pending:
            pending.append(ref)


def _cleanup(state) -> bool:
    pending = state.get("credential_cleanup", [])
    for ref in list(pending):
        try:
            credentials.delete(ref)
        except credentials.KellaiCredentialError:
            return False
        pending.remove(ref)
        _write(state)
    return True


def _pending_is_valid(pending: Any) -> bool:
    if not isinstance(pending, dict):
        return False
    try:
        return datetime.fromisoformat(str(pending.get("expires_at") or "")) > _now()
    except ValueError:
        return False


def _public_connection(connection: Any) -> dict[str, Any] | None:
    if not isinstance(connection, dict):
        return None
    return {
        "connection_id": str(connection.get("connection_id") or ""),
        "source": "kellai",
        "authorized_scopes": list(connection.get("authorized_scopes") or []),
        "connected_at": str(connection.get("connected_at") or ""),
        "authorized_by": connection.get("authorized_by")
        if isinstance(connection.get("authorized_by"), dict)
        else {},
        "source_name": "客来来客户 IM",
    }


def status() -> dict[str, Any]:
    with _locked():
        state = _read()
        _secure(state)
        pending = state.get("pending")
        if pending and not _pending_is_valid(pending):
            _discard_pairing(state)
            _write(state)
            _cleanup(state)
            pending = None
        connection = _public_connection(state.get("connection"))
        return {
            "state": "connected" if connection else "pending" if pending else "not_connected",
            "connection": connection,
            "pending": {
                "request_id": str(pending.get("request_id") or ""),
                "expires_at": str(pending.get("expires_at") or ""),
            }
            if isinstance(pending, dict)
            else None,
            "available_scopes": list(ALLOWED_SCOPES),
        }


def start_pairing(
    *,
    requested_scopes: list[str] | None = None,
    actor: int | None = None,
    tenant_id: str = "",
) -> dict[str, Any]:
    selected = list(
        dict.fromkeys(requested_scopes if requested_scopes is not None else DEFAULT_SCOPES)
    )
    if not selected or any(scope not in _SCOPE_IDS for scope in selected):
        raise ValueError("授权范围无效")
    if not set(DEFAULT_SCOPES).issubset(selected):
        raise ValueError("客来来模块需要客户档案与会话只读权限")
    if actor is None:
        raise ValueError("请先登录 XCMAX 企业账号，再申请渠道或发送权限")
    with _locked():
        state = _read()
        expires_at = _now() + timedelta(minutes=PAIRING_TTL_MINUTES)
        request_id = secrets.token_urlsafe(18)
        ref = credentials.reference("pairing:" + request_id)
        _prepare(state, ref, secrets.token_urlsafe(32))
        _discard_pairing(state)
        pending = {
            "request_id": request_id,
            "pairing_ref": ref,
            "requested_scopes": selected,
            "xcmax_user_id": actor,
            "xcmax_tenant_id": tenant_id,
            "created_at": _iso(),
            "expires_at": _iso(expires_at),
        }
        state["pending"] = pending
        _write(state)
        _cleanup(state)
        return {
            "request_id": pending["request_id"],
            "expires_at": pending["expires_at"],
            "requested_scopes": [scope for scope in ALLOWED_SCOPES if scope["id"] in selected],
        }


def pending_for_kellai() -> dict[str, Any] | None:
    with _locked():
        state = _read()
        pending = state.get("pending")
        if not _pending_is_valid(pending):
            if pending:
                _discard_pairing(state)
                _write(state)
                _cleanup(state)
            return None
        assert isinstance(pending, dict)
        _secure(state)
        return {
            "request_id": str(pending["request_id"]),
            "authorization_secret": credentials.get(pending["pairing_ref"]),
            "requested_scopes": [
                scope for scope in ALLOWED_SCOPES if scope["id"] in pending["requested_scopes"]
            ],
            "created_at": str(pending["created_at"]),
            "expires_at": str(pending["expires_at"]),
        }


def approve_pairing(
    *,
    request_id: str,
    authorization_secret: str,
    accepted_scopes: list[str],
    access_token: str,
    authorized_by: dict[str, Any],
) -> dict[str, Any]:
    with _locked():
        state = _read()
        pending = state.get("pending")
        if not _pending_is_valid(pending) or not isinstance(pending, dict):
            raise ValueError("绑定请求已过期，请回到 XCMAX 重新发起")
        if not secrets.compare_digest(str(pending.get("request_id") or ""), request_id):
            raise ValueError("绑定请求不匹配")
        _secure(state)
        if not secrets.compare_digest(
            credentials.get(pending["pairing_ref"]), authorization_secret
        ):
            raise ValueError("授权校验失败")
        selected = list(dict.fromkeys(accepted_scopes))
        if any(scope not in _SCOPE_IDS for scope in selected) or set(selected) != set(
            pending.get("requested_scopes") or []
        ):
            raise ValueError("必须确认本次申请的全部只读权限及所选权限后才能连接")
        if len(access_token) < 32:
            raise ValueError("本地连接令牌无效")

        connection = {
            "connection_id": request_id,
            "credential_ref": credentials.reference(request_id),
            "authorized_scopes": selected,
            "xcmax_user_id": pending.get("xcmax_user_id"),
            "xcmax_tenant_id": str(pending.get("xcmax_tenant_id") or ""),
            "connected_at": _iso(),
            "authorized_by": {
                "id": str(authorized_by.get("id") or ""),
                "display_name": str(authorized_by.get("display_name") or ""),
            },
        }
        _prepare(state, connection["credential_ref"], access_token)
        _audit_required(connection, "authorize", "decision_allowed")
        _retire(state, state.get("connection"))
        state["version"] = 2
        _discard_pairing(state)
        state["connection"] = connection
        _write(state)
        _cleanup(state)
        return _public_connection(connection) or {}


def cancel_pairing(*, request_id: str, authorization_secret: str) -> None:
    with _locked():
        state = _read()
        pending = state.get("pending")
        if not isinstance(pending, dict):
            return
        if not secrets.compare_digest(str(pending.get("request_id") or ""), request_id):
            raise ValueError("绑定请求不匹配")
        _secure(state)
        if not secrets.compare_digest(
            credentials.get(pending["pairing_ref"]), authorization_secret
        ):
            raise ValueError("授权校验失败")
        _discard_pairing(state)
        _write(state)
        _cleanup(state)


def connection_credentials() -> dict[str, Any] | None:
    with _locked():
        state = _read()
        connection = state.get("connection")
        if not isinstance(connection, dict):
            return None
        return {
            k: v
            for k, v in connection.items()
            if k not in {"access_token", "credential_ref", "owner_contact"}
        }


@contextmanager
def owner_contact_state(ticket, *, mutation=None):
    """Serialize owner-contact changes, consumption and revocation on the original pairing."""
    with _locked():
        state = _read()
        connection = state.get("connection") or {}
        if (
            not connection
            or any(
                ticket.get(key) != connection.get(key)
                for key in ("connection_id", "xcmax_user_id", "xcmax_tenant_id")
            )
            or "customer_conversations.read" not in connection.get("authorized_scopes", [])
        ):
            raise credentials.KellaiCredentialError("客来来连接授权已失效")
        record = connection.setdefault("owner_contact", {})
        yield record
        if mutation:
            _audit_required(connection, mutation, "decision_allowed")
            _write(state)


def binding_owners() -> set[int]:
    """Legacy read-only grants have no owner; new grants retain the requesting actor."""
    with _locked():
        state = _read()
        return {
            int(item["xcmax_user_id"])
            for item in (state.get("connection"), state.get("pending"))
            if isinstance(item, dict)
            and item.get("xcmax_user_id") is not None
            and (item is state.get("connection") or _pending_is_valid(item))
        }


@contextmanager
def outbound_grant(ticket: dict[str, Any], scope: str):
    """Order a provider invocation against disconnect/replacement across local workers."""
    with _locked():
        state = _read()
        connection = state.get("connection") or {}
        if (
            not ticket.get("connection_id")
            or ticket.get("connection_id") != connection.get("connection_id")
            or ticket.get("xcmax_user_id") != connection.get("xcmax_user_id")
            or ticket.get("xcmax_tenant_id") != connection.get("xcmax_tenant_id")
            or ticket.get("authorized_scope") != scope
            or scope not in connection.get("authorized_scopes", [])
            or (
                "expected_owner_binding_id" in ticket
                and (
                    not ticket["expected_owner_binding_id"]
                    or ticket["expected_owner_binding_id"]
                    != ((connection.get("owner_contact") or {}).get("active") or {}).get(
                        "owner_binding_id"
                    )
                )
            )
        ):
            _audit_required(ticket, "use", "denied", scope)
            raise credentials.KellaiCredentialError("客来来连接授权已失效")
        _secure(state)
        try:
            token = credentials.get(connection["credential_ref"])
        except credentials.KellaiCredentialError:
            _audit_required(connection, "use", "credential_unavailable", scope)
            raise
        _audit_required(connection, "use", "authorized", scope)
        yield token


def _site(scope: tuple[str, str, str], url: str) -> str:
    origin = canonical_origin(url, configured=True)
    if not (origin.startswith("https://") and len(scope) == 3 and all(scope)):
        raise ValueError("invalid local account scope")
    return origin


def save_browser_account(scope: tuple[str, str, str], url: str, account: str | None, *,
                         owner_profile: str = "", owner_number: str = "") -> None:
    """Operator-managed bookmarks. The browser owns login. None forgets only this site."""
    origin = _site(scope, url)
    with _locked():
        state = _read()
        sites = state.setdefault("browser_accounts", {}).setdefault(evidence_hash(scope), {})
        if account is None:
            sites.pop(origin, None)
        else:
            if not re.fullmatch(r"[a-zA-Z0-9_.-]{3,64}", account):
                raise ValueError("invalid public account ID")
            record = {"account": evidence_hash(account)}
            if owner_profile or owner_number:
                if (origin != "https://www.douyin.com" or owner_number == account
                        or not re.fullmatch(r"[a-zA-Z0-9_.-]{3,64}", owner_number)
                        or not re.fullmatch(r"[a-zA-Z0-9_-]{16,128}", owner_profile)):
                    raise ValueError("invalid Douyin profile pair")
                record["owner"] = evidence_hash([owner_profile, owner_number])
                record["profile"] = owner_profile
            previous = sites.get(origin, {})
            if record.get("owner") and all(previous.get(k) == record[k] for k in ("account", "owner")):
                record["guests"] = previous.get("guests", [])
            sites[origin] = record
        _write(state)


def browser_reception_scope(scope):
    record = _read().get("browser_accounts", {}).get(evidence_hash(scope), {}).get("https://www.douyin.com")
    if not record or not record.get("owner") or not record.get("account"):
        raise PermissionError("请先在客来来绑定接待号和本人主页")
    return evidence_hash([scope, record["account"], record["owner"]])


@contextmanager
def _reception_record(scope, binding):
    with _locked():
        state = _read()
        record = state.get("browser_accounts", {}).get(evidence_hash(scope), {}).get("https://www.douyin.com")
        if (not record or not record.get("owner") or not record.get("account")
                or evidence_hash([scope, record["account"], record["owner"]]) != binding):
            raise PermissionError("客来来绑定已变更，请重新开启接待")
        before = record.copy()
        yield record
        if record != before:
            _write(state)


def chat_contacts(scope, binding, operation="list", profiles=()):
    """Public bookmarks under one owner pair. Guests cannot replace either account."""
    with _reception_record(scope, binding) as record:
        guests = set(record.get("guests", []))
        if operation in ("add", "remove"):
            if not record.get("profile") or not profiles or any(
                not re.fullmatch(r"[a-zA-Z0-9_-]{16,128}", p) or p == record["profile"] for p in profiles
            ):
                raise ValueError("请提供好友的完整抖音主页，不能填写本人主页")
            (guests.update if operation == "add" else guests.difference_update)(profiles)
            record["guests"] = sorted(guests)
        elif operation != "list":
            raise ValueError("不支持的好友操作")
        return sorted(guests)


def reception_profile(scope, binding: str, *, verified: tuple[str, str] | None = None) -> str:
    with _reception_record(scope, binding) as record:
        if verified is not None:
            profile, number = verified
            if (not re.fullmatch(r"[a-zA-Z0-9_-]{16,128}", profile)
                    or record["owner"] != evidence_hash([profile, number])):
                raise PermissionError("本人主页与客来来绑定不符")
            record["profile"] = profile
        saved = record.get("profile") or ""
        return saved if re.fullmatch(r"[a-zA-Z0-9_-]{16,128}", saved) else ""


def browser_accounts(scope: tuple[str, str, str], profile=None) -> dict:
    """Only return public origins or a page label. Never authorize a message or command."""
    try:
        sites = _read().get("browser_accounts", {}).get(evidence_hash(scope), {})
    except credentials.KellaiCredentialError as exc:
        raise ValueError("客来来账号记录不可读") from exc
    if profile is None:
        return {"sites": [url for url in sites if _site(scope, url) == url], "login": "browser"} if sites else {}
    url = "https://www.douyin.com"
    if not (record := sites.get(url)):
        return {}
    subject, number = profile
    label = "未匹配"
    if subject == "self" and record.get("account") == evidence_hash(number):
        label = "接待账号"
    elif subject != "self" and record.get("owner") == evidence_hash([subject, number]):
        label = "本人账号"
    return {"site": url, "role": label, "scope": "仅当前主页，不证明消息来源或授予权限"}


def disconnect() -> dict[str, Any]:
    with _locked():
        state = _read()
        connection = state.get("connection") or {}
        if connection:
            state["last_revocation"] = {
                k: connection.get(k) for k in ("connection_id", "xcmax_user_id", "xcmax_tenant_id")
            }
        _retire(state, connection)
        _discard_pairing(state)
        # Fence future calls before touching the keyring. A failed deletion
        # remains locally disabled and retryable after a restart.
        state.update(version=2, connection=None, pending=None)
        _write(state)
        deleted = _cleanup(state)
        outcome = "deleted" if deleted else "cleanup_pending"
        recorded = _audit(state.get("last_revocation") or {}, "disconnect", outcome)
        return {
            "local_disabled": True,
            "system_credential": outcome,
            "upstream_revocation": "unverified",
            "audit_persisted": recorded,
        }
