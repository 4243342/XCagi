from __future__ import annotations

from types import SimpleNamespace

import pytest

from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_runtime import setup_runtime as setup_runtime
from tests.test_application.test_xiaox_tools import (
    ToolCall,
    _action_args,
    _create_args,
    _execute,
    _invoke,
)
from tests.test_application.test_xiaox_tools import (
    bridge_setup as bridge_setup,
)


@pytest.mark.parametrize("claimed_success", [False, True])
def test_http_403_inside_transport_success_does_not_verify_business_success(
    bridge_setup, claimed_success
):
    setup = bridge_setup
    result = _execute(setup, _create_args(call_id="write"))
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


def test_instructions_and_employee_describe_guide_real_delegation(monkeypatch):
    from types import SimpleNamespace

    from app.application.agent_runtime.chat import _INSTRUCTIONS
    from app.infrastructure.xiaox.tools import XiaoxToolBridge, mcp_tool_definitions

    assert "禁止" in _INSTRUCTIONS and "代答" in _INSTRUCTIONS
    assert "employee_id" in _INSTRUCTIONS
    tools = {tool.name: tool for tool in mcp_tool_definitions()}
    assert "employee" in tools["capability_describe"].description
    assert "employee_id" in tools["execute_action"].description

    spec = SimpleNamespace(tool_id="employee", action="execute")
    seen = []

    def fake_get(tool_id, action):
        seen.append((tool_id, action))
        return spec if (tool_id, action) == ("employee", "execute") else None

    monkeypatch.setattr("app.infrastructure.xiaox.tools.get_tool_action_spec", fake_get)
    monkeypatch.setattr(
        "app.application.capability_catalog.authorized_tool_specs",
        lambda context, **kwargs: {("employee", "execute"): spec}
        if kwargs.get("specs") == {("employee", "execute"): spec}
        else {},
    )
    monkeypatch.setattr(XiaoxToolBridge, "_allowed", lambda s, b, p: True)
    bridge = XiaoxToolBridge.__new__(XiaoxToolBridge)
    binding = SimpleNamespace(context={}, run=SimpleNamespace(metadata={}))
    for args in (
        {"tool_id": "employee.execute"},
        {"identity": "employee.execute"},
        {"tool_id": "employee", "action": "execute"},
    ):
        assert bridge.authorized_action_spec(binding, args, describe=True) is spec
    assert seen[:3] == [("employee", "execute")] * 3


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

    from app.infrastructure.xiaox.tool_schemas import (
        mcp_tool_definitions,
        project_task_tool_definitions,
    )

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


