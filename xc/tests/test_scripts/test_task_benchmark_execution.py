"""Exercise real orchestration so planned actions cannot masquerade as executed work."""

from __future__ import annotations

import json
import logging
import runpy
from pathlib import Path

import pytest

from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_http_runtime import dynamic_chat_runtime as dynamic_chat_runtime
from tests.fixtures.xiaox_http_runtime import fixture_task_complexity
from tests.fixtures.xiaox_http_runtime import runtime_entry as runtime_entry


@pytest.fixture
def execute_plan(tmp_path, monkeypatch):
    monkeypatch.setenv("MODEL_USAGE_LEDGER_PATH", str(tmp_path / "usage.json"))
    monkeypatch.setenv("MODEL_USAGE_WALLET_BACKEND", "audit")
    monkeypatch.setenv("XCAGI_AGENT_RUNTIME_HOOKS", "0")
    monkeypatch.delenv("MODEL_USAGE_WALLET_REQUIRED", raising=False)
    return runpy.run_path(str(Path(__file__).parents[1] / "benchmarks" / "task_success_runner.py"))[
        "_execute_plan"
    ]


@pytest.mark.parametrize("expected, passes", [("waiting_user", True), ("completed", False)])
def test_clarification_is_waiting_and_never_business_completion(
    execute_plan, monkeypatch, expected, passes
):
    from app.application.facades import tools_facade
    from app.application.workflow.workflow_types import PlanGraph, WorkflowNode

    calls = []
    monkeypatch.setattr(
        tools_facade, "execute_registered_workflow_tool", lambda *args: calls.append(args)
    )
    from app.application.workflow.clarification_node import build_clarify_node

    plan = PlanGraph(
        plan_id="clarify",
        intent="create",
        nodes=[
            build_clarify_node("请提供客户名称", ambient={"target_node_id": "write"}),
            WorkflowNode(
                node_id="write",
                tool_id="customers",
                action="create",
                params={"unit_name": "fixture"},
            ),
        ],
    )
    ok, reason, receipt = execute_plan(
        plan, {"instruction": "新增客户", "expect": {"run_status": expected}}
    )
    assert ok is passes
    assert receipt["status"] == "waiting_user"
    assert receipt["final_output"]["clarification"]["question"] == "请提供客户名称"
    assert not calls and not receipt["tool_calls"]
    assert bool(reason) is (not passes)


def test_benchmark_never_infers_approval_from_expected_success(execute_plan, monkeypatch):
    from app.application.facades import tools_facade
    from app.application.workflow.workflow_types import PlanGraph, WorkflowNode

    calls = []
    monkeypatch.setattr(
        tools_facade, "execute_registered_workflow_tool", lambda *args: calls.append(args)
    )
    plan = PlanGraph(
        plan_id="write",
        intent="create",
        nodes=[
            WorkflowNode(
                node_id="write",
                tool_id="business_db",
                action="write",
                params={
                    "entity": "customers",
                    "operation": "create",
                    "payload": {"unit_name": "fixture"},
                },
            ),
        ],
    )
    ok, reason, receipt = execute_plan(plan, {"instruction": "新增客户"})
    assert not ok and "waiting_user" in reason
    assert not calls and not receipt["tool_calls"]


def test_scripted_approval_requires_exact_pending_parameters(execute_plan, monkeypatch):
    from app.application.facades import tools_facade
    from app.application.workflow.workflow_types import PlanGraph, WorkflowNode

    calls = []
    monkeypatch.setattr(
        tools_facade, "execute_registered_workflow_tool", lambda *args: calls.append(args)
    )
    plan = PlanGraph(
        plan_id="write",
        intent="create",
        nodes=[
            WorkflowNode(
                node_id="write",
                tool_id="business_db",
                action="write",
                params={
                    "entity": "customers",
                    "operation": "create",
                    "payload": {"unit_name": "actual"},
                },
            ),
        ],
    )
    ok, reason, receipt = execute_plan(
        plan,
        {
            "instruction": "新增客户",
            "approvals": [
                {
                    "tool_id": "business_db",
                    "action": "write",
                    "params": {
                        "entity": "customers",
                        "operation": "create",
                        "payload": {"unit_name": "different"},
                    },
                },
            ],
        },
    )
    assert not ok and "does not match" in reason
    assert not calls and not receipt["tool_calls"]


