"""本机微信自动回复：把 OCR 识别到的最新来信交给当前小X模型与知识库生成回复。"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import uuid
from typing import Any

logger = logging.getLogger(__name__)

_MAX_MESSAGE = 1000
_MAX_REPLY = 480


def build_wechat_prompt(contact: str, message: str, history: list[str], is_group: bool) -> str:
    scene = f"微信群「{contact}」" if is_group else f"微信好友「{contact}」"
    recent = "\n".join(str(line)[:200] for line in history[-8:] if str(line).strip())
    history_block = f"最近聊天片段（仅供参考）：\n{recent}\n\n" if recent else ""
    return (
        f"你正在本机微信上替用户回复{scene}发来的消息。\n"
        f"{history_block}对方最新发来：{message[:_MAX_MESSAGE]}\n\n"
        "请用自然、真诚的中文口语直接回复对方（1到3句，不要Markdown、不要代码块、不要解释你是模型，"
        "只输出要发给对方的那句话）。这里只做聊天对话，不要执行电脑操作，也不要调用有副作用的工具。"
    )


def clean_wechat_reply(text: Any) -> str:
    value = str(text or "").strip()
    value = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", value).strip()
    value = re.sub(r"[ \t]+", " ", value).strip()
    if len(value) > _MAX_REPLY:
        value = value[:_MAX_REPLY].rstrip() + "…"
    return value


def _safe_context(context: dict[str, Any], contact: str, message: str, is_group: bool) -> dict[str, Any]:
    safe = {k: v for k, v in context.items() if isinstance(v, (str, int, float, bool)) or v is None}
    digest = hashlib.sha256(contact.encode("utf-8")).hexdigest()[:24]
    safe["conversation_id"] = f"wechat-auto-{digest}"
    safe["turn_id"] = uuid.uuid4().hex
    # 全渠道共享同一份小X个人记忆：微信来信只作为本轮记忆来源，不再关闭捕获。
    safe["memory_capture_enabled"] = True
    safe["memory_recall_query"] = message[:_MAX_MESSAGE]
    safe["memory_capture_message"] = (
        f"微信{'群' if is_group else '好友'}「{contact}」发来：{message[:_MAX_MESSAGE]}"
    )
    return safe


def sync_wechat_memory(
    context: dict[str, Any], contact: str, message: str, reply: str, is_group: bool
) -> None:
    """把已生成的微信接待对话写入本人共享的个人记忆，供桌面小X及其他渠道召回。"""
    from app.application.agent_task_context import authorized_personal_memory_id
    from app.application.ai_feature_isolation import SMART_CHAT, ai_feature_channel
    from app.application.persy_memory_app_service import _SENSITIVE_PATTERN
    from app.domain.shared_services.user_memory_service import get_user_memory_service
    from app.security.secrets_redactor import redact_text

    owner = authorized_personal_memory_id(context)
    if not owner:
        return
    text = f"{message}\n{reply}"
    if _SENSITIVE_PATTERN.search(text) or redact_text(text) != text:
        return
    scene = f"微信群「{contact}」" if is_group else f"微信好友「{contact}」"
    digest = hashlib.sha256(
        f"{context.get('turn_id') or ''}:{contact}".encode("utf-8")
    ).hexdigest()
    with ai_feature_channel(SMART_CHAT):
        get_user_memory_service().propose_memory_candidate(
            owner,
            "episodic",
            "wechat:" + digest,
            {
                "statement": f"{scene}对话。对方说「{message[:120]}」，小X回复「{reply[:160]}」。",
                "ai_feature_channel": SMART_CHAT,
            },
            source="chat_trace",
            evidence=[
                {
                    "source": "wechat",
                    "kind": "delivery_receipt",
                    "contact": contact,
                    "event": str(context.get("turn_id") or ""),
                }
            ],
            activate_personal_capture=True,
        )


async def generate_reply(request: Any, context: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
    from app.application.ai_chat.compat.models import XcagiCompatChatBody
    from app.application.ai_chat.compat.entry import execute_compat_chat

    message = str(body.get("message") or "").strip()
    contact = str(body.get("contact") or "对方").strip()[:80] or "对方"
    if not message:
        return {"action": "skip", "reason": "未识别到有效文字消息"}
    raw_history = body.get("history")
    history = [str(item) for item in raw_history] if isinstance(raw_history, list) else []
    prompt = build_wechat_prompt(contact, message, history, bool(body.get("is_group")))
    chat_body = XcagiCompatChatBody(
        message=prompt,
        source="wechat_auto",
        context=_safe_context(context, contact, message, bool(body.get("is_group"))),
    )
    try:
        result = await asyncio.wait_for(execute_compat_chat(request, chat_body), timeout=90)
    except Exception as exc:  # noqa: BLE001 - 模型或超时失败返回可展示原因
        logger.warning("微信自动回复模型失败 contact=%s error=%s", contact, type(exc).__name__)
        return {"action": "skip", "reason": f"小X生成回复失败（{type(exc).__name__}）", "error": str(exc)[:120]}
    reply = clean_wechat_reply(result.get("response") or result.get("message"))
    if not reply or result.get("success") is False:
        return {"action": "skip", "reason": "小X未给出可用回复"}
    try:
        await asyncio.to_thread(
            sync_wechat_memory,
            context,
            contact,
            message,
            reply,
            bool(body.get("is_group")),
        )
    except Exception:  # noqa: BLE001 - 记忆写入失败不影响已生成的回复
        logger.warning("微信接待记忆写入失败 contact=%s", contact)
    return {"action": "send", "reply": reply, "event": str(body.get("event") or ""), "status": "已生成回复"}