@pytest.mark.parametrize("case", [
    "complete", "first_only", "wrong_price", "wrong_order", "missing_key", "wrong_position",
    "extra", "schema_only", "feedback", "altered_call", "count_only", "wrong_marker",
    "no_price", "split", "single_total", "padded", "duplicate", "missing_batch",
    "initial:count_only", "initial:wrong_count", "initial:first_only", "initial:marker",
    "initial:extra", "initial:missing_batch", "initial:schema_only", "initial:repeat",
])
def test_product_roster_checks_the_delivered_answer(setup_runtime, case):
    from app.application.agent_runtime.public_result import public_runtime_result
    from app.application.ai_chat.queued_chat_delivery import _delivery_outcome_matches
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
    from tests.test_application.test_xiaox_runtime_completion import (
        _receipt_basis_store,
        _run_receipt_task,
        completed,
        receipt,
        runtime,
    )

    task = "按顺序查询以下产品型号的档案，标出未找到的型号：001、B2、C3"
    initial = case.startswith("initial:")
    if initial:
        case = case.split(":")[1]
        task = "只报已匹配总数：001、B2、C3" + ("、001" if case == "repeat" else "")
    store = _receipt_basis_store(task)
    if not initial and case in {"feedback", "count_only"}:
        runtime._apply_user_feedback(store.run, {"waiting_input": {"question": "怎么展示？"}}, "只报已匹配总数", None)
    def query(params, data, **details):
        row = receipt()
        op = _action_args("products", "query", params)
        row.update(**op, fingerprint=canonical_digest(op))
        if case != "schema_only":
            row["receipt"]["verification"].update(status="verified", checks=[
                {"status": "passed", "source": "independent_readback", "evidence": {"ids": [3, 1]}}])
        call = row["receipt"]["tool_calls"][0]
        call.update(**op, output={"success": True, "data": data, **details})
        return row

    codes = ["C3", "001", "B2"] + (["OTHER"] if case == "extra" else [])
    data = [{"model_number": k, "name": name, "specification": "", "unit": "件", "price": price}
            for k, name, price in (("C3", "丙|货", 7), ("001", "甲", 0))]
    if case == "no_price":
        del data[1]["price"]
    row = query({"model_numbers": codes}, data, missing_positions=[1 if case == "wrong_position" else 3],
                missing_model_numbers=[] if case == "missing_key" else ["B2"])
    if case == "altered_call":
        row["receipt"]["tool_calls"][0]["params"] = {"model_numbers": codes[::-1]}
    store.rows = [row]
    if case in {"split", "single_total", "missing_batch", "duplicate"}:
        store.rows = [query({"model_numbers": ["C3", "B2"]}, data[:1], missing_positions=[2],
                            missing_model_numbers=["B2"])]
        if case != "missing_batch":
            raw = {"success": True, "data": data[1:], "total": 2 if case == "single_total" else 1}
            single = query({"model_number": "001"}, data[1:], raw=raw)
            single.update(call_id="single", child_run_id="r2", child_task_id="t2")
            single["receipt"].update(run_id="r2", task_id="t2")
            store.rows.append(single)
        if case == "duplicate":
            row.update(call_id="extra", child_run_id="r3", child_task_id="t3")
            row["receipt"].update(run_id="r3", task_id="t3")
            store.rows.append(row)
    marker = '{"receipt_columns":["model_number","name","specification","unit","price"]}'
    lines = ["001 甲 0", "B2 未找到", "C3 丙|货 7"]
    body = {"first_only": lines[0], "wrong_price": "001 甲 7\nB2 未找到\nC3 丙|货 0",
            "wrong_order": "\n".join(lines[::-1]), "count_only": "2"}.get(case, marker)
    if initial and case not in {"first_only", "marker"}:
        body = "3" if case == "wrong_count" else "2"
    if case == "wrong_marker":
        body = '{"receipt_columns":["customer_name","contact_phone"]}'
    if case == "padded":
        body = marker.replace(",", ", ")
    delivered, transport = _run_receipt_task(setup_runtime, store, completed(body))
    assert len(transport.inputs) == 1
    if case not in {"complete", "count_only", "split", "padded"}:
        assert not delivered["ok"] and delivered["error_code"] == "read_answer_mismatch"
        assert not delivered["goal_coverage"]["completed"] and body not in delivered["output"]
        return
    assert delivered["ok"] and delivered["business_completed"]
    if case != "count_only":
        table = delivered["output"].splitlines()
        assert len(table) == 5 and table[2] == "| 1 | 001 | 甲 |  | 件 | 0 |"
        assert "| 2 | B2 | 未找到 |" in table[3] and table[4] == r"| 3 | C3 | 丙\|货 |  | 件 | 7 |"
    else:
        assert delivered["output"] == "2"
    saved = store.run.final_output["xiaox_result"]
    store.run.status = "completed"
    assert _delivery_outcome_matches(store.run, public_runtime_result(saved))
    saved["output"] = "001 甲 9"
    assert not _delivery_outcome_matches(store.run, public_runtime_result(saved))


def test_chat_surface_goal_instructions_require_named_employee_delegation():
    from app.application.agent_runtime.instructions import goal_instructions

    text = goal_instructions("你是小C")
    assert "XC智能会计" in text and "employee" in text
    assert "冒充该员工代答" in text
    assert "目标声明" in text
    assert "capability_describe" in text and "contract_not_published" in text
    assert text.index("capability_describe") < text.index("execute_action")


def test_employee_surface_goal_instructions_never_delegate_to_self():
    from app.application.agent_runtime.instructions import goal_instructions

    text = goal_instructions("你是「XC智能会计」员工包", surface="employee")
    assert "冒充该员工代答" not in text, "内层员工本体不得收到委派他人的指令"
    assert "执行结果以宿主回执为准" in text, "原有安全核验底线保留"


from tests.fixtures.xiaox_runtime import setup_gateway as setup_gateway


def test_gateway_binds_delegation_rule_only_for_chat_surface(setup_gateway):
    import asyncio
    from dataclasses import replace

    async def run_both():
        base_ctx = {
            k: v for k, v in setup_gateway.context.items() if k not in ("employee_id", "turn_id")
        }
        base_ctx["turn_id"] = "request-chat-surface-rule"
        settings = replace(
            setup_gateway.settings,
            surfaces=tuple(dict.fromkeys((*setup_gateway.settings.surfaces, "chat", "employee"))),
        )
        r1 = await setup_gateway.invoke(runtime_context=base_ctx, settings=settings)
        p1 = setup_gateway.repository.get(r1["run_id"])
        ctx2 = {**base_ctx, "employee_id": "xc-smart-accountant", "turn_id": "request-two-emp"}
        r2 = await setup_gateway.invoke(runtime_context=ctx2, settings=settings)
        p2 = setup_gateway.repository.get(r2["run_id"])
        return (
            p1.metadata["_xiaox_developer_instructions"],
            p2.metadata["_xiaox_developer_instructions"],
        )

    chat_text, emp_text = asyncio.run(run_both())
    assert "冒充该员工代答" in chat_text
    assert "冒充该员工代答" not in emp_text
