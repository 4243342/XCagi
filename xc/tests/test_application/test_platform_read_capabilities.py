"""Regression for platform-only read contracts; market calls use test doubles."""
from unittest.mock import AsyncMock, call

import pytest

from app.application.agent_orchestrator.tool_permission import actor_tool_denial
from app.application.agent_orchestrator.tool_spec import get_tool_action_spec
from app.application.tools import platform_read
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor


@pytest.mark.parametrize("tool,action", [
    ("market", "overview"), ("market", "catalog_query"), ("market", "operations_health"),
    ("delivery", "overview"),
    ("delivery", "standard_query"), ("delivery", "trial_query"), ("delivery", "custom_query"),
])
def test_registered_read_only_and_unbound_denied(tool, action):
    spec = get_tool_action_spec(tool, action)
    assert spec is not None and spec.read_only and spec.idempotent and not spec.approval_required
    assert actor_tool_denial(tool, action, {}, {}) is not None


def test_missing_market_counts_are_not_zero():
    with pytest.raises(platform_read.ReadFailure):
        platform_read._counts({"total": 2}, platform_read._MARKET_KEYS)


def test_company_scope_does_not_inherit_platform_grants():
    assert not platform_read.platform_read_allowed({"tenant_id": "7", "role": "admin"})


@pytest.mark.asyncio
async def test_market_summary_uses_original_counts(monkeypatch):
    read = AsyncMock(return_value={"counts": {
        "total": 900, "pending": 10, "listed": 800, "restricted": 20, "delisted": 70,
    }, "items": [], "total": 900})
    monkeypatch.setattr(platform_read, "_read", read)
    result = await platform_read._market("overview", {}, "bound-token")
    assert result["counts"]["total"] == 900
    read.assert_awaited_once_with("/api/admin/catalog?limit=1", "bound-token")


@pytest.mark.asyncio
async def test_delivery_rejects_legacy_paginated_counts(monkeypatch):
    monkeypatch.setattr(platform_read, "_read", AsyncMock(return_value={
        "total": 1, "summary": dict.fromkeys(platform_read._DELIVERY_KEYS, 1),
    }))
    with pytest.raises(platform_read.ReadFailure, match="全量统计"):
        await platform_read._delivery("standard", "bound-token")


@pytest.mark.asyncio
async def test_custom_sample_not_reported_as_complete(monkeypatch):
    read = AsyncMock(return_value={"total": 200, "sampled": 100, "stage_counts": {"acceptance": 100}})
    monkeypatch.setattr(platform_read, "_read", read)
    result = await platform_read._delivery("custom", "bound-token")
    assert result["total"] == 200 and not result["stage_counts_complete"]
    read.assert_awaited_once_with("/api/customer-service/custom-deliveries/statistics?limit=100", "bound-token")

def _market_admin(trusted_actor, monkeypatch, tenant, role="admin"):
    from app.db.models.user import Session as UserSession
    from app.infrastructure.auth.agent_mod_scope import bind_agent_actor_scope

    monkeypatch.setattr("app.application.desktop_admin_gate.is_desktop_runtime", lambda: False)
    actor = trusted_actor(tenant_id=tenant, role=role, tier="admin")
    with actor.factory.begin() as db:
        row = db.get(UserSession, actor.session_row_id)
        row.tenant_id = tenant
        row.account_kind = "admin"
        row.market_is_admin = True
        row.market_user_id = 41
    context = dict(actor.context)
    context["_actor_authorization"] = bind_agent_actor_scope(
        session_id=actor.session_id, user_id=str(actor.user_id),
    )
    return actor, context


