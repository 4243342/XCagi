"""
XCAGI 前端兼容 API — AI 聊天辅助函数与数据模型。

供 xcagi_compat_chat / xcagi_compat_misc 等模块复用。
"""

from __future__ import annotations

import threading
import time
from typing import Any

from fastapi import Request

from app.application.agent_orchestrator.chat_trace import (
    attach_chat_trace_run as attach_chat_trace_run,
)
from app.application.ai_chat.compat.helpers import (
    _chat_read_token_required_payload,
    _chat_request_subject,
    _message_requires_db_read_token,
)
from app.application.ai_chat.compat.helpers import (
    _xcagi_chat_timeout_error_payload as _xcagi_chat_timeout_error_payload,
)
from app.application.ai_chat.compat.helpers import (
    _xcagi_chat_timeout_seconds as _xcagi_chat_timeout_seconds,
)
from app.application.ai_chat.compat.helpers import (
    _xcagi_stream_first_token_timeout_seconds as _xcagi_stream_first_token_timeout_seconds,
)
from app.application.ai_chat.compat.helpers import (
    _xcagi_stream_idle_notice_seconds as _xcagi_stream_idle_notice_seconds,
)
from app.application.ai_chat.compat.models import (
    XcagiCompatChatBatchBody as XcagiCompatChatBatchBody,
)
from app.application.ai_chat.compat.models import XcagiCompatChatBody as XcagiCompatChatBody
from app.application.ai_chat.compat.models import (
    _market_connection_label as _market_connection_label,
)
from app.application.ai_chat.compat.models import (
    _model_upstream_http_exc as _model_upstream_http_exc,
)
from app.application.ai_chat.compat.models import (
    _xcagi_chat_http_exc as _xcagi_chat_http_exc,
)
from app.application.ai_chat.compat.reply_payload import (
    _xcagi_compat_reply_payload as _xcagi_compat_reply_payload,
)
from app.application.modstore_conversation_app import (
    create_modstore_openai_client_from_request as create_modstore_openai_client_from_request,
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
from app.infrastructure.llm.client import set_mode as set_llm_mode  # noqa: F401

_CHAT_DB_READ_GRACE_SEC = 5 * 60
_chat_db_read_grace_lock = threading.Lock()
_chat_db_read_grace_until: dict[str, float] = {}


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


_extract_excel_paths_from_message = session_excel_context.extract_excel_paths_from_message
_extract_excel_paths_from_context = session_excel_context.extract_excel_paths_from_context
_merge_runtime_context_with_message_paths = (
    session_excel_context.merge_runtime_context_with_message_paths
)


from app.fastapi_routes.domains.conversation.stream_helpers import (
    _sse_event_line as _sse_event_line,
)
from app.fastapi_routes.domains.conversation.stream_helpers import (
    _thinking_steps_from_planner_stream_text as _thinking_steps_from_planner_stream_text,
)
from app.fastapi_routes.domains.conversation.stream_helpers import (
    _xcagi_planner_stream_bytes as _xcagi_planner_stream_bytes,
)
from app.fastapi_routes.domains.conversation.stream_helpers import (
    _xcagi_planner_stream_bytes_async as _xcagi_planner_stream_bytes_async,
)
from app.fastapi_routes.domains.conversation.stream_helpers import (
    strip_planner_stream_markers as strip_planner_stream_markers,
)
