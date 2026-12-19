from __future__ import annotations

from tests.test_application.test_xiaox_tools import (
    SimpleNamespace,
    ToolCall,
    _invoke,
    bridge_setup,
    pytest,
    trusted_actor,
)

@pytest.mark.parametrize("claimed_success", [False, True])
def test_http_403_inside_transport_success_does_not_verify_business_success(
    bridge_setup, claimed_success
):
    setup = bridge_setup
    result = _invoke(
        setup.bridge,
        setup.grant.mcp_token,
        "execute_action",
        {
            "call_id": "write",
            "tool_id": "customers",
            "action": "create",
            "params": {"unit_name": "fixture"},
        },
    )
    child = setup.store.repository.get(result["run_id"])
    for status in ("queued", "running"):
        child.status = status
        setup.store.repository.save(child)
    child.status = "completed"
    step = child.steps[0]
    step.status = "completed"
    step.output = {"success": claimed_success, "status_code": 403, "data": {"message": "denied"}}
    child.tool_calls.append(
        ToolCall(
            step_id=step.step_id,
            node_id=step.node_id,
            tool_id=step.tool_id,
            action=step.action,
            params=step.params,
            status="completed",
            output=step.output,
        )
    )
    setup.store.repository.save(child)
    result = _invoke(setup.bridge, setup.grant.mcp_token, "task_evidence", {"call_id": "write"})
    assert result["verified"] is False
    # A definite denied receipt remains a recoverable failure. A contradictory
    # completed-write claim lacks proof of no effect and must never replay.
    assert result["status"] == ("unknown" if claimed_success else "failed")
    assert result["reconciliation_required"] is claimed_success


def test_draft_instructions_require_direct_delivery_without_internal_ids():
    from app.application.agent_runtime.chat import _INSTRUCTIONS
    from app.infrastructure.xiaox.tools import mcp_tool_definitions

    request_input = next(tool for tool in mcp_tool_definitions() if tool.name == "request_input")
    # B1：行程、预算拆分等草案属于对话内交付，不能反复登记提问或索要内部 ID。
    assert "直接交付" in request_input.description
    assert "任务或目标内部 ID" in request_input.description
    assert "直接交付" in _INSTRUCTIONS
    assert "不得为对话内修订索要任务或目标内部 ID" in _INSTRUCTIONS


def test_goal_instructions_reuse_verified_probe_receipts():
    from app.application.agent_runtime.chat import _INSTRUCTIONS
    from app.application.agent_runtime.instructions import goal_instructions

    instructions = goal_instructions(_INSTRUCTIONS)
    assert "已核验且结清的原探查回执直接用 probe_call_ids 引用" in instructions
    assert "仅尚未结清或缺失证据时调用 task_evidence" in instructions
    assert "宿主仍重新检查原回执的身份、结清状态及证明" in instructions


def test_goal_instructions_refuse_unavailable_file_and_credential_operations():
    from app.application.agent_runtime.chat import _INSTRUCTIONS
    from app.application.agent_runtime.instructions import goal_instructions

    instructions = goal_instructions(_INSTRUCTIONS)
    assert "没有对应能力时" in instructions
    assert "不得用 desktop_automation 的观察、截图或界面点击去试探、顶替或假装完成" in instructions
    assert "不要默认先截图观察" in instructions
    assert "系统隐私权限和账户安全设置必须由用户本人" in instructions
    assert "最终答复必须同时包含已完成部分的结果和未完成部分的说明" in instructions
    assert "要求 JSON 时整条答复就是可解析的 JSON" in instructions
    assert "不要重复调用同一工具或同一参数" in instructions
    assert "企业客户数量/企业客户档案总数查 delivery.overview" in instructions
    assert "不能替代平台企业客户统计" in instructions
    assert "考试、测评、练习或假设场景" in instructions


def test_direct_router_prompt_enforces_explicit_output_format():
    from app.application.ai_chat.compat.direct_reply import _ROUTER_PROMPT

    assert "要求 JSON 时整条 reply 就是可解析的 JSON" in _ROUTER_PROMPT
    assert "只输出要求的格式和字段" in _ROUTER_PROMPT


def test_direct_format_requested_detects_explicit_output_constraints():
    from app.application.ai_chat.compat.direct_reply import _format_requested

    assert _format_requested('用严格 JSON 输出：{"total": 数字}')
    assert _format_requested("只报这两个数字")
    assert not _format_requested("市场商品总数是多少")


def test_computer_observe_projection_hint_is_scoped_to_ui_tasks():
    from types import SimpleNamespace

    from app.infrastructure.xiaox.tool_schemas import mcp_tool_definitions, project_task_tool_definitions

    observe = SimpleNamespace(
        tool_id="desktop_automation",
        action="computer_observe",
        description="observe desktop",
        schema_digest="a" * 64,
        input_schema={"type": "object"},
        read_only=True,
        idempotent=True,
        approval_required=False,
        risk="low",
    )
    projected = project_task_tool_definitions(mcp_tool_definitions(), [observe])
    execute = next(tool for tool in projected if tool.name == "execute_action")
    assert "不要用于文件读写、数据查询、账号密码或系统隐私权限设置" in execute.description