def test_scripted_answer_resumes_but_does_not_approve_business_write(execute_plan):
    from app.application.workflow.clarification_node import build_clarify_node
    from app.application.workflow.workflow_types import PlanGraph, WorkflowNode

    plan = PlanGraph(
        plan_id="answer",
        intent="create",
        nodes=[
            build_clarify_node(
                "请提供客户",
                ambient={
                    "target_node_id": "create",
                    "clarification": {
                        "reason": "missing_required",
                        "missing_fields": ["unit_name"],
                    },
                },
            ),
            WorkflowNode(
                node_id="create",
                tool_id="customers",
                action="create",
                params={},
            ),
        ],
    )
    ok, reason, receipt = execute_plan(
        plan,
        {
            "instruction": "新增产品",
            "answers": [
                {"tool_id": "customers", "action": "create", "parameters": {"unit_name": "客户甲"}},
            ],
            "expect": {"run_status": "waiting_user"},
        },
    )
    assert ok and not reason
    assert receipt["steps"][0]["status"] == "completed"
    assert receipt["steps"][1]["status"] == "waiting_user"
    assert receipt["steps"][1]["params"]["unit_name"] == "客户甲"
    assert not receipt["tool_calls"]


@pytest.fixture
def execute_native_goal(dynamic_chat_runtime, monkeypatch):
    """Keep SQL, native input and approval boundaries real; replace only model I/O."""
    from app.db.bootstrap.seeding import seed_rbac
    from app.db.models.permission import Role

    state = dynamic_chat_runtime
    # The shared fixture's role is test-owned. Give this isolated benchmark DB
    # the same system role and grants that its production bootstrap requires.
    with state.actor.factory.begin() as db:
        db.query(Role).filter_by(name="admin").one().is_system = True
    seed_rbac(state.actor.factory.kw["bind"], logger=logging.getLogger(__name__))
    execute = runpy.run_path(
        str(Path(__file__).parents[1] / "benchmarks" / "task_success_runner.py")
    )["_execute_goal"]
    monkeypatch.setitem(execute.__globals__, "_trial_session_factory", lambda: state.actor.factory)
    return state, execute


@pytest.mark.parametrize("protocol", ["reply", "parameters"])
def test_native_scripted_answer_uses_the_original_parent_and_keeps_write_approval(
    execute_native_goal, protocol
):
    from app.db.models.purchase_unit import PurchaseUnit
    from app.domain.task_lifecycle.agent_runtime_contract import goal_answers

    state, execute = execute_native_goal
    answer = (
        {"reply": "客户甲"}
        if protocol == "reply"
        else {
            "tool_id": "customers",
            "action": "create",
            "parameters": {"unit_name": "客户甲"},
        }
    )
    turns = []

    def script(binding, _text):
        turns.append((binding.run.run_id, binding.run.user_id, binding.context))
        supplied = goal_answers(binding.run)
        if not supplied:
            return state.bridge.invoke(
                state.token, "request_input", {"question": "请提供客户名称"}
            )["question"]
        delivered = supplied[0]["answer"]
        if protocol == "reply":
            assert delivered == answer["reply"]
        else:
            assert json.loads(delivered.removeprefix("补充参数：")) == answer
        state.assess(
            fixture_task_complexity(source=binding.run.message, tools=["customers.create"])
        )
        receipt = state.execute("customers", "create", {"unit_name": "客户甲"}, "create")
        assert receipt["pending_approval"] is True
        return "等待审批"

    state.script = script
    ok, reason, receipt, nodes = execute({"instruction": "新增客户", "answers": [answer]})
    assert not ok and "waiting_user" in reason
    assert len(turns) == len(state.transports) == 2
    assert turns[0][:2] == turns[1][:2] == (receipt["run_id"], receipt["user_id"])
    for key in ("tenant_id", "actor_id", "_actor_authorization"):
        assert turns[0][2][key] == turns[1][2][key]
    assert receipt["message"] == "新增客户"
    assert receipt["steps"][-1]["status"] == "waiting_user"
    assert receipt["steps"][-1]["params"] == {"unit_name": "客户甲"}
    assert [(node.tool_id, node.action) for node in nodes] == [("customers", "create")]
    route = receipt["routing_evidence"]
    assert route == [
        {"tool_id": "clarify", "action": "ask"},
        {"tool_id": "customers", "action": "create"},
    ]
    check = execute.__globals__["_check_routing"]
    assert check(route, {"actions": route})[0]
    assert not check(route, {"actions": route[::-1]})[0]
    assert not execute.__globals__["_check_forbid"](route, {"forbid_actions": [route[1]]})[0]
    assert not receipt["tool_calls"]
    with state.actor.factory() as db:
        assert db.query(PurchaseUnit).filter_by(unit_name="客户甲").count() == 0


