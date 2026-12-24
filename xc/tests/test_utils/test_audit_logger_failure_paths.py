"""COVERAGE_RAMP C3.0: 审计日志失败回退 / append_audit_event 错误路径。

覆盖：
- audit_log 输出 JSON 行
- audit_log 调用 append_audit_event 但失败时静默
- append_audit_event 未配置 AUDIT_LOG_PATH 时跳过
- append_audit_event 父目录创建
- append_audit_event 写入异常被吞掉
- append_audit_event 自动补 ts 字段
"""

from __future__ import annotations

import json
import os
from unittest.mock import patch

import pytest


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch):
    import logging

    monkeypatch.delenv("AUDIT_LOG_PATH", raising=False)
    audit_logger = logging.getLogger("audit")
    disabled = audit_logger.disabled
    audit_logger.disabled = False
    yield
    audit_logger.disabled = disabled


def test_audit_log_emits_json(monkeypatch: pytest.MonkeyPatch, caplog):
    import logging

    from app.utils.logging import audit_logger
    from app.utils.logging.audit_logger import audit_log

    # 阻断对 append_audit_event 的真实调用（避免 os env 副作用）
    with patch.object(audit_logger, "append_audit_event") as m:
        with caplog.at_level(logging.INFO, logger="audit"):
            audit_log("login", "u-1", "127.0.0.1", {"success": True})
    # 主 logger 收到 json
    body = json.loads(caplog.records[0].getMessage())
    assert body["event_type"] == "login"
    assert body["user_id"] == "u-1"
    assert body["ip_address"] == "127.0.0.1"
    assert body["details"] == {"success": True}
    assert body["success"] is True
    # 副作用：调用了 append_audit_event
    m.assert_called_once()
    rec = m.call_args[0][0]
    assert rec["action"] == "login"
    assert rec["actor"] == "u-1"


def test_audit_log_failure_path(monkeypatch: pytest.MonkeyPatch, caplog):
    """append_audit_event 抛错时，audit_log 必须静默（不能向上抛）。"""
    import logging

    from app.utils.logging import audit_logger
    from app.utils.logging.audit_logger import audit_log

    def boom(_):
        raise OSError("disk full")

    with patch.object(audit_logger, "append_audit_event", side_effect=boom):
        with caplog.at_level(logging.INFO, logger="audit"):
            audit_log("logout", None, None, {"k": "v"}, success=False)  # 不抛错
    body = json.loads(caplog.records[0].getMessage())
    assert body["success"] is False
    assert body["user_id"] is None


def test_audit_log_user_id_none_serialized():
    """当 user_id 为 None 时，actor 应为 None 而非 'None'。"""
    from app.utils.logging import audit_logger
    from app.utils.logging.audit_logger import audit_log

    with patch.object(audit_logger, "append_audit_event") as m:
        audit_log("x", None, "ip", {})
    rec = m.call_args[0][0]
    assert rec["actor"] is None


def test_audit_log_ip_none_serialized():
    from app.utils.logging import audit_logger
    from app.utils.logging.audit_logger import audit_log

    with patch.object(audit_logger, "append_audit_event") as m:
        audit_log("x", "u", None, {})
    rec = m.call_args[0][0]
    assert rec["client_host"] is None


def test_append_audit_event_skips_when_no_path():
    from app.utils.logging.audit_events import append_audit_event

    with patch.dict(os.environ, {}, clear=True):
        os.environ.pop("AUDIT_LOG_PATH", None)
        # 不配置路径 → 直接返回
        append_audit_event({"action": "x"})  # 不抛错


def test_append_audit_event_writes_line(tmp_path, monkeypatch: pytest.MonkeyPatch):
    from app.utils.logging import audit_events
    from app.utils.logging.audit_events import append_audit_event

    p = tmp_path / "audit.jsonl"
    monkeypatch.setattr(audit_events, "audit_log_path", lambda: str(p))
    append_audit_event({"action": "login", "actor": "u-1"})
    line = p.read_text(encoding="utf-8").strip()
    rec = json.loads(line)
    assert rec["action"] == "login"
    assert rec["actor"] == "u-1"
    assert "ts" in rec


def test_append_audit_event_keeps_existing_ts(tmp_path, monkeypatch: pytest.MonkeyPatch):
    from app.utils.logging import audit_events
    from app.utils.logging.audit_events import append_audit_event

    p = tmp_path / "audit.jsonl"
    monkeypatch.setattr(audit_events, "audit_log_path", lambda: str(p))
    append_audit_event({"action": "x", "ts": "2026-01-01T00:00:00Z"})
    rec = json.loads(p.read_text(encoding="utf-8").strip())
    assert rec["ts"] == "2026-01-01T00:00:00Z"


def test_append_audit_event_creates_parent_dir(tmp_path, monkeypatch: pytest.MonkeyPatch):
    from app.utils.logging import audit_events
    from app.utils.logging.audit_events import append_audit_event

    p = tmp_path / "nested" / "dir" / "a.jsonl"
    monkeypatch.setattr(audit_events, "audit_log_path", lambda: str(p))
    append_audit_event({"action": "x"})
    assert p.is_file()


