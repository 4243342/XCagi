"""
XCAGI 前端兼容 API — AI 聊天辅助函数与数据模型。

供 xcagi_compat_chat / xcagi_compat_misc 等模块复用。
"""

from __future__ import annotations

import asyncio as asyncio
import hashlib
import json
import logging
import os
import re
import threading
import time
from typing import Any

from fastapi import HTTPException, Request

from app.application.agent_orchestrator.chat_trace import (
    attach_chat_trace_run as attach_chat_trace_run,
)
from app.application.ai_chat.compat.reply_payload import (
    _xcagi_compat_reply_payload as _xcagi_compat_reply_payload,
)
from app.application.modstore_conversation_app import (
    create_modstore_openai_client_from_request as create_modstore_openai_client_from_request,
)
from app.application.planner_display_markers import (
    _thinking_steps_from_planner_stream_text as _thinking_steps_from_planner_stream_text,
)
from app.domain.ai.tier import runtime_context_with_tier as runtime_context_with_tier
from app.domain.app_pure.chat_reply_safety import (
    sanitize_model_chat_reply as sanitize_model_chat_reply,
)
from app.domain.context import session_excel_context
from app.domain.context.session_context import (
    planner_workflow_interrupt_reply as planner_workflow_interrupt_reply,
)
from app.domain.context.session_context import (
    runtime_context_after_workflow_interrupt as runtime_context_after_workflow_interrupt,
)
from app.infrastructure.auth.db_token import effective_db_read_token
from app.infrastructure.chat_stream_lifetime import StreamLifetime, StreamWorker, current_lifetime
from app.infrastructure.llm.client import set_mode as set_llm_mode  # noqa: F401
from app.utils.operational_errors import BOUNDARY_ERRORS as BOUNDARY_ERRORS
from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)
_STREAM_SAFETY_STORE_TIMEOUT = 5.0
_CHAT_DB_READ_GRACE_SEC = 5 * 60
_chat_db_read_grace_lock = threading.Lock()
_chat_db_read_grace_until: dict[str, float] = {}
_CHAT_DB_READ_ACTION_RE = re.compile(r"(查看|查询|检索|读取|看|浏览|导出)", re.IGNORECASE)
_CHAT_RAW_DB_SUBJECT_RE = re.compile(
    r"(数据库|数据表|表结构|schema|sql|SQL|raw|原始|全库|整库|数据库文件)",
    re.IGNORECASE,
)
_CHAT_CONTROLLED_BUSINESS_DB_RE = re.compile(
    r"(产品库|客户库|客户信息|购买单位|物料库|原材料|发货记录|出货记录|业务库)",
    re.IGNORECASE,
)
_CHAT_RAW_DB_STRONG_RE = re.compile(
    r"(原始|raw|SQL|sql|表结构|schema|全库|整库|数据表|数据库文件|导出数据库|备份数据库)",
    re.IGNORECASE,
)
_CHAT_DB_READ_INTENT_RE = re.compile(
    r"(查看|查询|检索|读取|看|浏览|导出).*(数据库|数据表|表结构|schema|sql|SQL|raw|原始|全库|整库|数据库文件|产品库|客户库|物料库|业务库)",
    re.IGNORECASE,
)


def _chat_request_subject(request: Request) -> str:
    xff = str(request.headers.get("x-forwarded-for") or "").strip()
    ip = xff.split(",")[0].strip() if xff else ""
    if not ip:
        client = getattr(request, "client", None)
        ip = str(getattr(client, "host", "") or "").strip()
    if not ip:
        ip = "unknown"
    ua = str(request.headers.get("user-agent") or "").strip()
    ua_fingerprint = (
        hashlib.sha1(ua.encode("utf-8"), usedforsecurity=False).hexdigest()[:12] if ua else "na"
    )
    return f"{ip}|{ua_fingerprint}"


def _chat_db_read_grace_seconds_left(request: Request) -> int:
    now = time.time()
    subject = _chat_request_subject(request)
    with _chat_db_read_grace_lock:
        until = float(_chat_db_read_grace_until.get(subject) or 0.0)
        if until <= now:
            _chat_db_read_grace_until.pop(subject, None)
            return 0
        return int(until - now)


def _touch_chat_db_read_grace(request: Request) -> int:
    now = time.time()
    subject = _chat_request_subject(request)
    until = now + _CHAT_DB_READ_GRACE_SEC
    with _chat_db_read_grace_lock:
        _chat_db_read_grace_until[subject] = until
    return _CHAT_DB_READ_GRACE_SEC