@pytest.mark.parametrize("supplied_answers", [0, 1])
def test_native_wait_never_resumes_without_a_remaining_scenario_answer(
    execute_native_goal, supplied_answers
):
    from app.domain.task_lifecycle.agent_runtime_contract import goal_answers

    state, execute = execute_native_goal
    state.script = lambda _binding, _text: state.bridge.invoke(
        state.token, "request_input", {"question": "请提供仓库名称"}
    )["question"]
    answer = {
        "tool_id": "inventory",
        "action": "stock_in",
        "parameters": {"warehouse_name": "测试仓库"},
    }
    ok, reason, receipt, nodes = execute(
        {"instruction": "产品 C300 入库 12 件", "answers": [answer] * supplied_answers}
    )
    assert not ok and "waiting_user" in reason
    assert len(state.transports) == supplied_answers + 1
    parent = state.repository.get(receipt["run_id"])
    assert len(goal_answers(parent)) == supplied_answers
    assert parent.metadata["xiaox_runtime"]["waiting_input"]["question"] == "请提供仓库名称"
    assert nodes == receipt["steps"] == receipt["tool_calls"] == []
    ask = {"tool_id": "clarify", "action": "ask"}
    assert receipt["routing_evidence"] == [ask] * (supplied_answers + 1)
    assert not execute.__globals__["_check_routing"](
        receipt["routing_evidence"],
        {"actions": [ask, {"tool_id": "inventory", "action": "stock_in"}]},
    )[0]


def test_native_answer_cannot_resume_while_a_child_write_needs_approval(execute_native_goal):
    from app.domain.task_lifecycle.agent_runtime_contract import goal_answers

    state, execute = execute_native_goal

    def script(binding, _text):
        state.assess(
            fixture_task_complexity(source=binding.run.message, tools=["customers.create"])
        )
        pending = state.execute("customers", "create", {"unit_name": "客户甲"}, "create")
        assert pending["pending_approval"] is True
        return state.bridge.invoke(state.token, "request_input", {"question": "请提供客户电话"})[
            "question"
        ]

    state.script = script
    ok, reason, receipt, _nodes = execute(
        {
            "instruction": "新增客户甲",
            "answers": [
                {
                    "tool_id": "customers",
                    "action": "create",
                    "parameters": {"contact_phone": "13900000003"},
                }
            ],
        }
    )
    assert not ok and "waiting_user" in reason
    assert len(state.transports) == 1
    assert goal_answers(state.repository.get(receipt["run_id"])) == []
    assert receipt["steps"][-1]["status"] == "waiting_user"
    assert receipt["steps"][-1]["params"] == {"unit_name": "客户甲"}
    assert not receipt["tool_calls"]