def test_append_audit_event_open_failure_silent(tmp_path, monkeypatch: pytest.MonkeyPatch):
    from app.utils.logging import audit_events
    from app.utils.logging.audit_events import append_audit_event

    monkeypatch.setattr(audit_events, "audit_log_path", lambda: "/dev/null/forbidden/path")
    # open 必定失败；append_audit_event 必须吞掉
    assert append_audit_event({"action": "x"}) is False


@pytest.mark.parametrize("argument", ["details", "payload"])
def test_audit_sinks_remove_credentials_and_keep_event_identity(
    tmp_path, monkeypatch: pytest.MonkeyPatch, caplog, argument
):
    from app.utils.logging.audit_logger import audit_log

    path = tmp_path / "audit.jsonl"
    monkeypatch.setenv("AUDIT_LOG_PATH", str(path))
    details = {
        "tenant_id": "tenant-a",
        "task_id": "task-a",
        "tool_id": "customers",
        "reason": "permission_denied",
        "PASSWORD": "audit-test-password",
        "nested": [{"X-API-Key": "audit-test-key", "count": 2}],
        "extra": ({"session_id": "audit-test-session", "success": False},),
        "note": "Authorization: Bearer audit-test-bearer",
    }
    audit_id = audit_log(
        "security.tool_permission_denied",
        actor_id="user-a",
        ip="127.0.0.1",
        success=False,
        severity="warning",
        **{argument: details},
    )
    logged = json.loads(caplog.records[0].getMessage())
    stored = json.loads(path.read_text())
    assert logged["audit_id"] == stored["audit_id"] == audit_id
    assert logged["event_type"] == stored["action"] == "security.tool_permission_denied"
    assert logged["user_id"] == stored["actor"] == "user-a"
    assert logged["ip_address"] == stored["client_host"] == "127.0.0.1"
    assert logged["success"] is stored["success"] is False
    assert logged["severity"] == stored["severity"] == "warning"
    assert logged["details"] == stored["details"]
    assert "<redacted>" in logged["details"].pop("note")
    assert logged["details"] == {
        "tenant_id": "tenant-a",
        "task_id": "task-a",
        "tool_id": "customers",
        "reason": "permission_denied",
        "nested": [{"count": 2}],
        "extra": [{"success": False}],
    }
    for value in ("password", "key", "session", "bearer"):
        assert f"audit-test-{value}" not in caplog.text + path.read_text()
    assert details["PASSWORD"] == "audit-test-password"
    assert details["nested"][0]["X-API-Key"] == "audit-test-key"


def test_direct_audit_append_sanitizes_nested_credentials_without_object_repr(
    tmp_path, monkeypatch: pytest.MonkeyPatch
):
    from app.utils.logging.audit_events import append_audit_event

    class Opaque:
        def __str__(self):
            raise AssertionError("arbitrary audit objects must not be stringified")

    path = tmp_path / "audit.jsonl"
    monkeypatch.setenv("AUDIT_LOG_PATH", str(path))
    append_audit_event(
        {
            "action": "handoff",
            "actor": "user-a",
            "cookie": "audit-test-cookie",
            "details": {"authorization": "audit-test-authorization", "object": Opaque()},
        }
    )
    stored = json.loads(path.read_text())
    assert stored["action"] == "handoff"
    assert stored["actor"] == "user-a"
    assert "cookie" not in stored
    assert stored["details"] == {"object": "<omitted>"}


def test_audit_receipt_requires_confirmed_append(tmp_path, monkeypatch):
    from app.utils.logging.audit_logger import audit_log

    assert audit_log("not-configured") is None
    monkeypatch.setenv("AUDIT_LOG_PATH", str(tmp_path))
    assert audit_log("unwritable") is None
    path = tmp_path / "audit.jsonl"
    monkeypatch.setenv("AUDIT_LOG_PATH", str(path))
    receipt = audit_log("persisted", actor_id="synthetic")
    assert isinstance(receipt, int)
    assert json.loads(path.read_text())["audit_id"] == receipt


def test_fsync_failure_never_grants_receipt(tmp_path, monkeypatch):
    from app.utils.logging.audit_logger import audit_log

    monkeypatch.setenv("AUDIT_LOG_PATH", str(tmp_path / "audit.jsonl"))
    with patch("app.utils.logging.audit_events.os.fsync", side_effect=OSError("fixture")):
        assert audit_log("uncertain") is None


def test_torn_audit_tail_cannot_absorb_next_receipt(tmp_path, monkeypatch):
    from app.utils.logging.audit_logger import audit_log

    path = tmp_path / "audit.jsonl"
    path.write_bytes(b'{"incomplete":')
    monkeypatch.setenv("AUDIT_LOG_PATH", str(path))
    before = path.read_bytes()
    assert audit_log("must-not-append") is None
    assert path.read_bytes() == before


def test_security_audit_uses_same_persistence_contract(tmp_path):
    from app.security.audit_trail import append_audit_event

    path = tmp_path / "security.jsonl"
    append_audit_event(path, {"action": "security-check", "password": "test-only"})
    assert json.loads(path.read_text())["action"] == "security-check"
    assert "password" not in json.loads(path.read_text())
    with pytest.raises(OSError):
        append_audit_event(tmp_path, {"action": "security-check"})
