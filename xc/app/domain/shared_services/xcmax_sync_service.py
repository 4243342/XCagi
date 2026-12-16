"""XCmax 双向同步服务。

对外提供:
  record_change(entity_type, entity_id, operation, payload) — 记录变更并入 outbox
  push_outbox(remote_host, remote_port)  — 把本地 outbox 推送到远端
  pull_from_remote(remote_host, remote_port, since_cursor)  — 从远端拉取增量变更
  apply_inbox()  — 把 inbox 中的变更应用到本地业务数据库

支持的实体类型（entity_type）：
  personnel      人员档案
  department     部门
  attendance     考勤记录（shipment_records）
  approval       审批请求
  approval_flow  审批流程定义
  print_job      打印任务
  template       文档/打印模板
  model_config   模型服务配置
  ecosystem      智能生态配置
  workflow_employee  员工工作流节点
  account_entitlements 账号权益快照（管理员强制推送到企业端）
  im_message         IM 消息（im_messages）
  im_read_state      IM 已读游标（im_conversation_members.last_read_message_id）
"""

from __future__ import annotations

import http.client
import http.cookiejar
import importlib
import ipaddress
import json
import logging
import os
import re
import urllib.error
import urllib.request
from typing import TYPE_CHECKING, Any

from sqlalchemy.exc import DataError, IntegrityError

from app.db.xcmax_sync import decode_sync_object, local_node_id, valid_delivery_id
from app.utils.operational_errors import RECOVERABLE_ERRORS

if TYPE_CHECKING:
    from app.db.xcmax_sync import SyncDb

logger = logging.getLogger(__name__)
_DEFAULT_URLOPEN = urllib.request.urlopen
_MOBILE_CONFLICT_PREVIEW_LIMIT = 50


class _InboxApplyDeferred(Exception):
    """A single atomic projection failed before commit and may be retried."""


class _FixedPeerRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Let urllib return the original HTTP error to the outbox/cursor owner.
        return None


_DIRECT_HTTP_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}), _FixedPeerRedirect()
)


def _peer_base_url(remote_host: str | None, remote_port: int | None) -> str:
    host = (remote_host or os.environ.get("XCMAX_REMOTE_HOST", "")).strip()
    if not host:
        raise ValueError("sync peer host is not configured")
    port = int(os.environ.get("XCMAX_REMOTE_PORT", "9999") if remote_port is None else remote_port)
    if not 1 <= port <= 65535 or "%" in host:
        raise ValueError("invalid sync peer address")
    if host.startswith("[") and host.endswith("]"):
        address = ipaddress.IPv6Address(host[1:-1])
    else:
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            host = host.encode("idna").decode("ascii")
            if not re.fullmatch(r"[a-zA-Z0-9._-]+", host):
                raise ValueError("invalid sync peer hostname") from None
            return f"https://{host}:{port}"
    scheme = "http" if address.is_loopback else "https"
    authority = f"[{address}]" if address.version == 6 else str(address)
    return f"{scheme}://{authority}:{port}"


def _read_sync_object(response: Any, limit: int) -> dict[str, Any]:
    # A valid prefix alone cannot acknowledge a page or a pending delivery.
    # HTTPResponse.read(amt) can return a short body without raising when
    # Content-Length is known. Capture the remaining size before read mutates it.
    expected = getattr(response, "length", None)
    try:
        raw = response.read(limit + 1)
    except http.client.IncompleteRead as exc:
        raise ConnectionError("incomplete sync response") from exc
    except http.client.LineTooLong as exc:
        raise ConnectionError("invalid sync HTTP response") from exc
    except (ConnectionError, TimeoutError):
        raise
    except OSError as exc:
        raise ConnectionError("sync response transport failed") from exc
    if len(raw) > limit:
        raise ValueError("sync response exceeds byte limit")
    if isinstance(expected, int) and len(raw) < expected:
        raise ConnectionError("incomplete sync response")
    return decode_sync_object(raw)


