"""Local 小X: match the wallet, use the bound model, reserve once, learn on readback only."""

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import sqlite3
from contextlib import closing
from datetime import UTC, datetime

from app.application.agent_runtime.chat import xiaox_admin
from app.application.agent_task_context import authorized_personal_memory_id
from app.application.ai_chat.compat.models import XcagiCompatChatBody
from app.application.ai_feature_isolation import SMART_CHAT, ai_feature_channel
from app.application.computer_use import ComputerUseService
from app.application.modstore_conversation_app import request_model_scope
from app.domain.shared_services import kellai_binding_store as wallet
from app.infrastructure.auth.agent_mod_scope import primary_admin
from app.infrastructure.llm.model_admission import model_rate_limit_scope
from app.infrastructure.persona.llm_client_adapter import PersonaLlmClient
from app.infrastructure.tenant_scope import tenant_scope
from app.security.secrets_redactor import redact_text

logger = logging.getLogger(__name__)


def account(context):
    actor = context.get("_actor_authorization") or {}
    market = actor.get("market_authorization") or {}
    if (
        not xiaox_admin(context)
        or context.get("mod_id")
        or context.get("active_mod_id")
        or market.get("account_owner_id") not in (None, market.get("session_owner_id"))
        or not market.get("session_owner_id")
        or not authorized_personal_memory_id(context)
    ):
        raise PermissionError("请用本机管理员身份登录")
    scope = tuple(map(str, (actor["tenant_id"], actor["user_id"], market["session_owner_id"])))
    return scope, wallet.browser_reception_scope(scope)


def connect():
    root = ComputerUseService().root
    root.mkdir(exist_ok=True, mode=0o700, parents=True)
    db = sqlite3.connect(root / "reception.sqlite3")
    db.execute("""CREATE TABLE IF NOT EXISTS replies (
        scope TEXT, channel TEXT, event TEXT, state TEXT, message TEXT, reply TEXT, stamp TEXT,
        PRIMARY KEY(scope, channel, event))""")
    return db


class ExistingReply(ValueError):
    pass


def exchange(key, action, message="", reply=""):
    with closing(connect()) as db, db:
        if action in ("claim", "reclaim"):
            if action == "reclaim" and key[1] != "comment":
                return 0
            return db.execute(
                """UPDATE replies SET state='reserved' WHERE scope=? AND channel=? AND event=?
                          AND reply=? AND state=?""",
                (*key, reply, "unconfirmed" if action == "reclaim" else "draft"),
            ).rowcount
        if action == "receipt":
            db.execute(
                """UPDATE replies SET state='visible' WHERE scope=? AND channel=? AND event=?
                          AND reply=? AND state='reserved'""",
                (*key, reply),
            )
            return db.execute(
                "SELECT 1 FROM replies WHERE scope=? AND channel=? AND event=? AND reply=? AND state='visible'",
                (*key, reply),
            ).fetchone()
        if action == "admit":
            return db.execute(
                "INSERT OR IGNORE INTO replies VALUES (?,?,?,'processing',?,'',?)",
                (*key, message, datetime.now(UTC).isoformat()),
            ).rowcount
        if action == "complete":
            return db.execute(
                "UPDATE replies SET state='draft',reply=? WHERE scope=? AND channel=? AND event=? AND state='processing'",
                (reply, *key),
            ).rowcount
        if action == "draft":
            return db.execute(
                "INSERT OR IGNORE INTO replies VALUES (?,?,?,'draft',?,?,?)",
                (*key, message, reply, datetime.now(UTC).isoformat()),
            ).rowcount
        if db.execute(
            "SELECT 1 FROM replies WHERE scope=? AND channel=? AND event=?", key
        ).fetchone():
            raise ExistingReply("这条来信已有发送记录，未重复提交，请核对原会话")
        return db.execute(
            """SELECT message, reply FROM replies WHERE scope=? AND channel=? AND state='visible'
                             ORDER BY stamp DESC LIMIT 4""",
            key[:2],
        ).fetchall()[::-1]


def recalled_totals(context):
    """Local verified counters only. Never project private messages into another chat."""
    if not (ComputerUseService().root / "reception.sqlite3").is_file():
        return ""
    _, scope = account(context)
    with closing(connect()) as db:
        counts = dict(
            db.execute(
                """SELECT channel,count(*) FROM replies WHERE scope=? AND state='visible'
                                     GROUP BY channel""",
                (scope,),
            )
        )
    if not counts:
        return ""
    return (
        f"抖音本人接待，本机自动回复记录共私信 {counts.get('dm', 0)} 条，评论 {counts.get('comment', 0)} 条。"
        "此为原会话读回后的当前统计，历史消息只代表当时，不包含手动接待。"
    )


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

    mode = data.get("chat_approval_mode")
    if mode not in ("auto", "full") or data.get("channel") != "dm" or not (key := _host_key()):
        return {}
    payload = f"xcagi-inbox-v1:{binding}:{data['event']}:{message}".encode()
    if data.get("media"):
        payload += b":" + hashlib.sha256(data["media"].encode()).hexdigest().encode()
    signature = hmac.digest(key, payload, "sha256").hex()
    return {"chat_approval_mode": mode} if hmac.compare_digest(
        signature.encode(), data.get("proof", "").encode()
    ) else {}