def _message_requires_db_read_token(message: str) -> bool:
    text = str(message or "").strip()
    if not text:
        return False
    # Controlled business reads (产品库/客户库/物料库等) are normal assistant
    # capabilities and must not be blocked by the raw database token gate.
    if _CHAT_CONTROLLED_BUSINESS_DB_RE.search(text) and not _CHAT_RAW_DB_STRONG_RE.search(text):
        return False
    if not _CHAT_DB_READ_ACTION_RE.search(text):
        return False
    return bool(_CHAT_RAW_DB_SUBJECT_RE.search(text))


def _runtime_context_with_authenticated_actor(
    request: Request,
    runtime_context: dict[str, Any] | None,
) -> dict[str, Any]:
    """Propagate a server session identity; anonymous chat carries no tool claim."""
    from app.application.agent_orchestrator.runtime_context import (
        request_runtime_context,
        without_runtime_identity,
    )

    context = without_runtime_identity(dict(runtime_context or {}))
    try:
        context = request_runtime_context(request, context)
    except HTTPException as exc:
        from app.infrastructure.auth.dependencies import session_id_from_request

        if exc.status_code != 401 or session_id_from_request(request):
            raise
        return context
    # Retain the chat adapter's integer aliases; the sealed binding is unchanged.
    context["local_user_id"] = int(context["user_id"])
    context["actor_id"] = int(context["user_id"])
    if context.get("tenant_id"):
        context["tenant_id"] = int(context["tenant_id"])
    if not getattr(request.state, "tutorial_active", False):
        from app.application.tenant_workspace_prefs import workspace_execution_level
        from app.infrastructure.auth.agent_mod_scope import AgentModAuthorizationError
        from app.infrastructure.xiaox.binding import XiaoxBindingError

        try:
            level = workspace_execution_level(context)
        except AgentModAuthorizationError as exc:
            raise HTTPException(
                403, {"error_code": "owner_changed", "message": "登录授权已变化，请重新登录。"}
            ) from exc
        except XiaoxBindingError as exc:
            raise HTTPException(403, {"error_code": exc.code, "message": str(exc)}) from exc
        if level is not None:
            context["execution_autonomy_level"] = level
    return context


def _chat_read_token_required_payload(message: str) -> dict[str, Any]:
    _ = message
    return {
        "requires_token": True,
        "token_name": "DB_READ_TOKEN",
        "token_description": "一级数据库查看令牌（授权后 5 分钟内可复用）",
        "message": "该操作需要一级数据库查看令牌。请先完成一级令牌验证后重试。",
    }


def _ensure_chat_db_read_authorized(
    request: Request,
    *,
    message: str,
    provided_token: str | None,
) -> tuple[bool, dict[str, Any] | None]:
    expected = effective_db_read_token()
    if not expected:
        return True, None
    if not _message_requires_db_read_token(message):
        return True, None
    if _chat_db_read_grace_seconds_left(request) > 0:
        return True, None
    got = str(provided_token or "").strip()
    if got and got == expected:
        _touch_chat_db_read_grace(request)
        return True, None
    return False, _chat_read_token_required_payload(message)


from app.application.ai_chat.compat.models import (
    XcagiCompatChatBatchBody as XcagiCompatChatBatchBody,
)
from app.application.ai_chat.compat.models import (
    XcagiCompatChatBody as XcagiCompatChatBody,
)
from app.application.ai_chat.compat.models import (
    _market_connection_label as _market_connection_label,
)
from app.application.ai_chat.compat.models import (
    _xcagi_chat_http_exc as _xcagi_chat_http_exc,
)

_extract_excel_paths_from_message = session_excel_context.extract_excel_paths_from_message
_extract_excel_paths_from_context = session_excel_context.extract_excel_paths_from_context
_merge_runtime_context_with_message_paths = (
    session_excel_context.merge_runtime_context_with_message_paths
)


_CHAT_TIMEOUT_CEILING_SECONDS = 600.0


def _xcagi_chat_timeout_seconds() -> float:
    raw = os.environ.get("XCAGI_CHAT_TIMEOUT_SEC", "120").strip()
    try:
        v = float(raw)
        return max(5.0, min(v, _CHAT_TIMEOUT_CEILING_SECONDS))
    except ValueError:
        return 120.0


def _xcagi_stream_first_token_timeout_seconds() -> float:
    raw = os.environ.get("XCAGI_CHAT_STREAM_FIRST_TOKEN_TIMEOUT_SEC", "20").strip()
    try:
        value = float(raw)
    except ValueError:
        value = 20.0
    return max(3.0, min(value, 120.0))


def _xcagi_stream_idle_notice_seconds() -> float:
    raw = os.environ.get("XCAGI_CHAT_STREAM_IDLE_NOTICE_SEC", "12").strip()
    try:
        value = float(raw)
    except ValueError:
        value = 12.0
    return max(5.0, min(value, 60.0))