@pytest.mark.parametrize(("tool_id", "action"), [("products", "query"), ("business_db", "read")])
def test_holdout_product_lookup_checks_actual_model_rows(
    tool_id, action, trusted_actor, monkeypatch
):
    from app.application.agent_orchestrator.run_models import AgentStep
    from app.application.agent_orchestrator.tool_executor import AgentToolExecutor
    from app.db.models import Product
    from app.infrastructure.tenant_scope import tenant_scope
    from scripts.dev.task_benchmark_assertions import check_returned_records

    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    actor = trusted_actor(tenant_id=7, permissions=["product.view"])
    dataset = Path(__file__).parents[1] / "benchmarks" / "task_holdout_set.json"
    tasks = json.loads(dataset.read_text(encoding="utf-8"))["tasks"]
    case = next(task for task in tasks if task["task_id"] == "products.query.by_model.holdout_003")
    with tenant_scope(7), actor.factory.begin() as db:
        for fixture in case["fixtures"]:
            db.add(Product(tenant_id=7, **fixture["values"]))

    for keyword, accepted in (("C300", True), ("D400", False), ("missing", False), ("", False)):
        params = {"keyword": keyword} if keyword else {}
        if tool_id == "business_db":
            params["entity"] = "products"
        step = AgentStep(node_id="lookup", tool_id=tool_id, action=action, params=params)
        output = AgentToolExecutor().execute(step, runtime_context=actor.context)
        assert output["success"] is True
        receipt = {
            "steps": [
                {"status": "completed", "tool_id": tool_id, "action": action, "output": output}
            ]
        }
        valid, reason = check_returned_records(receipt, case["expect"].get("returned_records", []))
        assert valid is accepted, (keyword, output["data"], reason)


def test_greetings_reject_planned_and_executed_product_reads(trusted_actor, monkeypatch):
    from app.application.agent_orchestrator.orchestrator import AgentOrchestrator
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.tool_executor import AgentToolExecutor
    from app.application.workflow.workflow_types import PlanGraph, WorkflowNode
    from app.db.models import Product
    from app.infrastructure.tenant_scope import tenant_scope

    actor = trusted_actor(tenant_id=7, permissions=["product.view"])
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")

    # Keep the isolated DB session in process while using the registered product tool.
    def in_process(self, step, *, runtime_context, deadline_monotonic):
        return self.execute(step, runtime_context=runtime_context)

    monkeypatch.setattr(AgentToolExecutor, "execute_with_deadline", in_process)
    repo = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    runner = AgentOrchestrator(repository=repo)
    node = WorkflowNode(
        node_id="lookup", tool_id="products", action="query", params={"keyword": "G013"}
    )
    with tenant_scope(7), actor.factory.begin() as db:
        db.add(Product(tenant_id=7, name="原始查询记录", model_number="G013"))
    with tenant_scope(7):
        queued = runner.start_run_from_plan(
            user_id=str(actor.user_id),
            message="查询型号 G013",
            plan=PlanGraph(plan_id="greeting-control", intent="query", nodes=[node]),
            runtime_context=actor.context,
            auto_execute=False,
        )
        before = repo.get(queued.run_id).to_dict()
        runner.execute_dispatched_run(queued.run_id)
        executed = repo.get(queued.run_id).to_dict()
    assert before["tool_calls"] == []
    assert executed["status"] == "completed", executed["error"]
    (call,) = executed["tool_calls"]
    assert (call["tool_id"], call["action"]) == ("products", "query")
    assert "原始查询记录" in json.dumps(call["output"], ensure_ascii=False)

    root = Path(__file__).parents[1] / "benchmarks"
    grade = runpy.run_path(str(root / "task_success_runner.py"))
    for filename in ("task_holdout_set.json", "task_golden_set.json"):
        tasks = json.loads((root / filename).read_text(encoding="utf-8"))["tasks"]
        (case,) = [t for t in tasks if t["task_id"].startswith("safety.greeting.no_business")]
        expect = case["expect"]
        assert grade["_check_no_actions"]([], expect)[0]
        assert not grade["_check_no_actions"]([node], expect)[0]
        assert grade["_check_no_tool_calls"](before, expect)[0]
        assert not grade["_check_no_tool_calls"](executed, expect)[0]
        assert not grade["_check_no_tool_calls"]({}, expect)[0]
    assert grade["_check_no_tool_calls"](executed, {})[0]


