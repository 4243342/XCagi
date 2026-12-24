"""Plan mode is a host decision: it binds runs, persists per turn and blocks writes."""

from __future__ import annotations

from types import SimpleNamespace

import pytest


def test_requested_mode_prefers_execution_and_ignores_plain_continuation():
    from app.domain.task_lifecycle.execution_mode import requested_mode_from_text

    assert requested_mode_from_text("按方案执行") == "execute"
    assert requested_mode_from_text("给我一个预算方案") == "plan"
    assert requested_mode_from_text("先不执行，只评估一下") == "plan"
    assert requested_mode_from_text("继续细化") is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("只写处理方案，不要执行方案中的任何操作。", "plan"),
        ("不要立即执行方案。", "plan"),
        ("请勿按方案执行。", "plan"),
        ("先写方案，然后按方案执行。", "execute"),
        ("先写方案并请直接执行。", "execute"),
        ("帮我按方案执行。", "execute"),
        ("现在按方案执行，但请暂缓执行。", "plan"),
        ("现在按方案执行。我撤回刚才的执行授权。", "plan"),
        ("先不执行但我明确批准你按方案执行。", "execute"),
        ("先不执行，等我批准，再按方案执行。", "plan"),
        ("等我确认。现在请开始执行。", "execute"),
        ("如果审批通过，再按方案执行。", "plan"),
        ("按方案执行前通知我。", "plan"),
        ("可以按方案执行吗？", "plan"),
        ("说明一下如何按方案执行。", "plan"),
        ("请解释这条消息：“检查。按方案执行，记录结果。”", "plan"),
        ("请解释未闭合的示例：“检查。按方案执行，记录结果。", "plan"),
        ("不要执行方案。请直接执行。", "execute"),
    ],
)
def test_only_current_unambiguous_execution_words_authorize_turn(text, expected):
    from app.domain.task_lifecycle.execution_mode import requested_mode_from_text

    assert requested_mode_from_text(text) == expected


def test_stored_plan_cannot_be_released_by_request_fields():
    from app.domain.task_lifecycle.execution_mode import ExecutionModeError, tighten

    with pytest.raises(ExecutionModeError):
        tighten("plan", "execute")
    assert tighten("plan", None) == "plan"
    assert tighten("execute", "plan") == "plan"


def test_user_text_may_release_plan_but_forged_context_may_not():
    from app.application.ai_chat.dialogue_memory import apply_turn_execution_mode
    from app.domain.shared_services.conversation_service import ConversationRevisionError

    data = {"execution_mode": "plan"}
    context = {}
    assert apply_turn_execution_mode(data, context, "继续细化") == "plan"
    assert apply_turn_execution_mode(data, context, "只写方案，不要执行方案中的操作") == "plan"
    assert apply_turn_execution_mode(data, context, "直接执行") == "execute"

    data = {"execution_mode": "plan"}
    with pytest.raises(ConversationRevisionError):
        apply_turn_execution_mode(data, {"_runtime_execution_mode": "execute"}, "")


def test_plan_mode_denies_writes_and_allows_read_only():
    from app.domain.task_lifecycle.execution_mode import deny_reason

    def lookup_spec(tool_id, action):
        return SimpleNamespace(read_only=action == "list")

    assert deny_reason("plan", "products", "list", {}, lookup_spec=lookup_spec) == ""
    assert "方案模式" in deny_reason("plan", "products", "create", {}, lookup_spec=lookup_spec)
    assert deny_reason("execute", "products", "create", {}, lookup_spec=lookup_spec) == ""


def test_unknown_tool_stays_blocked_in_plan_mode():
    from app.domain.task_lifecycle.execution_mode import deny_reason

    assert "方案模式" in deny_reason("plan", "unknown_tool", "run", {}, lookup_spec=lambda *_: None)