def _xcagi_chat_timeout_error_payload(timeout: float) -> dict:
    msg = f"对话观察超时（>{int(timeout)} 秒），原任务执行结果尚未确认，请核对原任务，勿重复提交。"
    return {
        "success": False,
        "execution_outcome": "unknown",
        "requires_reconciliation": True,
        "message": msg,
        "response": msg,
        "data": {"text": msg, "response": msg},
    }


def _sse_event_line(payload: dict) -> bytes:
    from app.neuro_bus.tracer import get_trace_context

    # The producer's original IDs survive persistence/replay. Never turn a
    # transport "done" into an execution success or assign a replay a new span.
    result = payload.get("result")
    original = payload if payload.get("trace_id") else result if isinstance(result, dict) else {}
    context = (
        {key: original[key] for key in ("trace_id", "span_id", "request_id") if original.get(key)}
        if original.get("trace_id")
        else get_trace_context()
    )
    data = {**context, **payload}
    return ("data: " + json.dumps(data, ensure_ascii=False) + "\n\n").encode("utf-8")


def _sse_chunk_reports_running_tool(item: object) -> bool:
    """True when a chunk says an authorized tool is still executing."""
    if not isinstance(item, (bytes, bytearray)):
        return False
    for line in bytes(item).decode("utf-8", errors="ignore").splitlines():
        stripped = line.strip()
        if not stripped.startswith("data:"):
            continue
        try:
            payload = json.loads(stripped[5:])
        except json.JSONDecodeError:
            continue
        if (
            isinstance(payload, dict)
            and payload.get("type") == "tool_progress"
            and payload.get("phase") == "running"
        ):
            return True
        # 结构化工具事件同样证明执行仍在推进，需要重置对话预算。
        if isinstance(payload, dict) and payload.get("type") == "tool_call":
            return True
    return False


def _sse_payload_with_run_id(payload: dict[str, Any], run_id: str | None) -> dict[str, Any]:
    if not run_id:
        return payload
    enriched = dict(payload)
    enriched["run_id"] = run_id
    enriched["agent_run_id"] = run_id
    return enriched


def _observe_original_batch(request: Request, body: XcagiCompatChatBody) -> dict | None:
    from app.application.elt.batch_continuation import active_batch_turn
    from app.application.task_conversation_store import durable_user_id, task_conversation_store
    from app.infrastructure.auth.dependencies import resolve_session_user
    from app.infrastructure.tenant_scope import current_tenant_id
    from app.request_active_mod_ctx import get_request_active_mod_id

    context = body.context or {}
    session = str(context.get("session_id") or context.get("conversation_id") or "")
    turn_id = str(context.get("turn_id") or "")
    tenant = current_tenant_id()
    if not (session and turn_id and tenant):
        return None
    owner = durable_user_id(getattr(resolve_session_user(request), "id", None))
    if owner is None:
        return None
    snapshot = task_conversation_store.memory_snapshot(session_id=session, user_id=owner)
    if snapshot is None:
        return None
    return active_batch_turn(
        owner=str(owner),
        tenant=str(tenant),
        mod=get_request_active_mod_id() or "",
        session=session,
        revision=snapshot["revision"],
        turn_id=turn_id,
    )