def _direct_cookie_opener() -> tuple[urllib.request.OpenerDirector, http.cookiejar.CookieJar]:
    jar: http.cookiejar.CookieJar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPCookieProcessor(jar),
        _FixedPeerRedirect(),
    )
    return opener, jar


def _csrf_token_from_jar(jar: http.cookiejar.CookieJar) -> str:
    for cookie in jar:
        if cookie.name == "csrf_token" and str(cookie.value or "").strip():
            return str(cookie.value)
    return ""


def _open_sync_request(
    opener: urllib.request.OpenerDirector,
    req: urllib.request.Request,
    *,
    timeout: float,
) -> Any:
    """Open requests through direct opener, unless a test monkeypatches urlopen."""
    try:
        if urllib.request.urlopen is not _DEFAULT_URLOPEN:
            return urllib.request.urlopen(req, timeout=timeout)
        return opener.open(req, timeout=timeout)
    except (http.client.BadStatusLine, http.client.LineTooLong, http.client.UnknownProtocol) as exc:
        raise ConnectionError("invalid sync HTTP response") from exc
    except (urllib.error.URLError, ConnectionError, TimeoutError):
        raise
    except OSError as exc:
        raise ConnectionError("sync request transport failed") from exc


def _prime_csrf_cookie(
    opener: urllib.request.OpenerDirector, jar: http.cookiejar.CookieJar, base_url: str
) -> str:
    try:
        req = urllib.request.Request(f"{base_url}/api/health", method="GET")
        with _open_sync_request(opener, req, timeout=10) as resp:
            resp.read(4096)
    except (*RECOVERABLE_ERRORS, http.client.IncompleteRead, http.client.LineTooLong) as exc:
        logger.debug("prime sync csrf cookie failed: %s", exc)
    return _csrf_token_from_jar(jar)


def utc_now_ms() -> int:
    """UTC epoch 毫秒，供 LWW meta.updated_at_ms 使用。"""
    from datetime import UTC, datetime

    return int(datetime.now(UTC).timestamp() * 1000)


def _read_sync_meta(key: str) -> dict[str, Any]:
    from app.db.xcmax_sync import SyncDb

    return SyncDb.read_meta(key)


def _write_sync_meta(key: str, value: dict[str, Any]) -> None:
    from app.db.xcmax_sync import SyncDb

    SyncDb.write_meta(key, value)


# 公共变更记录入口（各业务路由均可调用）


def record_change(
    entity_type: str,
    entity_id: str,
    operation: str,
    payload: dict[str, Any],
    *,
    actor: str = "system",
    version: int = 1,
) -> int:
    """记录变更并自动写入 outbox，供各业务路由调用（非阻塞，失败不影响主流程）。

    使用示例（在 FastAPI 路由中）：
        from app.domain.shared_services.xcmax_sync_service import record_change
        record_change("attendance", str(record_id), "insert", {"employee": "张三", ...})
    """
    try:
        from app.db.xcmax_sync import SyncDb

        db = SyncDb()
        return int(
            db.append_change(
                entity_type=entity_type,
                entity_id=str(entity_id),
                operation=operation,
                payload=payload,
                version=version,
                actor=actor,
                enqueue_outbox=True,
            )
        )
    except RECOVERABLE_ERRORS as exc:
        logger.warning("record_change failed (entity=%s id=%s): %s", entity_type, entity_id, exc)
        return -1


# 推送 outbox → 远端


def push_outbox(
    remote_host: str | None = None,
    remote_port: int | None = None,
) -> dict[str, Any]:
    """读取 pending outbox 条目，逐条 POST 到远端 /api/xcmax/sync/receive。"""
    from app.db.xcmax_sync import SyncDb

    host = remote_host or os.environ.get("XCMAX_REMOTE_HOST", "")
    base_url = _peer_base_url(host, remote_port)
    db = SyncDb()
    # The scheduler, manual push and delivery hooks can race across processes.
    # Take ownership before selecting rows; no SQLite transaction spans HTTP.
    with db.outbox_push_lock():
        return _push_pending(db, host.strip(), base_url)


