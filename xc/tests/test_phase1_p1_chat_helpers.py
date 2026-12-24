"""COVERAGE_RAMP Phase 1 (p1-p0-core): conversation helpers + xcagi_compat_chat_helpers."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app.application.ai_chat.compat.helpers import (
    _chat_db_read_grace_seconds_left,
    _chat_request_subject,
    _touch_chat_db_read_grace,
)


def _req(**headers: str) -> Request:
    hdrs = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "path": "/chat",
        "headers": hdrs,
        "query_string": b"",
        "client": ("10.0.0.2", 9000),
    }
    return Request(scope)


def test_chat_request_subject_stable() -> None:
    req = _req(user_agent="TestAgent/1.0")
    s1 = _chat_request_subject(req)
    s2 = _chat_request_subject(req)
    assert s1 == s2
    assert "10.0.0.2" in s1


def test_chat_db_read_grace_lifecycle() -> None:
    from app.application.ai_chat.compat.helpers import _chat_db_read_grace_until

    _chat_db_read_grace_until.clear()
    req = _req()
    _touch_chat_db_read_grace(req)
    assert _chat_db_read_grace_seconds_left(req) > 0