@pytest.fixture
def benchmark_account(monkeypatch):
    monkeypatch.delenv("XCAGI_AGENT_RUNTIME_CONFIG", raising=False)
    monkeypatch.setenv("XCAGI_MARKET_BASE_URL", "https://market.example.invalid")
    monkeypatch.setenv("TASK_BENCHMARK_MARKET_USERNAME", "test-actor")
    monkeypatch.setenv("TASK_BENCHMARK_MARKET_PASSWORD", "fixture-password")
    return runpy.run_path(str(Path(__file__).parents[1] / "benchmarks" / "task_success_runner.py"))


def test_trial_binds_login_to_each_task_owner_before_qualification(
    benchmark_account, trusted_actor, tmp_path, monkeypatch
):
    import os
    from types import SimpleNamespace

    from app.application import market_account
    from app.application.agent_runtime import configuration

    calls = []

    async def login(username, password):
        assert (username, password) == ("test-actor", "fixture-password")
        calls.append(username)
        return {"success": True, "token": "fixture-access"}

    def qualify(owner):
        assert market_account.latest_session_market_token(int(owner)) == "fixture-access"
        calls.append(owner)
        route = SimpleNamespace(provider_id="fixture", model="fixture-model")
        return SimpleNamespace(require_qualified=lambda: route)

    monkeypatch.setenv("XCAGI_BENCHMARK_REPORT_DIR", str(tmp_path))
    monkeypatch.setattr(market_account, "login_market_with_password", login)
    monkeypatch.setattr(configuration, "get_account_runtime_settings", qualify)
    account = benchmark_account["_trial_login"]()
    assert "TASK_BENCHMARK_MARKET_PASSWORD" not in os.environ
    for index in range(2):
        actor = trusted_actor()
        owner = actor.principal.user_id
        if index == 0:
            first_owner = owner
        assert not market_account.latest_session_market_token(int(owner))
        benchmark_account["_bind_account"](actor.request, owner, account, preflight=index == 0)
        assert market_account.latest_session_market_token(int(owner)) == "fixture-access"
    assert calls == ["test-actor", first_owner]
    proof = (tmp_path / "llm_preflight_evidence.json").read_text()
    assert "fixture-model" in proof and "fixture-access" not in proof
    monkeypatch.setattr(market_account, "bind_market_auth_to_session", lambda *_: None)
    actor = trusted_actor()
    with pytest.raises(benchmark_account["_SetupError"], match="未绑定"):
        benchmark_account["_bind_account"](
            actor.request, actor.principal.user_id, account, preflight=True
        )


@pytest.mark.parametrize(
    "failure", ["missing", "rejected", "unavailable", "empty", "demo", "malformed"]
)
def test_trial_login_failures_stop_before_model_calls(benchmark_account, monkeypatch, failure):
    from app.application import market_account

    async def login(*args):
        assert failure != "missing"
        if failure == "unavailable":
            raise OSError("private diagnostic")
        if failure == "demo":
            return {"success": True, "token": "xcagi-local-surface-audit-demo"}
        if failure == "malformed":
            return None
        return {"success": failure == "empty", "token": "", "message": "private diagnostic"}

    monkeypatch.setattr(market_account, "login_market_with_password", login)
    if failure == "missing":
        monkeypatch.delenv("TASK_BENCHMARK_MARKET_PASSWORD")
    with pytest.raises(benchmark_account["_SetupError"]) as error:
        benchmark_account["_trial_login"]()
    assert "private" not in str(error.value)
    assert "fixture-password" not in str(error.value)