def _push_pending(db: SyncDb, host: str, base_url: str) -> dict[str, Any]:
    pending = db.get_pending_outbox(limit=200)
    sent = failed = 0
    opener, cookie_jar = _direct_cookie_opener()
    csrf_token = None
    # MODstore /api/xcmax/sync/receive fails closed without the shared node secret.
    sync_token = (os.environ.get("XCMAX_SYNC_SHARED_SECRET") or "").strip()

    for item in pending:
        outbox_id = item["id"]
        if not isinstance(item.get("payload"), dict):
            # Keep pending so later changes to the same entity cannot overtake it.
            db.mark_outbox_failed(outbox_id, "invalid outbox payload; requires review", retry=True)
            failed += 1
            continue
        if item.get("remote_host", "") not in ("", host):
            # A destination recorded by the original sender takes precedence over a new default.
            db.mark_outbox_failed(
                outbox_id,
                "outbox destination differs from configured peer",
                retry=True,
                expected=item,
            )
            failed += 1
            continue
        if csrf_token is None:
            csrf_token = _prime_csrf_cookie(opener, cookie_jar, base_url)
        payload = {
            "entity_type": item["entity_type"],
            "entity_id": item["entity_id"],
            "operation": item["operation"],
            "payload": item["payload"],
            "origin_node": item.get("delivery_origin") or local_node_id(),
        }
        if item.get("delivery_id"):
            payload["delivery_id"] = item["delivery_id"]
        guard = {"expected": item} if item.get("delivery_id") else {}
        try:
            body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
            req = urllib.request.Request(
                f"{base_url}/api/xcmax/sync/receive",
                data=body,
                headers={
                    "Content-Type": "application/json",
                    **({"X-CSRF-Token": csrf_token} if csrf_token else {}),
                    **({"X-XCMAX-Sync-Token": sync_token} if sync_token else {}),
                },
                method="POST",
            )
            if item.get("delivery_id") and not db.delivery_still_pending(item):
                logger.warning("outbox item %s changed before sending", outbox_id)
                failed += 1
                continue
            with _open_sync_request(opener, req, timeout=10) as resp:
                receipt = _read_sync_object(resp, 64 * 1024)
            # HTTP transport success is not a durable inbox acknowledgement.
            if (
                not isinstance(receipt, dict)
                or receipt.get("success") is not True
                or type(receipt.get("received")) is not int
                or receipt["received"] != 1
            ):
                raise ValueError("remote inbox acknowledgement missing")
            echoed = receipt.get("delivery_ids")
            if item.get("delivery_id") and not (
                isinstance(echoed, list) and len(echoed) == 1 and valid_delivery_id(echoed[0])
            ):
                # An older peer may already have applied the change without deduplication.
                # Keep it for reconciliation and do not replay it on the next scheduler tick.
                db.mark_outbox_failed(
                    outbox_id, "delivery ID not acknowledged; requires review", retry=False, **guard
                )
                failed += 1
                break
            if "delivery_ids" in receipt and echoed != [item.get("delivery_id")]:
                raise ValueError("remote inbox acknowledgement mismatched")
            if db.mark_outbox_sent(outbox_id, **guard):
                sent += 1
            else:
                logger.warning("outbox item %s changed before acknowledgement", outbox_id)
                failed += 1
        except urllib.error.HTTPError as exc:
            err_msg = f"HTTP {exc.code}: {exc.reason}"
            logger.warning("outbox push item %s failed: %s", outbox_id, err_msg)
            # Peer-wide authentication, availability and rate-limit failures
            # must not consume the remaining batch. Preserve pending rows and
            # retry via the next existing scheduled or authorized invocation.
            peer_blocked = exc.code in {401, 403, 408, 429, 502, 503, 504}
            db.mark_outbox_failed(
                outbox_id,
                err_msg,
                retry=peer_blocked or exc.code >= 500,
                **guard,
            )
            failed += 1
            if peer_blocked:
                break
        except RECOVERABLE_ERRORS as exc:
            err_msg = str(exc)
            logger.warning("outbox push item %s failed: %s", outbox_id, err_msg)
            db.mark_outbox_failed(outbox_id, err_msg, retry=True, **guard)
            failed += 1
            if isinstance(exc, (urllib.error.URLError, TimeoutError, ConnectionError)):
                # A failed transport is not evidence about any unattempted row.
                break

    return {"sent": sent, "failed": failed, "total_pending": len(pending)}