async def owner_reply(request, context, binding, channel, event, message, history, approval=None):
    from app.application.ai_chat.compat.direct_reply import _decision, _messages
    from app.application.ai_chat.compat.entry import execute_compat_chat

    recent = [
        {"role": role, "content": text}
        for pair in history
        for role, text in zip(("user", "assistant"), pair)
    ]
    body = XcagiCompatChatBody(
        message=message,
        source="douyin_" + channel,
        context={
            **((approval or {}) if channel == "dm" else {}),
            "conversation_id": "douyin-" + binding,
            "turn_id": event,
            "recent_messages": recent,
            "memory_capture_enabled": False,
        },
    )
    with ai_feature_channel(SMART_CHAT):
        if channel == "dm":
            result = await execute_compat_chat(request, body)
            return result.get("response") if result.get("success") else None
        # Public surfaces use the same dialogue protocol, without private memory or tools.
        messages = _messages(
            body,
            {"_actor_authorization": context["_actor_authorization"], "recent_messages": recent},
            False,
        )
        with (
            tenant_scope(int(context["tenant_id"])),
            model_rate_limit_scope(context),
            request_model_scope(request),
        ):
            response = await PersonaLlmClient(temperature=0.4, max_tokens=512).chat_completion(
                messages
            )
        choice = _decision(response) or {}
        return choice.get("reply") if choice.get("action") == "reply" else None


async def respond(request, context, data, background=None):
    from app.application.desktop_consent import platform_level

    async def require_level():
        if await platform_level(request) < 5:
            raise PermissionError("自动接待需要 L5 或以上")

    scope, binding = await asyncio.to_thread(account, context)
    action = data.get("action")
    if action == "open":
        await require_level()
        profile = await asyncio.to_thread(wallet.reception_profile, scope, binding)
        return {"scope": binding, "profile": profile, "authority": "primary" if primary_admin(context) else "admin"}
    if (
        data.get("scope") != binding
        or wallet.browser_accounts(scope, ("self", data.get("service")))["role"] != "接待账号"
        or wallet.browser_accounts(scope, (data.get("profile"), data.get("owner")))["role"]
        != "本人账号"
    ):
        raise PermissionError("接待号或本人主页与客来来绑定不符，未开启自动回复")
    channel, event = data.get("channel"), data.get("event", "")
    key = binding, channel, event
    if action != "bind" and (
        channel not in {"dm", "comment"} or not re.fullmatch("[a-f0-9]{64}", event)
    ):
        raise ValueError("缺少原始来信标识")
    if action in ("receipt", "claim"):
        if action == "claim":
            await require_level()
        if action == "claim" and data.get("recovery") == "confirmed":
            action = "reclaim"
        if not exchange(key, action, reply=data.get("reply")):
            raise ValueError("发送记录不匹配，已停止")
        if action == "receipt" and background is not None:
            background.add_task(sync_memory, context, binding, event)
        return {"action": "recorded"}
    message = data.get("message", "").strip()
    if action != "bind" and (action != "draft" or not 0 < len(message) <= 500):
        raise ValueError("来信不适合直接回复")
    draft = None
    if action == "draft":
        with closing(connect()) as db:
            draft = db.execute(
                "SELECT reply,state FROM replies WHERE scope=? AND channel=? AND event=? AND message=?",
                (*key, message),
            ).fetchone()
        if draft and draft[1] == "visible":
            return {"action": "skip", "event": event}
        if draft and draft[1] == "processing":
            return {"action": "skip", "event": event, "review": "原任务已登记，请在小X会话查看进度"}
    await require_level()
    if action == "bind":
        await asyncio.to_thread(
            wallet.reception_profile, scope, binding, verified=(data["profile"], data["owner"])
        )
        if background is not None:
            background.add_task(
                sync_memory, context, binding, alias=data.get("alias", "").strip()[:60]
            )
        return {"action": "listen", "scope": binding}
    if draft and (
        draft[1] == "draft" or (channel == "comment" and draft[1] in ("reserved", "unconfirmed"))
    ):
        return {
            "action": "readback" if draft[1] == "reserved" else "send",
            "event": event,
            "scope": binding,
            "reply": draft[0],
            "prior": draft[1],
        }
    try:
        history = exchange(key, "history")
    except ExistingReply:
        return {"action": "skip", "event": event}
    options = inbox_approval(data, binding, message)
    if data.get("media"):
        try:
            urls = json.loads(data["media"])
        except (TypeError, ValueError):
            urls = None
        if (channel != "dm" or not isinstance(urls, list) or not 1 <= len(urls) <= 8
                or not all(isinstance(u, str) and u.startswith(("data:image/", "data:video/")) for u in urls)):
            return {"action": "skip", "event": event, "review": "无法识别来信画面"}
        options["multimodal_attachments"] = [
            {"kind": u[5:].split("/", 1)[0], "data_url": u} for u in urls
        ]
    # Reserve before invoking the shared agent. A second observer cannot launch the same task.
    if channel == "dm" and not exchange(key, "admit", message):
        return {"action": "skip", "event": event}
    reply = await owner_reply(
        request, context, binding, channel, event, message, history, options
    )
    if not isinstance(reply, str) or not reply.strip():
        return {"action": "skip", "event": event, "review": "请在小X原会话查看处理状态"}
    reply = " ".join(reply.splitlines()).strip()
    from app.application.persy_memory_app_service import _SENSITIVE_PATTERN

    if (
        len(reply) > (240 if channel == "dm" else 80)
        or redact_text(reply) != reply
        or _SENSITIVE_PATTERN.search(reply)
    ):
        return {"action": "skip", "event": event, "review": "回复含受保护内容或超出渠道长度"}
    if await request.is_disconnected() or (await asyncio.to_thread(account, context))[1] != binding:
        raise PermissionError("当前接待已终止")
    if not exchange(key, "complete" if channel == "dm" else "draft", message, reply):
        raise ValueError("重复来信，已停止发送")
    return {"action": "send", "event": event, "scope": binding, "reply": reply.strip()}