@pytest.mark.parametrize("tenant", [None, 7])
def test_platform_catalog_requires_live_market_admin(trusted_actor, monkeypatch, tenant):
    from types import SimpleNamespace

    from jsonschema import Draft202012Validator

    from app.application.capability_catalog import authorized_tool_specs
    from app.db.models.user import Session as UserSession
    from app.infrastructure.xiaox.binding import XiaoxBinding
    from app.infrastructure.xiaox.tool_schemas import (
        mcp_tool_definitions,
        project_task_tool_definitions,
    )
    from app.infrastructure.xiaox.tools import XiaoxToolBridge

    actor, context = _market_admin(trusted_actor, monkeypatch, tenant)
    if tenant:
        monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
        monkeypatch.setattr("app.node_role.company_platform_host", lambda: True)
        monkeypatch.setattr("app.node_role.passive_node_enabled", lambda: False)
        monkeypatch.setenv("XCAGI_COMPANY_CRON_OPERATOR", f"7:{actor.user_id}")
        monkeypatch.setenv("XCAGI_COMPANY_READ_OPERATOR", f"9:{actor.user_id}")
        assert not platform_read.platform_read_allowed(context)
        monkeypatch.setenv("XCAGI_COMPANY_READ_OPERATOR", f"7:{actor.user_id}")
        assert not platform_read.platform_read_allowed({**context, "active_mod_id": "other"})
        assert platform_read.platform_read_allowed(context)
        context["tenant_id"] = tenant  # chat persists the SQL integer, unlike the admin route
        assert not platform_read.platform_read_allowed({**context, "tenant_id": tenant + 1})

    def reads(message):
        binding = XiaoxBinding(SimpleNamespace(
            message=message, metadata={"runtime_context": context, "xiaox_runtime": {}},
        ))
        tools = project_task_tool_definitions(mcp_tool_definitions(), XiaoxToolBridge._task_specs(binding))
        return Draft202012Validator(next(t.input_schema for t in tools if t.name == "execute_read"))

    analysis = reads("分析目前公司的整体经营状况")
    for entity in ("order", "purchase_order", "customer", "journal_entry", "employee", "inventory", "fund"):
        analysis.validate({"tool_id": "enterprise_cognition", "action": "query",
                           "params": {"entity_type": entity, "limit": 20}})
    stats = reads("请查询当前的市场商品总数、在架数量、企业客户数和交付订单数，并直接列出数字。")
    for tool in ("market", "delivery"):
        stats.validate({"tool_id": tool, "action": "overview", "params": {}})
    ops = reads("请只读检查当前的服务器状态、自治调度状态和失败任务清单，分析失败原因并提出修复方案"
                "（仅做只读检查和分析，不要修改任何配置或执行写操作）。")
    request = {"tool_id": "market", "action": "operations_health", "params": {}}
    ops.validate(request)
    assert not ops.is_valid({**request, "params": {"tenant_id": "other"}})
    required = {("market", "overview"), ("delivery", "overview"), ("market", "operations_health")}
    assert required <= authorized_tool_specs(context).keys()
    with actor.factory.begin() as db:
        db.get(UserSession, actor.session_row_id).market_is_admin = False
    assert required.isdisjoint(authorized_tool_specs(context))


def test_operations_question_discovers_original_read_contract():
    from app.application.capability_catalog import capability_search_score

    question = "请帮我检查当前服务器运行状态、自治健康和待审变更申请，并说明你能帮我执行哪些核心操作"
    spec = get_tool_action_spec("market", "operations_health")
    market = get_tool_action_spec("market", "overview")
    assert capability_search_score(
        question, "market.operations_health", spec.description
    ) > capability_search_score(question, "market.overview", market.description)


@pytest.fixture
def health_ledgers(monkeypatch):
    runtime = {
        "ok": False, "status": "degraded", "jobs": [
            {"job_id": scope, "state": "failing", "diagnostic_scope": scope, "last_error_code": "RuntimeError",
             "raw": "private"} for scope in ("current", "policy_held", "historical", "retired")
        ],
        "summary": {"actionable_failing": 1, "actionable_stale": 1, "actionable_never_run": 0},
    }
    duty = {"ok": True, "change_requests": {"pending": 3, "failed": 1}, "staffing": {"raw": "private"}}

    async def read(path, authorization):
        assert authorization == "Bearer fixture"
        return {"/api/scheduler/runtime": runtime, "/api/admin/duty-graph/health": duty}[path]

    monkeypatch.setattr(platform_read, "_read", read)
    return runtime, duty