# ---------------------------------------------------------------------------
# 拉取远端变更 → inbox
# ---------------------------------------------------------------------------


def pull_from_remote(
    remote_host: str | None = None,
    remote_port: int | None = None,
    since_cursor: int | None = None,
) -> dict[str, Any]:
    """从远端拉取增量变更写入 inbox。"""
    from app.db.xcmax_sync import SyncDb

    base_url = _peer_base_url(remote_host, remote_port)

    db = SyncDb()
    status = db.get_status()
    cursor = since_cursor if since_cursor is not None else (status.get("remote_cursor") or 0)

    url = f"{base_url}/api/xcmax/sync/changes?since_cursor={cursor}&limit=200"
    try:
        token = (os.environ.get("XCMAX_SYNC_SHARED_SECRET") or "").strip()
        headers = {"X-XCMAX-Sync-Token": token} if token else {}
        req = urllib.request.Request(url, headers=headers, method="GET")
        with _open_sync_request(_DIRECT_HTTP_OPENER, req, timeout=10) as resp:
            body = _read_sync_object(resp, 512 * 1024)
        if (
            not isinstance(body, dict)
            or body.get("success") is not True
            or body.get("note")
            or not isinstance(body.get("data"), list)
        ):
            raise ValueError("remote sync page not acknowledged")
        changes = body["data"]
        pulled = db.store_pulled_changes(changes) if changes else 0
        return {"pulled": pulled, "since_cursor": cursor}
    except RECOVERABLE_ERRORS as exc:
        logger.warning("pull_from_remote failed: %s", exc)
        return {"pulled": 0, "error": str(exc)}


# ---------------------------------------------------------------------------
# 应用 inbox → 本地业务库
# ---------------------------------------------------------------------------

_ENTITY_APPLIERS: dict[str, Any] = {}


def register_entity_applier(entity_type: str):
    """装饰器：注册业务实体变更应用函数。"""

    def decorator(fn):
        _ENTITY_APPLIERS[entity_type] = fn
        return fn

    return decorator


_extended_appliers = importlib.import_module(
    "app.domain.shared_services.xcmax_sync_extended_appliers"
)
_apply_ecosystem = _extended_appliers._apply_ecosystem
_apply_workflow_employee = _extended_appliers._apply_workflow_employee
_sync_payload_list = _extended_appliers._sync_payload_list
_apply_account_entitlements = _extended_appliers._apply_account_entitlements


from app.application.private_mod_delivery_sync import apply_private_mod_delivery

register_entity_applier("private_mod_delivery")(apply_private_mod_delivery)


# These legacy wire formats lack business-level authority to mutate local rows.
# Reconcile an already materialized receipt only. New writes go through the owning API.
_RECEIPT_ONLY_ENTITIES = frozenset(
    {
        "personnel",
        "department",
        "attendance",
        "approval",
        "approval_flow",
        "print_job",
        "template",
        "model_config",
        "im_message",
        "im_read_state",
    }
)


def confirmed_local_receipt(db, row: dict[str, Any]) -> bool:
    """Read back a local IM fact and its matching locally emitted change without writing it."""
    if row["entity_type"] not in {"im_message", "im_read_state"} or not db.matches_local_change(
        row
    ):
        return False
    from app.db.session import get_host_db

    with get_host_db() as session:
        return _confirmed_im_fact(session, row)


