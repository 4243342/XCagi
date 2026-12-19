"""MemoryV2 sync and host-signed inbox approval helpers for Douyin reception."""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
from contextlib import closing

from app.application.agent_task_context import authorized_personal_memory_id
from app.application.ai_feature_isolation import SMART_CHAT, ai_feature_channel
from app.application.douyin_reception_store import account, connect
from app.security.secrets_redactor import redact_text

logger = logging.getLogger(__name__)


def sync_memory(context, binding, event="", alias=""):
    """Reconcile only delivered events with the signed owner's MemoryV2 authority."""
    from app.application.agent_task_context import scoped_conversation_user_id
    from app.application.ai_chat.conversation_history import persist_recallable_chat_turn
    from app.application.persy_memory_app_service import _SENSITIVE_PATTERN
    from app.domain.shared_services.user_memory_service import get_user_memory_service

    if os.getenv("XCAGI_MEMORY_CAPTURE", "1").strip().lower() in {"0", "false", "off", "no"}:
        return
    owner = authorized_personal_memory_id(context)
    if not owner or account(context)[1] != binding:
        raise PermissionError("本人绑定已变化，未同步记忆")
    with closing(connect()) as db:
        rows = db.execute(
            """SELECT channel,event,message,reply,stamp FROM replies WHERE scope=?
               AND state='visible' AND (?='' OR event=?) ORDER BY stamp""",
            (binding, event, event),
        ).fetchall()
    service = get_user_memory_service()
    session = "douyin-" + binding

    def save(key, statement, evidence, kind="episodic"):
        result = service.propose_memory_candidate(
            owner,
            kind,
            key,
            {"statement": statement, "ai_feature_channel": SMART_CHAT},
            source="chat_trace",
            evidence=[{"source": "douyin", **evidence}],
            activate_personal_capture=True,
        )
        if not result.get("success"):
            raise ValueError("接待记忆写入失败")
        return result.get("created") is True

    with ai_feature_channel(SMART_CHAT):
        if alias and not _SENSITIVE_PATTERN.search(alias) and redact_text(alias) == alias:
            save(
                "douyin:owner:" + binding,
                f"已验证的管理员本人曾绑定抖音昵称「{alias}」。昵称只用于称呼，权限以当前登录为准。",
                {"kind": "owner_binding", "binding": binding},
                "entity",
            )
        created = 0
        for channel, receipt, message, reply, stamp in rows:
            text = message + "\n" + reply
            if _SENSITIVE_PATTERN.search(text) or redact_text(text) != text:
                continue
            label = "私信" if channel == "dm" else "公开评论"
            if not save(
                "douyin:" + receipt,
                f"抖音{label}已读回。本人说「{message[:120]}」，小X回复「{reply[:160]}」。",
                {"kind": "delivery_receipt", "event": receipt, "channel": channel, "stamp": stamp},
            ):
                continue
            created += 1
            if event and channel == "dm":
                turn = dict(context, conversation_id=session, turn_id=receipt)
                persist_recallable_chat_turn(
                    user_id=scoped_conversation_user_id(str(context["user_id"]), turn),
                    context=turn,
                    message=message,
                    source="douyin",
                    response_data={"success": True, "response": reply},
                )
        logger.info("小X接待 MemoryV2 已核对 %d 新增 %d", len(rows), created)


def inbox_approval(data, binding, message):
    """Only the native observer can attest the author link of this exact message."""
    from app.application.desktop_consent import _host_key

    channel = data.get("channel")
    if channel not in ("dm", "guest") or not (key := _host_key()):
        return None
    mode = data.get("chat_approval_mode") or "manual"
    digest = hashlib.sha256(data.get("media", "").encode()).hexdigest()
    payload = f"xcagi-inbox-v2:{binding}:{channel}:{data.get('guest', '')}:{mode}:{data['event']}:{digest}:{message}"
    signature = hmac.digest(key, payload.encode(), "sha256").hex()
    if not hmac.compare_digest(signature.encode(), data.get("proof", "").encode()):
        return None
    if channel == "dm" and mode in ("auto", "full"):
        return {"chat_approval_mode": mode}
    return {}
