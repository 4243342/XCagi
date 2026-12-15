"""Direct reply lane for short conversational turns that need no enterprise evidence.

The lane is a prefilter plus one model decision: only a short, digit-free message
without attachments or a bound runtime task is offered to it, and the model itself
must answer with ``action=reply``. Anything that mentions enterprise data or an
action, and any unparsable decision, defers to the agent runtime instead of
guessing, so business answers never originate here.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import Request

from app.fastapi_routes.xcagi_compat_chat_models import XcagiCompatChatBody
from app.infrastructure.llm.response_completion import strict_json_loads
from app.utils.operational_errors import RECOVERABLE_ERRORS

from .protocols import Context, Payload

logger = logging.getLogger(__name__)

MAX_DIRECT_CHARS = 40
DIRECT_TIMEOUT_SECONDS = 20.0
_HISTORY_LIMIT = 4
_HISTORY_CHARS = 500
_BLOCKING_CONTEXT_KEYS = (
    "agent_runtime_run_id",
    "attachment_upload_ids",
    "artifact_ids",
    "file_context",
    "kitten_analyzer",
)

_ROUTER_PROMPT = (
    "你是 XCMAX 企业助手。只处理当前这一条用户消息："
    "只要涉及企业数据（客户、订单、交付、员工、考勤、财务、库存、合同、报表、文件等）、"
    "业务操作、审批、续办原任务，或需要查询系统才能确认的内容，"
    '输出 {"action":"enterprise"}；不得猜测、编造或引用任何业务数据。'
    "只有寒暄、应答确认、闲聊，或完全不依赖企业数据即可回答的一般问题，"
    '才输出 {"action":"reply","reply":"自然、简洁的中文回复"}。'
    "只输出一个 JSON 对象，不要输出其他文字。"
)


def direct_reply_eligible(body: XcagiCompatChatBody, context: Context) -> bool:
    """Cheap prefilter; the model still owns the final lane decision."""
    from app.application.agent_runtime.chat import is_offline

    if is_offline(body.mode):
        return False
    text = str(body.message or "").strip()
    if not text or len(text) > MAX_DIRECT_CHARS:
        return False
    if any(character.isdigit() for character in text):
        return False
    if any(context.get(key) for key in _BLOCKING_CONTEXT_KEYS):
        return False
    from app.domain.context.session_context import planner_workflow_interrupt_reply
    from app.domain.context.workflow_control_words import CANCEL_WORDS, CONFIRM_WORDS

    if planner_workflow_interrupt_reply(text) is not None:
        return False
    normalized = text.casefold().rstrip(" \t。.!！?？,，")
    if normalized in CANCEL_WORDS or normalized in CONFIRM_WORDS:
        return False
    return True


def _messages(body: XcagiCompatChatBody, context: Context) -> list[dict[str, str]]:
    system = str(body.system_prompt or "").strip()
    messages = [
        {
            "role": "system",
            "content": f"{_ROUTER_PROMPT}\n\n{system}" if system else _ROUTER_PROMPT,
        }
    ]
    history = context.get("_chat_history_messages") or context.get("recent_messages") or []
    for item in list(history)[-_HISTORY_LIMIT:]:
        if not isinstance(item, dict):
            continue
        content = str(item.get("content") or "").strip()
        if not content:
            continue
        role = "assistant" if str(item.get("role") or "") == "assistant" else "user"
        messages.append({"role": role, "content": content[:_HISTORY_CHARS]})
    messages.append({"role": "user", "content": str(body.message or "").strip()})
    return messages


def _decision(response: Any) -> dict[str, Any] | None:
    if not isinstance(response, dict):
        return None
    try:
        content = response["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        return None
    if not isinstance(content, str):
        return None
    try:
        parsed = strict_json_loads(content)
    except (ValueError, RecursionError):
        return None
    if not isinstance(parsed, dict):
        return None
    if parsed.get("action") == "enterprise" and set(parsed) == {"action"}:
        return parsed
    if parsed.get("action") != "reply" or set(parsed) != {"action", "reply"}:
        return None
    reply = parsed.get("reply")
    if not isinstance(reply, str) or not reply.strip():
        return None
    try:
        reply.encode("utf-8")
    except UnicodeEncodeError:
        return None
    return parsed


def _payload(reply: str) -> Payload:
    from .reply_payload import _xcagi_compat_reply_payload

    payload = _xcagi_compat_reply_payload(reply)
    data = payload.get("data")
    data = data if isinstance(data, dict) else {}
    data.update(action="chat_reply", lane="direct", model_called=True)
    payload["data"] = data
    payload["message"] = reply
    return payload


async def direct_reply(
    request: Request, body: XcagiCompatChatBody, context: Context
) -> Payload | None:
    """Answer a purely conversational turn, or return ``None`` for the agent lane."""
    if not direct_reply_eligible(body, context):
        return None
    from app.infrastructure.llm.model_admission import model_rate_limit_scope
    from app.infrastructure.persona.llm_client_adapter import PersonaLlmClient
    from app.infrastructure.tenant_scope import tenant_scope

    tenant_id = context.get("tenant_id")
    client = PersonaLlmClient(temperature=0.3, max_tokens=600)
    try:
        with (
            tenant_scope(int(tenant_id) if tenant_id is not None else None),
            model_rate_limit_scope(context),
        ):
            async with asyncio.timeout(DIRECT_TIMEOUT_SECONDS):
                response = await client.chat_completion(_messages(body, context))
    except RECOVERABLE_ERRORS:
        logger.warning("direct reply unavailable; deferring to the agent runtime", exc_info=True)
        return None
    except RuntimeError as exc:
        # Provider credentials resolve lazily inside the client adapter. A
        # deployment without them cannot answer here either; the agent runtime
        # owns that same failure, so this lane must only defer.
        logger.warning("direct reply skipped: %s", exc)
        return None
    decision = _decision(response)
    if decision is None or decision.get("action") != "reply":
        logger.info("direct reply declined action=%r", (decision or {}).get("action"))
        return None
    reply = decision["reply"].strip()
    from app.application.agent_orchestrator.chat_trace import attach_chat_trace_run

    return attach_chat_trace_run(
        _payload(reply),
        message=str(body.message or ""),
        runtime_context=context,
        user_id=body.user_id,
        source=body.source,
        channel="compat_chat_stream_direct",
    )


__all__ = ["DIRECT_TIMEOUT_SECONDS", "MAX_DIRECT_CHARS", "direct_reply", "direct_reply_eligible"]