def _confirmed_im_fact(session, row: dict[str, Any]) -> bool:
    from sqlalchemy import select

    from app.db.models.im import ImConversationMember, ImMessage

    data = json.loads(row["payload_json"])
    if not isinstance(data, dict):
        return False
    if row["entity_type"] == "im_message" and row["operation"] == "insert":
        message = session.get(ImMessage, int(row["entity_id"]))
        return bool(
            message is not None
            and data.get("id") == message.id
            and data.get("conversation_id") == message.conversation_id
            and data.get("sender_user_id") == message.sender_user_id
            and data.get("body") == message.body
            and data.get("operator_user_id") == message.operator_user_id
            and data.get("origin") == message.origin
        )
    if row["entity_type"] == "im_read_state" and row["operation"] == "update":
        conversation = data.get("conversation_id")
        user = data.get("user_id")
        if row["entity_id"] != f"{conversation}:{user}":
            return False
        member = session.scalar(
            select(ImConversationMember).where(
                ImConversationMember.conversation_id == conversation,
                ImConversationMember.user_id == user,
            )
        )
        return bool(
            member is not None and data.get("last_read_message_id") == member.last_read_message_id
        )
    return False


def _mobile_im_payload(session, row: dict[str, Any]) -> dict[str, Any] | None:
    """Project local changes only. The older message format cannot confirm a peer receipt."""
    from sqlalchemy import select

    from app.db.models.im import ImConversationMember, ImMessage

    try:
        data = decode_sync_object(row["payload_json"])
    except ValueError:
        return None
    if row["entity_type"] != "im_message":
        if (
            row["entity_type"] != "im_read_state"
            or row["operation"] != "update"
            or any(
                type(data.get(key)) is not int or not 0 < data[key] < 2**63
                for key in ("conversation_id", "user_id", "last_read_message_id")
            )
            or row["entity_id"] != f"{data['conversation_id']}:{data['user_id']}"
        ):
            return None
        # Older hosts could store an arbitrary read cursor. Verify the current
        # member and its exact message in the same conversation in one snapshot.
        current = session.scalar(
            select(ImMessage.id)
            .join(
                ImConversationMember,
                ImConversationMember.conversation_id == ImMessage.conversation_id,
            )
            .where(
                ImMessage.id == data["last_read_message_id"],
                ImMessage.conversation_id == data["conversation_id"],
                ImConversationMember.user_id == data["user_id"],
                ImConversationMember.last_read_message_id == ImMessage.id,
            )
        )
        return data if current is not None else None
    if any(
        type(data.get(key)) is not int or not 0 < data[key] < 2**63
        for key in ("id", "conversation_id", "sender_user_id")
    ) or row["entity_id"] != str(data["id"]):
        return None
    if "origin" in data and "operator_user_id" in data:
        return data if _confirmed_im_fact(session, row) else None

    # Before delegated replies existed the host emitted exactly these fields.
    # Neither a partial modern payload nor a remote item has this authority.
    meta = data.get("meta")
    if (
        set(data)
        != {
            "id",
            "conversation_id",
            "sender_user_id",
            "sender_display_name",
            "body",
            "created_at",
            "meta",
        }
        or row["operation"] != "insert"
        or row["version"] != 1
        or row["origin_node"] in {"mobile", "remote"}
        or row["origin_node"] != local_node_id()
        or row["actor"] != str(data["sender_user_id"])
        or not isinstance(data["sender_display_name"], str)
        or not isinstance(meta, dict)
        or set(meta) != {"updated_at_ms"}
        or type(meta["updated_at_ms"]) is not int
        or meta["updated_at_ms"] <= 0
    ):
        return None
    message = session.get(ImMessage, data["id"])
    if (
        message is None
        or message.origin != "user"
        or message.operator_user_id is not None
        or message.conversation_id != data["conversation_id"]
        or message.sender_user_id != data["sender_user_id"]
        or message.body != data["body"]
        or message.created_at is None
        or message.created_at.isoformat() != data["created_at"]
    ):
        return None
    return data