async def _xcagi_planner_stream_bytes_async(
    request: Request, body: XcagiCompatChatBody, *, ai_tier: str
):
    """Async generator wrapper around _xcagi_planner_stream_bytes.

    Runs the sync generator in a bounded background bridge.
    For an authenticated detached producer, a durably admitted Agent run owns
    execution deadlines; a chat observation timeout must not cancel that run.
    Cancellation closes only owned model reads; executed tools are not undone.  This avoids the
    Starlette BaseHTTPMiddleware / anyio thread-pool deadlock that occurs when
    a sync StreamingResponse generator is iterated via iterate_in_threadpool
    while the middleware task-group is still open.
    """
    from app.application.agent_task_context import observed_chat_run

    receipt = observed_chat_run.get()
    turn_id = str((body.context or {}).get("turn_id") or "")

    def admitted_run() -> bool:
        return bool(
            turn_id
            and receipt
            and receipt.get("turn_id") == turn_id
            and receipt.get("run_id")
        )

    lifetime = StreamLifetime()
    token = current_lifetime.set(lifetime)
    try:
        worker = StreamWorker(lambda: _xcagi_planner_stream_bytes(request, body, ai_tier=ai_tier))
    finally:
        current_lifetime.reset(token)
    started_at = time.monotonic()
    absolute_cap = started_at + _CHAT_TIMEOUT_CEILING_SECONDS
    deadline = started_at + _xcagi_chat_timeout_seconds()
    receive_deadline = min(deadline, started_at + _xcagi_stream_first_token_timeout_seconds())
    try:
        while True:
            try:
                item = await asyncio.wait_for(
                    worker.receive(), timeout=max(0.0, receive_deadline - time.monotonic())
                )
            except TimeoutError as error:
                # Only an observer wait timeout is non-terminal. In particular,
                # StreamReceiptPersistenceError is a TimeoutError subclass and
                # must still fail closed. Real runtime limits remain authoritative.
                if type(error) is not TimeoutError or not admitted_run() or lifetime.stopped.is_set():
                    raise
                deadline = receive_deadline = time.monotonic() + _xcagi_chat_timeout_seconds()
                continue
            # Before durable admission the existing chat ceiling still applies.
            # Afterwards observation may continue beyond it; the runtime enforces
            # the original task's own execution, model, tool and budget limits.
            if _sse_chunk_reports_running_tool(item):
                deadline = time.monotonic() + _xcagi_chat_timeout_seconds()
                if not admitted_run():
                    deadline = min(absolute_cap, deadline)
            receive_deadline = deadline
            if item is worker.END:
                break
            if isinstance(item, Exception):
                if lifetime.run_snapshot is not None:
                    lifetime.cancel("producer_error")
                    status_code = 500
                    try:
                        from app.application.agent_orchestrator.chat_trace import (
                            mark_chat_stream_interrupted,
                        )

                        await asyncio.wait_for(
                            asyncio.to_thread(
                                mark_chat_stream_interrupted,
                                lifetime.run_snapshot,
                                pending=not worker.finished.is_set(),
                                reason="producer_error",
                            ),
                            timeout=_STREAM_SAFETY_STORE_TIMEOUT,
                        )
                    except BOUNDARY_ERRORS:
                        status_code = 503
                        logger.warning("stream interruption persistence unavailable", exc_info=True)
                    yield _sse_event_line(
                        _sse_payload_with_run_id(
                            {
                                "type": "error",
                                "status_code": status_code,
                                "message": "对话处理中断，业务结果尚未确认，请核对任务，勿重复提交。",
                                "execution_outcome": "unknown",
                                "requires_reconciliation": True,
                            },
                            getattr(lifetime.run_snapshot, "run_id", None),
                        )
                    )
                else:
                    yield _sse_event_line(
                        {"type": "error", "message": str(item).strip() or item.__class__.__name__}
                    )
                break
            yield item
    except TimeoutError as error:
        try:
            active_turn = await asyncio.wait_for(
                asyncio.to_thread(_observe_original_batch, request, body),
                timeout=_STREAM_SAFETY_STORE_TIMEOUT,
            )
        except RECOVERABLE_ERRORS:
            active_turn = None
        if active_turn is not None:
            text = (
                "原导入任务的写入回执待核对。"
                if active_turn["status"] == "blocked"
                else "导入任务仍在后台，可继续查看原任务进度。"
            )
            yield _sse_event_line(
                {
                    "type": "done",
                    "result": {
                        "success": True,
                        "response": text,
                        "message": text,
                        "run_id": active_turn["run_id"],
                        "active_turn": active_turn,
                        "data": {"action": "workflow_waiting"},
                    },
                }
            )
            return
        reason = getattr(error, "reason", "observation_timeout")
        lifetime.cancel(reason)
        status_code = getattr(error, "status_code", 504)
        try:
            if lifetime.run_snapshot is not None:
                from app.application.agent_orchestrator.chat_trace import (
                    mark_chat_stream_interrupted,
                )

                await asyncio.wait_for(
                    asyncio.to_thread(
                        mark_chat_stream_interrupted,
                        lifetime.run_snapshot,
                        pending=True,
                        reason=reason,
                    ),
                    timeout=_STREAM_SAFETY_STORE_TIMEOUT,
                )
        except BOUNDARY_ERRORS as persistence_error:  # Request boundary; preserve unknown outcome.
            status_code = 503
            logger.warning(
                "stream interruption persistence unavailable (%s)",
                type(persistence_error).__name__,
            )
        yield _sse_event_line(
            _sse_payload_with_run_id(
                {
                    "type": "error",
                    "status_code": status_code,
                    "message": "对话观察超时；后台执行结果尚未确认，请核对任务，勿重复提交。",
                    "execution_outcome": "unknown",
                    "requires_reconciliation": True,
                },
                getattr(lifetime.run_snapshot, "run_id", None),
            )
        )
    finally:
        lifetime.cancel()
        worker.close()


from app.application.ai_chat.compat.stream_worker import (
    _xcagi_planner_stream_bytes as _xcagi_planner_stream_bytes,
)