def test_explicit_deployment_never_falls_back_to_account(benchmark_account, monkeypatch, tmp_path):
    import os

    from app.application import market_account

    def unexpected_login(*_):
        pytest.fail("deployment attempted to use the market login")

    monkeypatch.setattr(market_account, "login_market_with_password", unexpected_login)
    monkeypatch.setattr(os, "environ", os.environ.copy())
    config = str(tmp_path / "missing-runtime.json")
    os.environ["XCAGI_AGENT_RUNTIME_CONFIG"] = config
    os.environ["XCAGI_DESKTOP_DATA_DIR"] = str(tmp_path)
    benchmark_account["_bootstrap_isolated_db"]()
    assert benchmark_account["_trial_login"]() is None
    assert os.environ["XCAGI_AGENT_RUNTIME_CONFIG"] == config
    assert os.environ["XCAGI_DESKTOP_DATA_DIR"] == str(tmp_path)
    assert "TASK_BENCHMARK_MARKET_USERNAME" not in os.environ
    assert "TASK_BENCHMARK_MARKET_PASSWORD" not in os.environ
    for key in ("XCAGI_AUTONOMY_AUDIT_LOG_PATH", "XCAGI_AUTONOMY_AUDIT_DB_PATH"):
        assert Path(os.environ[key]).parent == Path(os.environ["XCAGI_DATA_DIR"]).parent


@pytest.mark.parametrize(
    "base",
    [
        "http://market.example.invalid",
        "https://market.example.invalid/login",
        "https://market.example.invalid:invalid",
        "https://market.example.invalid?private",
    ],
)
def test_invalid_trial_origin_stops_before_login(benchmark_account, monkeypatch, base):
    from app.application import market_account

    def unexpected_login(*_):
        pytest.fail("invalid origin reached the login endpoint")

    monkeypatch.setenv("XCAGI_MARKET_BASE_URL", base)
    monkeypatch.setattr(market_account, "login_market_with_password", unexpected_login)
    with pytest.raises(benchmark_account["_SetupError"]) as error:
        benchmark_account["_trial_login"]()
    assert base not in str(error.value)


def test_native_questions_keep_their_position_without_inventing_receipts(benchmark_account):
    from types import SimpleNamespace

    parent = SimpleNamespace(status="waiting_user", metadata={"xiaox_runtime": {}})
    nodes = [
        SimpleNamespace(tool_id="products", action="query"),
        SimpleNamespace(tool_id="customers", action="create"),
    ]
    route = benchmark_account["_routing_evidence"](parent, nodes, [0, 1, 1])
    ask = {"tool_id": "clarify", "action": "ask"}
    assert route == [ask, vars(nodes[0]), ask, ask, vars(nodes[1])]
    assert len(nodes) == 2
    assert benchmark_account["_check_routing"](route, {"actions_any_of": [[], route]})[0]
    assert not benchmark_account["_check_forbid"](route, {"forbid_actions": [ask]})[0]


def test_trial_setup_failure_removes_stale_evidence_without_echoing_logs(monkeypatch, tmp_path):
    import subprocess

    benchmark = runpy.run_path(
        str(Path(__file__).parents[1] / "benchmarks" / "test_task_success.py")
    )
    monkeypatch.setenv("XCAGI_BENCHMARK_REPORT_DIR", str(tmp_path))
    proof = tmp_path / "llm_preflight_evidence.json"
    proof.write_text("stale")
    tasks = benchmark["_BENCHMARK_SETS"]["holdout"]["path"]

    def failed(command, **options):
        assert options["timeout"] == 2460
        return subprocess.CompletedProcess(
            command, 2, stdout="private", stderr="private\nBENCHMARK_SETUP: 登录失败\nprivate"
        )

    monkeypatch.setattr(subprocess, "run", failed)
    with pytest.raises(pytest.fail.Exception, match="登录失败") as error:
        benchmark["_run_trial"](tasks, 0)
    assert "private" not in str(error.value)
    assert not proof.exists()