def mobile_im_events(
    db, user_id: int, tenant_id: int | None, *, since: int | None, count_only: bool = False
) -> tuple[list[dict[str, Any]], int]:
    """Return visible IM changes and their cursor, or a conflict preview and its full count."""
    from sqlalchemy import select

    from app.db.models.im import ImConversationMember
    from app.db.models.user import User
    from app.db.session import get_host_db

    with get_host_db() as session:
        actor = session.get(User, user_id)
        if actor is None or not actor.is_active or actor.tenant_id != tenant_id:
            return [], since or 0
        conversations = list(
            session.scalars(
                select(ImConversationMember.conversation_id).where(
                    ImConversationMember.user_id == user_id
                )
            )
        )
        rows = db.mobile_im_rows(conversations, since=since, limit=-1 if since is None else 200)
        result = []
        cursor = since or 0
        for row in rows:
            if since is not None:
                cursor = row["id"]
                data = _mobile_im_payload(session, row)
                if data is None:
                    continue
            elif not db.matches_local_change(row) or not _confirmed_im_fact(session, row):
                continue
            if since is None or count_only:
                cursor += 1
                if count_only or len(result) >= _MOBILE_CONFLICT_PREVIEW_LIMIT:
                    continue
                result.append(
                    {k: row[k] for k in ("id", "entity_type", "entity_id", "received_at")}
                    | {"conflict_note": "等待管理端核对业务回执"}
                )
            else:
                fields = (
                    (
                        "id",
                        "conversation_id",
                        "sender_user_id",
                        "body",
                        "origin",
                        "operator_user_id",
                        "created_at",
                        "meta",
                    )
                    if row["entity_type"] == "im_message"
                    else ("conversation_id", "user_id", "last_read_message_id", "meta")
                )
                result.append(
                    {
                        k: row[k]
                        for k in (
                            "id",
                            "entity_type",
                            "entity_id",
                            "operation",
                            "version",
                            "created_at",
                        )
                    }
                    | {
                        "payload": {k: data[k] for k in fields if k in data},
                        "actor": str(data.get("sender_user_id") or data.get("user_id") or ""),
                        "origin_node": row["origin_node"],
                        "conflict_flag": 0,
                    }
                )
        return result, cursor


def apply_inbox(limit: int = 200) -> dict[str, Any]:
    """幂等地把 inbox 中 pending 的变更应用到本地。"""
    from app.db.xcmax_sync import SyncDb

    db = SyncDb()
    try:
        with db.inbox_apply_lock():
            return _apply_pending(db, limit)
    except OSError as exc:
        logger.warning("apply_inbox unavailable: %s", exc)
        return {"applied": 0, "errors": 1}


def _apply_pending(db, limit: int) -> dict[str, Any]:
    try:
        rows = db.get_pending_inbox(limit=limit)
    except RECOVERABLE_ERRORS as exc:
        logger.warning("apply_inbox read failed: %s", exc)
        return {"applied": 0, "errors": 1}

    applied = errors = conflicts = 0
    for row in rows:
        inbox_id = row["id"]
        entity_type = row["entity_type"]
        try:
            payload = decode_sync_object(row["payload_json"])
            item = {
                "entity_type": entity_type,
                "entity_id": row["entity_id"],
                "operation": row["operation"],
                "payload": payload,
            }
            if row.get("origin_node") == "mobile":
                raise ValueError("Mobile changes require a scoped business API")
            if entity_type in _RECEIPT_ONLY_ENTITIES:
                if not confirmed_local_receipt(db, row):
                    raise ValueError("Authoritative business receipt required")
            else:
                applier = _ENTITY_APPLIERS.get(entity_type)
                if applier is None:
                    raise ValueError("Unsupported sync entity")
                if entity_type not in {
                    "ecosystem",
                    "workflow_employee",
                } and not db.begin_inbox_effect(inbox_id):
                    raise ValueError("前次应用中断，业务结果未确认，请核对原收件记录")
                failure = applier(item)
                if isinstance(failure, str):
                    raise ValueError(failure)
            db.mark_inbox_applied(inbox_id)
            applied += 1
        except _InboxApplyDeferred:
            # Leave the original row pending. Do not apply later snapshots out of order.
            logger.warning("sync inbox application deferred: id=%s", inbox_id)
            errors += 1
            break
        except (*RECOVERABLE_ERRORS, DataError, IntegrityError) as exc:
            note = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
            db.mark_inbox_conflict(inbox_id, note)
            conflicts += 1
            errors += 1

    return {"applied": applied, "conflicts": conflicts, "errors": errors}
