"""Regression tests for actionable agent error messages and safe automatic retry."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.application.agent_orchestrator.public_step_errors import (
    public_run_error,
    public_step_error,
)
from app.application.agent_runtime.runtime_error_surface import (
    actionable_execution_failure,
    gateway_failure_message,
)


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("execution_mode_plan_blocked", "方案（只读）模式"),
        ("tool_rate_limited", "调用过于频繁"),
        ("tool_concurrency_limited", "并发任务已达上限"),
        ("tool_admission_timeout", "排队等待超时"),
        ("tool_circuit_open", "熔断保护"),
        ("tool_unavailable", "暂时不可用"),
        ("tool_timeout_unknown", "结果尚未确认"),
        ("schema_validation_failed", "参数不符合接口格式"),
        ("preview_required", "先完成预览确认"),
        ("budget_exceeded", "执行预算上限"),
        ("customer_deleted", "客户不存在或已被删除"),
    ],
)
def test_public_step_error_maps_host_codes_without_leaking_raw_message(code, expected):
    step = SimpleNamespace(
        tool_id="orders",
        action="create",
        output={"error_code": code, "message": "SECRET raw sql /private/path"},
    )
    text = public_step_error(step)
    assert expected in text
    assert "SECRET" not in text
    assert "/private/path" not in text


@pytest.mark.parametrize("status", ["failed", "blocked", "timed_out"])
def test_public_run_error_inspects_failed_blocked_and_timed_out_steps(status):
    step = SimpleNamespace(
        status=status,
        tool_id="orders",
        action="create",
        output={"error_code": "tool_rate_limited", "message": "SECRET"},
    )
    run = SimpleNamespace(steps=[step])
    assert "调用过于频繁" in public_run_error(run)


def test_actionable_execution_failure_upgrades_generic_business_and_timed_out_copy():
    result = {
        "ok": False,
        "execution_state": "timed_out",
        "error_code": "tool_timeout_unknown",
    }
    text = actionable_execution_failure(
        result, state="timed_out", text="业务任务执行失败，详细信息已记录"
    )
    assert "结果尚未确认" in text


def test_gateway_failure_message_distinguishes_business_and_permanent_kinds():
    base = {
        "ok": False,
        "error_code": "runtime_unavailable",
        "failure_stage": "runtime_admission",
    }
    business = gateway_failure_message(
        {**base, "failure_kind": "business"},
        reconciling=False,
        not_started=True,
        fallback="本轮执行未完成",
    )
    permanent = gateway_failure_message(
        {**base, "failure_kind": "permanent"},
        reconciling=False,
        not_started=True,
        fallback="本轮执行未完成",
    )
    assert "参数校验未通过" in business
    assert "不可恢复错误" in permanent