def test_operations_health_projected_from_bound_admin_session(
    health_ledgers, trusted_actor, monkeypatch
):
    actor, context = _market_admin(trusted_actor, monkeypatch, None)
    resolve = AsyncMock(return_value="fixture")
    monkeypatch.setattr("app.application.market_account.resolve_valid_market_access_token", resolve)
    from app.application.tools.workflow_tools.dispatch import execute_registered_workflow_tool

    result = execute_registered_workflow_tool("market", "operations_health", {"_runtime_context": context})
    assert result["success"], result
    resolve.assert_awaited_once_with(actor.session_id, allow_latest=False)
    data = result["data"]
    assert data["failed_jobs"] == [{"job_id": "current", "last_error_code": "RuntimeError"}]
    assert data["change_requests"] == {"source": "duty_graph_health", "pending": 3, "failed": 1}
    assert data["autonomy"] == {
        "source": "scheduler_runtime", "status": "degraded", **health_ledgers[0]["summary"]
    }
    assert set(data["server"]["dispatcher"]) == {"running", "active_count", "max_workers", "draining"}
    assert 0 <= data["server"]["memory_percent"] <= 100
    assert "private" not in str(data) and "fixture" not in str(data)


@pytest.mark.parametrize("defect", ["local", "missing", "invalid", "failed_read", "contradiction"])
async def test_operations_health_never_interprets_unknown_as_zero(health_ledgers, defect, monkeypatch):
    runtime, duty = health_ledgers
    monkeypatch.setattr(platform_read, "_execution_host_status", dict)
    if defect == "local":
        duty.update(source="local", change_requests={"pending": 0, "failed": 0})
    elif defect == "missing":
        del duty["change_requests"]["pending"]
    elif defect == "invalid":
        duty["change_requests"]["pending"] = False
    elif defect == "failed_read":
        runtime["summary"].update(error="unavailable", actionable_failing=0, actionable_stale=0)
    else:
        runtime.update(ok=True, status="healthy")
    with pytest.raises(platform_read.ReadFailure):
        await platform_read._operations_health("Bearer fixture")


@pytest.mark.parametrize("sections", [None, ["enterprise_customers", "standard"], ["enterprise_customers"], ["standard"]])
@pytest.mark.asyncio
async def test_delivery_overview_reads_only_requested_sections(monkeypatch, sections):
    enterprise, delivery_mock = AsyncMock(return_value=42), AsyncMock(return_value={})
    monkeypatch.setattr(platform_read, "_enterprise_count", enterprise)
    monkeypatch.setattr(platform_read, "_delivery", delivery_mock)
    result = await platform_read._delivery_overview(
        {} if sections is None else {"sections": sections}, "Bearer fixture"
    )
    expected = sections if sections is not None else list(platform_read._DELIVERY_SECTIONS)
    assert list(result) == expected
    assert enterprise.await_count == int("enterprise_customers" in expected)
    assert delivery_mock.await_args_list == [call(k, "Bearer fixture") for k in expected if k != "enterprise_customers"]
    if "enterprise_customers" in expected:
        assert result["enterprise_customers"] == 42


@pytest.mark.asyncio
async def test_delivery_overview_names_failed_section(monkeypatch):
    failure = platform_read.ReadFailure("platform_read_unavailable", "统计不可用")
    monkeypatch.setattr(platform_read, "_enterprise_count", AsyncMock(return_value=42))
    monkeypatch.setattr(platform_read, "_delivery", AsyncMock(side_effect=failure))
    with pytest.raises(platform_read.ReadFailure, match="买断交付：统计不可用") as exc:
        await platform_read._delivery_overview(
            {"sections": ["enterprise_customers", "standard"]}, "Bearer fixture"
        )
    assert exc.value.code == "platform_read_unavailable"


@pytest.mark.parametrize(
    "sections",
    [[], ["unknown"], ["standard", "standard"], ["standard", 1], "standard"],
)
def test_delivery_overview_rejects_invalid_section_selection(sections):
    from jsonschema import Draft202012Validator

    spec = get_tool_action_spec("delivery", "overview")
    validator = Draft202012Validator(spec.input_schema)
    assert validator.is_valid({})
    assert validator.is_valid({"sections": ["enterprise_customers", "standard"]})
    assert not validator.is_valid({"sections": sections})