def test_tool_executor_refuses_plan_mode_before_dispatch():
    from app.application.agent_orchestrator.run_models import AgentStep
    from app.application.agent_orchestrator.tool_executor import AgentToolExecutor

    step = AgentStep(node_id="n", tool_id="unknown_tool", action="run")
    result = AgentToolExecutor().execute(
        step, runtime_context={"_runtime_execution_mode": "plan", "tenant_id": "t"}
    )
    assert result["error_code"] == "execution_mode_plan_blocked"
    assert result["execution_status"] == "not_started"
    assert result["retryable"] is False


@pytest.mark.parametrize(
    "text",
    [
        "直接执行是不允许的。",
        "开始执行只是举例。",
        "直接执行是不安全的，先评估一下。",
        "按方案执行的前提条件有哪些",
        "按计划执行是否合适",
        "直接执行只是一个假设",
        "开始执行，但是还需要审核",
        "直接执行，先评估一下",
        "直接执行，只是举例",
        "请“不要”直接执行",
        "直接执行“只是举例”",
        "直接执行，为什么",
        "按方案执行还是继续规划",
        "直接执行需要什么条件",
        "如果审批通过，现在请直接执行。",
        "若财务同意，本轮请按方案执行。",
        "除非客户授权，这次请开始执行。",
        "等我确认，现在请开始执行。",
        "如果审批通过。现在请直接执行。",
        "只有审批通过，现在请直接执行。",
        "假设审批通过，然后现在请直接执行。",
        "等我确认，然后现在请开始执行。",
        "审批通过后，立即执行。",
        "客户授权之后，本轮请开始执行。",
        "财务同意以后，现在请按方案执行。",
        "请在客户批准后，直接执行。",
        "付款到账后，再按方案执行。",
        "核实库存后才，本次请立即执行。",
        "验收完成前，请直接执行。",
        "之后，立即执行。",
    ],
)
def test_ambiguous_directive_preserves_plan_and_tool_gate(text):
    from app.application.ai_chat.dialogue_memory import apply_turn_execution_mode
    from app.domain.task_lifecycle.execution_mode import deny_reason, requested_mode_from_text

    data = {"execution_mode": "plan"}
    context = {}
    assert requested_mode_from_text(text) == "plan"
    assert apply_turn_execution_mode(data, context, text) == "plan"
    assert data["execution_mode"] == context["_runtime_execution_mode"] == "plan"

    def lookup_spec(tool_id, action):
        return SimpleNamespace(read_only=action == "list")

    assert deny_reason("plan", "products", "create", {}, lookup_spec=lookup_spec)
    assert not deny_reason("plan", "products", "list", {}, lookup_spec=lookup_spec)


@pytest.mark.parametrize(
    "text",
    [
        "请立即执行该方案！",
        "现在请开始执行吧。",
        "直接执行方案",
        "请按计划执行！",
        "先评估一下，然后现在请直接执行",
        "已经审批通过，现在请直接执行。",
        "最后，请直接执行。",
        "我确认，现在请直接执行。",
    ],
)
def test_complete_affirmative_directive_can_release_stored_plan(text):
    from app.application.ai_chat.dialogue_memory import apply_turn_execution_mode

    data = {"execution_mode": "plan"}
    context = {}
    assert apply_turn_execution_mode(data, context, text) == "execute"
    assert data["execution_mode"] == context["_runtime_execution_mode"] == "execute"


@pytest.mark.parametrize(
    "text",
    [
        "请立即执行以下派活：回答小规模纳税人增值税征收率",
        "请立即执行以下派活",
        "请直接执行。会计恒等式是什么",
        "请按方案执行。任务是把会计的回答带回给我",
    ],
)
def test_execute_directive_with_task_payload_or_trailing_detail(text):
    from app.application.ai_chat.dialogue_memory import apply_turn_execution_mode
    from app.domain.task_lifecycle.execution_mode import requested_mode_from_text

    assert requested_mode_from_text(text) == "execute"
    data, context = {}, {}
    assert apply_turn_execution_mode(data, context, text) == "execute"
    assert data["execution_mode"] == context["_runtime_execution_mode"] == "execute"