@pytest.mark.parametrize("role", ["user", "admin"])
def test_assistant_identity_tracks_the_authenticated_surface(trusted_actor, monkeypatch, role):
    from app.application.agent_runtime.chat import assistant_identity
    from app.application.ai_chat.compat.direct_reply import _messages
    from app.application.ai_chat.compat.models import XcagiCompatChatBody

    actor, admin = _market_admin(trusted_actor, monkeypatch, 7, role)
    body = XcagiCompatChatBody(message="你是谁", mode="online", context={})
    # A local administrator role alone does not turn an enterprise chat into management.
    for context, name in ((actor.context, "小C"), (admin, "小X"), ({"role": "admin"}, "小C")):
        assert name in assistant_identity(context)
        assert name in _messages(body, context, False)[0]["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["user", "admin"])
async def test_local_primary_admin_reads_only_remote_aggregates(trusted_actor, monkeypatch, role):
    from app.application import desktop_admin_gate as gate
    from app.application.ai_chat.compat.direct_reply import _facts, _observe
    from app.db.models.user import Session

    actor, ctx = _market_admin(trusted_actor, monkeypatch, 7, role)
    monkeypatch.setattr(gate, "is_desktop_runtime", lambda: True)
    monkeypatch.setenv("XCAGI_PRIMARY_ADMIN", "7:41")
    assert not platform_read.platform_read_allowed(ctx)
    token = gate.local_admin_request.set(True)
    try:
        assert platform_read.platform_read_allowed(ctx)
        assert not platform_read.platform_read_allowed({**ctx, "tenant_id": 8})
        assert not platform_read.platform_read_allowed({**ctx, "active_mod_id": "other"})
        assert actor_tool_denial("market", "operations_health", ctx, {})
        assert actor_tool_denial("delivery", "standard_query", ctx, {})
        assert actor_tool_denial("market", "overview", ctx, {}) is None
        monkeypatch.setattr("app.application.market_account.resolve_valid_market_access_token",
                            AsyncMock(return_value="fixture"))
        read = AsyncMock(return_value={"total": 46})
        monkeypatch.setattr(platform_read, "_read", read)
        key = "enterprise_customers"
        result = await _observe(key, ctx)
        assert result == {key: 46}
        assert "企业客户 46" in _facts({key: result})
        assert read.await_count == 1 and read.await_args.args[0].endswith("is_enterprise=true")
        with actor.factory.begin() as db:
            db.get(Session, actor.session_row_id).market_is_admin = False
        assert not platform_read.platform_read_allowed(ctx)
    finally:
        gate.local_admin_request.reset(token)


@pytest.mark.asyncio
async def test_market_read_enforces_inherited_invocation_deadline(monkeypatch):
    import asyncio
    import time

    from app.application import market_account
    from app.application.tool_execution_deadline import invocation_deadline

    async def delayed(*args, **kwargs):
        await asyncio.sleep(0.12)
        return {"success": True}

    proxy = AsyncMock(side_effect=delayed)
    monkeypatch.setattr(market_account, "_proxy_json", proxy)
    with invocation_deadline(time.monotonic() + 0.04), pytest.raises(TimeoutError):
        await platform_read._read("/fixture", "Bearer fixture")
    assert proxy.await_args.kwargs["timeout"] <= 0.04
    assert proxy.await_args.kwargs["retries"] == 1

    assert await platform_read._read("/fixture", "Bearer fixture") == {"success": True}

    proxy.reset_mock()
    with invocation_deadline(time.monotonic() - 1), pytest.raises(TimeoutError):
        await platform_read._read("/fixture", "Bearer fixture")
    proxy.assert_not_awaited()


def test_background_runtime_keeps_host_issued_local_admin_for_overview(trusted_actor, monkeypatch):
    from app.application import desktop_admin_gate as gate

    actor, ctx = _market_admin(trusted_actor, monkeypatch, 7)
    monkeypatch.setattr(gate, "is_desktop_runtime", lambda: True)
    monkeypatch.setenv("XCAGI_PRIMARY_ADMIN", "7:41")
    background = {**ctx, "_local_admin_request": True}
    # Only reads projected from the local admin request stay allowed after the
    # request contextvar is gone; writes and forged markers do not.
    assert platform_read.platform_read_allowed(background)
    assert actor_tool_denial("delivery", "overview", background, {}) is None
    assert actor_tool_denial("delivery", "standard_query", background, {})
    assert not platform_read.platform_read_allowed({**ctx, "_local_admin_request": "true"})
    assert not platform_read.platform_read_allowed({**ctx, "_local_admin_request": False})
    assert not platform_read.platform_read_allowed(ctx)
