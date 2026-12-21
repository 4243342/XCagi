import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from modstore_server.agent_butler_api import ButlerMessageDTO, CorpChatDTO, butler_corp_chat
from modstore_server.models import CatalogItem
from modstore_server.solution_advisor_catalog import (
    CatalogLookupUnavailable,
    build_solution_manifest,
)
from modstore_server.solution_manifest import WorkflowTooLarge, requests_workflow, workflow_actions
from tests.fixtures.solution_catalog import STANDARD
from tests.fixtures.solution_catalog import CUSTOMER_QUESTION as CUSTOMER_QUESTION
from tests.fixtures.solution_catalog import _semantic_fixture as _semantic_fixture
from tests.fixtures.solution_catalog import catalogue as catalogue
from tests.test_catalog_auto_publish import signing_key as signing_key


def test_original_steps_exact_types_versions_and_gaps(catalogue):
    draft = build_solution_manifest(
        catalogue, "WMS 仓储管理 → 快递配送行业包 → 表格汇总 → 对账专员 → 参考客户专属阈值发货"
    )
    steps = draft["steps"]
    items = [step["items"][0] for step in steps]
    assert [item["kind"] for item in items] == [
        "system",
        "industry",
        "foundation",
        "employee",
        "custom",
    ]
    for row in items[:4]:
        source = catalogue.query(CatalogItem).filter_by(pkg_id=row["package_id"]).one()
        assert (
            row["status"] == "ready"
            and row["sha256"] == source.sha256
            and row["version"] == source.version
        )
    assert steps[4] == {
        "action": "参考客户专属阈值发货",
        "items": [{"kind": "custom", "status": "pending_custom", "name": "参考客户专属阈值发货"}],
    }
    for step in build_solution_manifest(
        catalogue,
        "特殊整理 → 甲公司归档 → 旧组合 → 损坏归档 → 未签名归档 → 失效版本 → 登记摘要失效 → 试验读取",
    )["steps"]:
        assert step["items"] == [
            {"kind": "custom", "status": "pending_custom", "name": step["action"]}
        ]
    mixed = build_solution_manifest(catalogue, "WMS 仓储管理按客户专属阈值发货")
    assert [item["status"] for item in mixed["steps"][0]["items"]] == ["ready", "pending_custom"]


def test_owner_bound_custom_reused_only_for_exact_subject(catalogue, monkeypatch):
    import modstore_server.solution_manifest as planner

    released = {
        "id": "acme-month",
        "name": "甲公司月结",
        "version": "1.0.2",
        "sha256": "a" * 64,
        "owner_user_id": 7,
    }
    owners = []

    def private(owner):
        owners.append(owner)
        return [released]

    monkeypatch.setattr(planner, "_private_releases", private)
    question = "甲公司月结"
    assert (
        build_solution_manifest(catalogue, question)["steps"][0]["items"][0]["status"]
        == "pending_custom"
    )
    assert owners == []
    assert build_solution_manifest(catalogue, question, owner_id=7)["steps"][0]["items"] == [
        {
            "kind": "custom",
            "status": "ready",
            "name": "甲公司月结",
            "package_id": "acme-month",
            "version": "1.0.2",
            "sha256": "a" * 64,
        }
    ]
    assert (
        build_solution_manifest(catalogue, question, owner_id=8)["steps"][0]["items"][0]["status"]
        == "pending_custom"
    )


@pytest.mark.asyncio
async def test_public_goal_and_followup_use_semantic_planner_without_issuing_codes(
    catalogue, monkeypatch
):
    import modstore_server.agent_butler_api as facade
    from modstore_server.solution_manifest import planning_sources

    monkeypatch.setattr(facade, "_corp_chat_rate_allow", lambda *_: None)
    monkeypatch.setattr(facade, "_public_contact_client_key", lambda *_: "fixture")
    monkeypatch.setattr(
        facade, "_resolve_corp_credentials", lambda *_: ("test", "example", "", None)
    )
    for turns in (
        ["每天做订单对账并找出少收的款项"],
        ["每天做订单对账并找出少收的款项", "请给我流程设计和模块清单"],
    ):
        plan = {
            "delivery": STANDARD,
            "context_sources": list(range(1, len(planning_sources(turns)) + 1)),
            "steps": [
                {
                    "action": "准备订单和实收记录",
                    "input": "订单及回款明细",
                    "output": "标准化数据",
                    "acceptance": "订单编号完整",
                    "search_terms": ["订单明细"],
                    "sources": [1],
                    "requires": [],
                },
                {
                    "action": "按订单编号计算应收实收差额",
                    "input": "标准化数据",
                    "output": "差额清单",
                    "acceptance": "金额计算正确",
                    "search_terms": ["对账专员"],
                    "sources": [1],
                    "requires": [1],
                },
                {
                    "action": "标出未匹配记录并登记处理结果",
                    "input": "差额清单",
                    "output": "异常清单",
                    "acceptance": "异常有处理结果",
                    "search_terms": ["异常登记"],
                    "sources": [1],
                    "requires": [2],
                },
            ],
        }
        dispatch = AsyncMock(
            return_value={
                "ok": True,
                "finish_reason": "stop",
                "content": json.dumps(plan, ensure_ascii=False),
            }
        )
        monkeypatch.setattr(facade, "chat_dispatch", dispatch)
        request = CorpChatDTO(
            page_id="solutions", messages=[ButlerMessageDTO(role="user", content=t) for t in turns]
        )
        result = await butler_corp_chat(
            SimpleNamespace(), request, db=catalogue, authorization=None
        )
        assert all(turn in result["manifest_requirements"] for turn in turns)
        assert result["answer_source"] == "semantic_solution"
        assert (
            build_solution_manifest(catalogue, result["manifest_requirements"])
            == result["manifest_draft"]
        )
        steps = result["manifest_draft"]["steps"]
        assert len(steps) == 3
        assert "订单编号" in steps[1]["action"] and "未匹配" in steps[2]["action"]
        assert (
            "MXE1-" not in result["content"] and "领取本方案对应的企业邀请码" in result["content"]
        )
        dispatch.assert_awaited_once()


def test_long_or_ambiguous_workflow_never_silently_truncated():
    assert requests_workflow("请列出各步骤要用哪些MOD")
    assert not requests_workflow("订单对账怎么做？买断多少钱？能试跑吗？")
    assert workflow_actions("请设计流程：输入数据 → 导出表格") == ["输入数据", "导出表格"]
    with pytest.raises(WorkflowTooLarge):
        workflow_actions(" → ".join(f"动作{x}" for x in range(33)))
    with pytest.raises(CatalogLookupUnavailable):
        build_solution_manifest(None, "加工物料")


def test_trust_rotation_and_ambiguous_release_fail_closed(catalogue, monkeypatch, tmp_path):
    from app.infrastructure.mods import trusted_keys

    paths = tmp_path / "packages.json"
    original = paths.read_text()
    index = json.loads(original)
    index["packages"].append({**index["packages"][0], "sha256": "a" * 64})
    paths.write_text(json.dumps(index))
    with pytest.raises(CatalogLookupUnavailable):
        build_solution_manifest(catalogue, "WMS 仓储管理")

    paths.write_text(original)
    monkeypatch.setattr(trusted_keys, "TRUSTED_MOD_PUBLIC_KEYS_PEM", ())
    result = build_solution_manifest(catalogue, "WMS 仓储管理")
    assert result["steps"][0]["items"][0]["status"] == "pending_custom"


@pytest.mark.asyncio
async def test_natural_enterprise_solution_and_budget_revision_round_trip(catalogue, monkeypatch):
    import modstore_server.agent_butler_api as facade
    from modstore_server.solution_manifest import requests_enterprise_plan

    monkeypatch.setattr(facade, "_corp_chat_rate_allow", lambda *_: None)
    monkeypatch.setattr(facade, "_public_contact_client_key", lambda *_: "fixture")
    monkeypatch.setattr(
        facade, "_resolve_corp_credentials", lambda *_: ("test", "example", "", None)
    )
    revision = "我的预算只有5000元了，帮我重新设计。"
    assert requests_workflow(CUSTOMER_QUESTION)
    assert requests_enterprise_plan(revision, [CUSTOMER_QUESTION])
    assert not requests_enterprise_plan("标准软件多少钱？", [CUSTOMER_QUESTION])

    for turns, budget in (
        ([CUSTOMER_QUESTION], "10,000 元"),
        ([CUSTOMER_QUESTION, revision], "5,000 元"),
    ):
        dispatch = AsyncMock(
            return_value={
                "ok": True,
                "finish_reason": "stop",
                "content": json.dumps(_semantic_fixture(turns), ensure_ascii=False),
            }
        )
        monkeypatch.setattr(facade, "chat_dispatch", dispatch)
        request = CorpChatDTO(
            page_id="solutions",
            messages=[ButlerMessageDTO(role="user", content=turn) for turn in turns],
        )
        response = await butler_corp_chat(
            SimpleNamespace(), request, db=catalogue, authorization=None
        )
        draft = response["manifest_draft"]
        submitted = response["manifest_requirements"]
        assert build_solution_manifest(catalogue, submitted) == draft
        from modstore_server.enterprise_solution_manifest import SolutionManifest

        SolutionManifest.model_validate(draft)
        assert len(draft["steps"]) == 5
        ready = {
            item["package_id"]
            for step in draft["steps"]
            for item in step["items"]
            if item["status"] == "ready"
        }
        assert {
            "xcagi-wms",
            "finance-test",
            "procurement-test",
            "service-test",
            "apparel-test",
        } <= ready
        assert "3个网店" in submitted and "利润算不清楚" in submitted
        assert "验收：" in submitted and "前置环节：" in submitted
        assert f"您的预算是 {budget}" in response["content"]
        assert "商品标价合计 3,600 元，共 5 件" in response["content"]
        assert (
            "领取本方案对应的企业邀请码" in response["content"]
            and "MXE1-" not in response["content"]
        )
        assert "请核对是否可用现有配置" not in response["content"]
        assert "小X会核实现有软件能做哪些事" in response["content"]
        assert "验收标准：" in response["content"]
        assert "需求依据：" not in response["content"]
        if len(turns) == 2:
            assert "已超过预算" in response["content"] and revision in submitted
        else:
            assert "要等正式报价确认" in response["content"]
        dispatch.assert_awaited_once()


def test_semantic_plan_rejects_missing_source_invalid_dependencies_and_partial_text():
    from modstore_server.solution_manifest import semantic_requirements

    questions = [CUSTOMER_QUESTION]
    data = _semantic_fixture(questions)
    data["context_sources"] = []
    data["steps"] = data["steps"][:1]
    with pytest.raises(ValueError, match="遗漏"):
        semantic_requirements(questions, json.dumps(data))
    data = _semantic_fixture(questions)
    data["steps"][0]["requires"] = [1]
    with pytest.raises(ValueError, match="引用"):
        semantic_requirements(questions, json.dumps(data))
    with pytest.raises(ValueError):
        semantic_requirements(questions, "预算1万可行，建议分阶段验收。")


def test_semantic_plan_accepts_explained_reference_objects_without_relaxing_ids():
    from modstore_server.solution_manifest import parse_semantic_plan

    questions = [CUSTOMER_QUESTION]
    data = _semantic_fixture(questions)
    data["context_sources"] = [{"id": 1, "reason": "客户的行业与规模约束"}]
    data["summary_steps"] = [
        {"step": 1, "description": "核心业务场景"},
        {"step": 2, "description": "客户验收结果"},
    ]
    requirements, summary = parse_semantic_plan(questions, json.dumps(data, ensure_ascii=False))
    assert "需求依据：1" in requirements
    assert summary == (1, 2)

    for bad in ([{"reason": "缺少编号"}], [{"id": 0}], [{"id": True}], [1, 1]):
        invalid = _semantic_fixture(questions)
        invalid["context_sources"] = bad
        with pytest.raises(ValueError, match="引用"):
            parse_semantic_plan(questions, json.dumps(invalid, ensure_ascii=False))

    invalid = _semantic_fixture(questions)
    invalid["summary_steps"] = [{"step": 99, "description": "越界编号"}]
    assert parse_semantic_plan(questions, json.dumps(invalid, ensure_ascii=False))[1] == ()


@pytest.mark.asyncio
async def test_incomplete_enterprise_plan_retries_without_publishing_generic_answer(
    catalogue, monkeypatch
):
    from fastapi import HTTPException

    import modstore_server.agent_butler_api as facade

    monkeypatch.setattr(facade, "_corp_chat_rate_allow", lambda *_: None)
    monkeypatch.setattr(facade, "_public_contact_client_key", lambda *_: "fixture")
    monkeypatch.setattr(
        facade, "_resolve_corp_credentials", lambda *_: ("test", "example", "", None)
    )
    dispatch = AsyncMock(
        return_value={"ok": True, "finish_reason": "stop", "content": "建议分阶段实施。"}
    )
    monkeypatch.setattr(facade, "chat_dispatch", dispatch)
    request = CorpChatDTO(
        page_id="solutions", messages=[ButlerMessageDTO(role="user", content=CUSTOMER_QUESTION)]
    )
    with pytest.raises(HTTPException) as error:
        await butler_corp_chat(SimpleNamespace(), request, db=catalogue, authorization=None)
    assert error.value.status_code == 503
    assert dispatch.await_count == 2


@pytest.mark.asyncio
async def test_model_semantic_intent_routes_implicit_enterprise_request(catalogue, monkeypatch):
    import modstore_server.agent_butler_api as facade
    from modstore_server.solution_manifest import requests_enterprise_plan

    monkeypatch.setattr(facade, "_corp_chat_rate_allow", lambda *_: None)
    monkeypatch.setattr(facade, "_public_contact_client_key", lambda *_: "fixture")
    monkeypatch.setattr(
        facade, "_resolve_corp_credentials", lambda *_: ("test", "example", "", None)
    )
    monkeypatch.setattr(
        "modstore_server.xiaoc_cs_ssot.knowledge_block_for_query", lambda *a, **kw: ""
    )
    question = "三个网店各用不同的单据，仓库和会计对不上数，我希望所有部门可以接起来。"
    assert not requests_enterprise_plan(question)
    dispatch = AsyncMock(
        side_effect=[
            {"ok": True, "finish_reason": "stop", "content": '{"intent":"enterprise_plan"}'},
            {
                "ok": True,
                "finish_reason": "stop",
                "content": json.dumps(_semantic_fixture([question]), ensure_ascii=False),
            },
        ]
    )
    monkeypatch.setattr(facade, "chat_dispatch", dispatch)
    request = CorpChatDTO(
        page_id="solutions", messages=[ButlerMessageDTO(role="user", content=question)]
    )
    result = await butler_corp_chat(SimpleNamespace(), request, db=catalogue, authorization=None)
    assert result["manifest_draft"]["steps"]
    assert question in result["manifest_requirements"]
    assert '{"intent":"enterprise_plan"}' not in result["content"]
    assert dispatch.await_count == 2


@pytest.mark.asyncio
async def test_insufficient_requirement_asks_one_question_without_fake_manifest(
    catalogue, monkeypatch
):
    import modstore_server.agent_butler_api as facade

    monkeypatch.setattr(facade, "_corp_chat_rate_allow", lambda *_: None)
    monkeypatch.setattr(facade, "_public_contact_client_key", lambda *_: "fixture")
    monkeypatch.setattr(
        facade, "_resolve_corp_credentials", lambda *_: ("test", "example", "", None)
    )
    dispatch = AsyncMock(
        return_value={
            "ok": True,
            "finish_reason": "stop",
            "content": json.dumps(
                {"clarifying_question": "您最希望先解决哪一项业务问题？"}, ensure_ascii=False
            ),
        }
    )
    monkeypatch.setattr(facade, "chat_dispatch", dispatch)
    request = CorpChatDTO(
        page_id="solutions",
        messages=[ButlerMessageDTO(role="user", content="帮我制定企业解决方案")],
    )
    result = await butler_corp_chat(SimpleNamespace(), request, db=catalogue, authorization=None)
    assert result["content"] == "您最希望先解决哪一项业务问题？"
    assert "manifest_draft" not in result
    dispatch.assert_awaited_once()


@pytest.mark.parametrize(
    "technical_question",
    [
        "请您核对是否需要定制开发？",
        "您希望使用哪些模块？",
        "请客户判断软件版本兼容性？",
    ],
)
def test_planner_rejects_technical_decisions_delegated_to_customer(technical_question):
    from modstore_server.solution_manifest import semantic_requirements

    with pytest.raises(ValueError, match="技术选型和核验由小X负责"):
        semantic_requirements(
            [CUSTOMER_QUESTION], json.dumps({"clarifying_question": technical_question})
        )
    data = _semantic_fixture([CUSTOMER_QUESTION])
    data["steps"][0]["action"] = technical_question
    with pytest.raises(ValueError, match="技术选型和核验由小X负责"):
        semantic_requirements([CUSTOMER_QUESTION], json.dumps(data))


def test_public_solution_distinguishes_verified_items_from_company_owned_gaps():
    from modstore_server.solution_manifest import workflow_reply

    action = "能力：库存管理；工作：同步网店库存；输入：订单；产出：库存表；验收：库存差额为零；前置环节：无；需求依据：1"
    draft = {
        "steps": [
            {
                "action": action,
                "items": [
                    {"kind": "custom", "status": "pending_custom", "name": "三店库存同步"},
                ],
            }
        ]
    }
    reply = workflow_reply(draft)
    assert "**1. 同步网店库存**" in reply
    assert "输入：订单" in reply and "验收标准：库存差额为零" in reply
    assert "需求依据：" not in reply and "能力：库存管理" not in reply
    assert "待核实的功能：三店库存同步" in reply
    assert "需要另外配置或开发的部分会写入正式报价" in reply
    assert "供您决定是否授权实施" in reply
    assert "请核对是否可用现有配置" not in reply


@pytest.mark.asyncio
async def test_technical_handoff_is_replanned_before_client_receives_it(catalogue, monkeypatch):
    import modstore_server.agent_butler_api as facade

    monkeypatch.setattr(facade, "_corp_chat_rate_allow", lambda *_: None)
    monkeypatch.setattr(facade, "_public_contact_client_key", lambda *_: "fixture")
    monkeypatch.setattr(
        facade, "_resolve_corp_credentials", lambda *_: ("test", "example", "", None)
    )
    dispatch = AsyncMock(
        side_effect=[
            {
                "ok": True,
                "finish_reason": "stop",
                "content": json.dumps(
                    {"clarifying_question": "请您核对是否需要定制开发？"}, ensure_ascii=False
                ),
            },
            {
                "ok": True,
                "finish_reason": "stop",
                "content": json.dumps(_semantic_fixture([CUSTOMER_QUESTION]), ensure_ascii=False),
            },
        ]
    )
    monkeypatch.setattr(facade, "chat_dispatch", dispatch)
    request = CorpChatDTO(
        page_id="solutions", messages=[ButlerMessageDTO(role="user", content=CUSTOMER_QUESTION)]
    )
    reply = await butler_corp_chat(SimpleNamespace(), request, db=catalogue, authorization=None)
    assert dispatch.await_count == 2
    assert reply["manifest_draft"]["steps"]
    assert "请您核对是否需要定制开发" not in reply["content"]


# Exact customer wording from the failed production screenshot, plus the
# factory sample. Neither may reach the legacy delimiter parser.
SCREENSHOT_QUESTION = (
    "我做服装电商的，有3家网店、20个员工和一个仓库，"
    "想让AI帮我管订单、库存、采购、财务和客服。预算1万，"
    "你帮我设计一套适合我们公司的方案，需要买哪些模块和AI员工？"
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "question",
    [
        SCREENSHOT_QUESTION,
        "我开了一家食品加工厂，有50个员工，主要做采购、生产、质检、仓储和销售。现在都是用Excel管理，经常出错。我想用AI管理整个工厂，预算2万，你帮我出一套方案。",
        "三家网店需要把订单、采购、库存和财务连起来，需要买哪些模块？",
    ],
)
async def test_every_public_planning_signal_uses_semantic_planner(catalogue, monkeypatch, question):
    import modstore_server.agent_butler_api as facade
    import modstore_server.solution_manifest as planner

    monkeypatch.setattr(facade, "_corp_chat_rate_allow", lambda *_: None)
    monkeypatch.setattr(facade, "_public_contact_client_key", lambda *_: "fixture")
    monkeypatch.setattr(
        facade, "_resolve_corp_credentials", lambda *_: ("test", "example", "", None)
    )
    monkeypatch.setattr(
        planner, "workflow_actions", lambda *_: pytest.fail("public plan used raw splitter")
    )
    assert planner.requests_workflow(question)
    dispatch = AsyncMock(
        return_value={
            "ok": True,
            "finish_reason": "stop",
            "content": json.dumps(_semantic_fixture([question]), ensure_ascii=False),
        }
    )
    monkeypatch.setattr(facade, "chat_dispatch", dispatch)
    request = CorpChatDTO(
        page_id="solutions", messages=[ButlerMessageDTO(role="user", content=question)]
    )
    result = await butler_corp_chat(SimpleNamespace(), request, db=catalogue, authorization=None)
    assert result["answer_source"] == "semantic_solution"
    assert question.split("。")[0] in result["manifest_requirements"]
    assert len(result["manifest_draft"]["steps"]) == 5
    assert "1. 我做服装电商的" not in result["content"]
    assert "2. 有3家网店" not in result["content"]
    if question == SCREENSHOT_QUESTION:
        assert "您的预算是 10,000 元" in result["content"]
    dispatch.assert_awaited_once()


@pytest.mark.parametrize(
    "background", ["我做服装电商的", "有3家网店", "20个员工和一个仓库", "预算1万"]
)
def test_model_cannot_turn_company_background_into_installation_step(background):
    from modstore_server.solution_manifest import semantic_requirements

    plan = _semantic_fixture([SCREENSHOT_QUESTION])
    plan["steps"][0]["action"] = background
    with pytest.raises(ValueError, match="企业背景或预算不能作为实施步骤"):
        semantic_requirements([SCREENSHOT_QUESTION], json.dumps(plan, ensure_ascii=False))


@pytest.mark.parametrize(
    ("requirement", "expected"),
    [
        ("预算1万", "10000"),
        ("预算2万，你帮我出一套方案", "20000"),
        ("预算1万元左右。预算也降到5000元了", "5000"),
        ("预算2万元，预算也降到1万了", "10000"),
        ("预算5000", "5000"),
    ],
)
def test_budget_shorthand_and_revision(requirement, expected):
    from decimal import Decimal

    from modstore_server.solution_manifest import _budget_amount

    assert _budget_amount(requirement) == Decimal(expected)


@pytest.mark.parametrize(
    ("revision", "expected"),
    [
        ("预算上限5000元。", "5000"),
        ("预算从1万元降到5000元。", "5000"),
        ("预算1万5千元。", "15000"),
        ("预算1.5万元。", "15000"),
        ("预算上限0元。", "0"),
        ("设备报价9000元。", "10000"),
        ("预算待定，设备报价9000元。", None),
        ("预算5000到8000元。", None),
        ("预算从1万元降到待定。", None),
        ("预算调整为￥5,000元，设备报价8000元。", "5000"),
    ],
)
def test_latest_customer_budget_supersedes_earlier_value(revision, expected):
    from decimal import Decimal

    from modstore_server.solution_manifest import _budget_amount

    source = (
        "客户原始需求：\n> 1. 预算1万元。\n> 2. " + revision + "\n【待确认实施步骤】\n预算999元"
    )
    assert _budget_amount(source) == (None if expected is None else Decimal(expected))


def test_verified_catalogue_cost_compares_with_latest_budget(catalogue):
    from decimal import Decimal

    from modstore_server.solution_manifest import _public_manifest_costs

    catalogue.query(CatalogItem).filter_by(pkg_id="xcagi-wms").one().price = Decimal("5000")
    catalogue.commit()
    manifest = build_solution_manifest(catalogue, "WMS 仓储管理")
    for revision in ["预算上限5000元。", "预算从1万元降到5000元。", "预算上限0元。"]:
        lines, _, _ = _public_manifest_costs(catalogue, manifest, "预算1万元。" + revision)
        assert "8,000 元" in " ".join(lines) and "已超过预算" in " ".join(lines)
    lines, _, _ = _public_manifest_costs(catalogue, manifest, "预算1万元。预算待定。")
    assert "最新预算待核实" in " ".join(lines)
    assert "您的预算是" not in " ".join(lines)


@pytest.mark.asyncio
async def test_food_factory_summary_keeps_quote_and_all_steps(catalogue, monkeypatch):
    import modstore_server.agent_butler_api as facade

    question = (
        "食品厂有50个人，用Excel管采购、生产、质检、仓储和销售，预算2万元。请帮我设计一套方案。"
    )
    actions = [
        "核对各岗位的单据",
        "登记供应商与原料批次",
        "导入已有表格",
        "设置单据审批",
        "核对采购到货",
        "登记每张工单的投料",
        "隔离待检库存",
        "按批次出库",
        "核对发货和收款",
        "设置缺货提醒",
        "分配岗位权限",
        "用一批原料试走从收货、生产、质检到发货的全过程",
        "核对试点中的差错",
        "试点通过后分批培训50名员工",
        "复核库存差异",
        "确认交付范围",
    ]
    steps = [
        {
            "action": action,
            "input": "本批次单据",
            "output": "业务记录",
            "acceptance": "输入批号能查到原料供应商和收货客户" if i == 11 else "每张单据均有经办人",
            "search_terms": ["autonomy-gap-analyst", "按批次核对"],
            "sources": [1],
            "requires": [i] if i else [],
        }
        for i, action in enumerate(actions)
    ]
    response = {"delivery": STANDARD, "steps": steps, "context_sources": [1, 2], "summary_steps": [12, 12, 14]}
    monkeypatch.setattr(facade, "_corp_chat_rate_allow", lambda *_: None)
    monkeypatch.setattr(facade, "_public_contact_client_key", lambda *_: "fixture")
    monkeypatch.setattr(
        facade, "_resolve_corp_credentials", lambda *_: ("test", "example", "", None)
    )
    dispatch = AsyncMock(
        return_value={"ok": True, "finish_reason": "stop", "content": json.dumps(response)}
    )
    monkeypatch.setattr(facade, "chat_dispatch", dispatch)
    request = CorpChatDTO(
        page_id="solutions", messages=[ButlerMessageDTO(role="user", content=question)]
    )
    result = await butler_corp_chat(SimpleNamespace(), request, db=catalogue, authorization=None)
    summary, appendix = result["content"].split("\n## 系统配置清单\n")
    configuration, details = appendix.split("\n## 实施明细\n")
    assert len(summary) < 500
    assert "标准基础系统" in configuration and "待确认范围" in configuration
    assert "**系统 MOD**" not in configuration and "**AI 员工**" not in configuration
    for expected in (
        actions[11],
        actions[13],
        steps[11]["acceptance"],
        "20,000 元",
        "3,000 元",
        "软件与交付预估小计",
        "商品费用待核实",
        "正式报价",
        "AI 使用费另计",
        "查看方案与报价",
    ):
        assert expected in summary
    assert "商品标价合计" not in summary and "已超过预算" not in summary
    assert "验收标准：" not in summary and actions[0] not in summary
    assert all(f"**{i}. {action}**" in details for i, action in enumerate(actions, 1))
    assert details.count("需要另外配置或开发的部分") == 1
    assert "autonomy-gap-analyst" not in result["content"]
    assert "autonomy-gap-analyst" in result["manifest_requirements"]
    assert (
        build_solution_manifest(catalogue, result["manifest_requirements"])
        == result["manifest_draft"]
    )
    dispatch.assert_awaited_once()


@pytest.mark.parametrize("refs", [None, [], [0], [True], [99], [1, 2, 3, 4]])
def test_optional_display_references_cannot_invalidate_a_complete_plan(refs):
    from modstore_server.solution_manifest import parse_semantic_plan

    plan = _semantic_fixture([CUSTOMER_QUESTION])
    source, _ = parse_semantic_plan([CUSTOMER_QUESTION], json.dumps(plan))
    plan["summary_steps"] = refs
    assert parse_semantic_plan([CUSTOMER_QUESTION], json.dumps(plan)) == (source, ())


def test_real_zero_price_is_distinct_from_empty_match(catalogue):
    from modstore_server.solution_manifest import parse_semantic_plan, workflow_reply

    question = "设计订单对账方案"
    plan = _semantic_fixture([question])
    first_step = {**plan["steps"][0], "search_terms": ["对账专员"]}
    plan["steps"] = [first_step, {**first_step, "requires": [1]}]
    requirements, summary_steps = parse_semantic_plan(
        [question], json.dumps(plan, ensure_ascii=False)
    )
    draft = build_solution_manifest(catalogue, requirements)
    text = workflow_reply(
        draft, db=catalogue, requirements=requirements, summary_steps=summary_steps
    )
    summary, appendix = text.split("\n## 系统配置清单\n")
    configuration, details = appendix.split("\n## 实施明细\n")
    assert "对账专员" in configuration and "0 元" in configuration
    assert "商品标价合计 0 元，共 1 件" in summary and "商品费用待核实" not in summary
    assert "您的预算" not in summary and "/market/catalog/" not in summary
    assert details.count("/market/catalog/") == 1


@pytest.mark.asyncio
async def test_wholesale_advisor_estimates_without_budget_and_keeps_costs_private(
    catalogue, monkeypatch
):
    from modstore_server import agent_butler_api as facade
    from modstore_server.models import AiModelPrice

    question = "我是饮料批发商，门店用微信改数量，仓库还按旧单发货。保留Excel，帮我设计一套企业解决方案。"
    plan = _semantic_fixture([question])
    plan["steps"] = [
        dict(
            plan["steps"][0],
            action="跟单员核对门店改单并更新出库清单",
            search_terms=["对账专员"],
        )
    ]
    plan["delivery"] = dict(
        scope="light", days=[3, 7], input_k=[1000, 2000], output_k=[500, 1000]
    )
    catalogue.add(
        AiModelPrice(
            provider="demo",
            model="test",
            enabled=True,
            official_input_price_per_1k=0.01,
            official_output_price_per_1k=0.02,
        )
    )
    catalogue.commit()
    monkeypatch.setattr(facade, "_corp_chat_rate_allow", lambda *_: None)
    monkeypatch.setattr(facade, "_public_contact_client_key", lambda *_: "fixture")
    monkeypatch.setattr(
        facade, "_resolve_corp_credentials", lambda *_: ("demo", "test", "", None)
    )
    missing = {key: value for key, value in plan.items() if key != "delivery"}
    dispatch = AsyncMock(
        side_effect=[
            {"ok": True, "finish_reason": "stop", "content": json.dumps(data)}
            for data in (missing, plan)
        ]
    )
    monkeypatch.setattr(facade, "chat_dispatch", dispatch)
    request = CorpChatDTO(
        page_id="solutions", messages=[ButlerMessageDTO(role="user", content=question)]
    )
    result = await butler_corp_chat(
        SimpleNamespace(), request, db=catalogue, authorization=None
    )
    assert dispatch.await_count == 2
    assert "项目预估总价（新购）约 7,530 元–13,560 元" in result["content"]
    assert "扣除软件费后约 4,530 元–10,560 元" in result["content"]
    assert "input_k" not in str(result) and "output_k" not in str(result)
    assert (
        build_solution_manifest(catalogue, result["manifest_requirements"])
        == result["manifest_draft"]
    )


def test_delivery_cost_bounds_and_markup(catalogue, monkeypatch):
    from decimal import Decimal
    from modstore_server import llm_billing
    from modstore_server.solution_budget import delivery_estimate

    monkeypatch.setattr(
        llm_billing,
        "default_model_prices",
        lambda db: (Decimal("0.01"), Decimal("0.02"), Decimal(0)),
    )

    def estimate(**updates):
        effort = dict(
            scope="complex", days=[7, 30], input_k=[100, 200], output_k=[50, 100]
        )
        return delivery_estimate(catalogue, "demo", "test", effort | updates)

    assert estimate() == (Decimal("10503.00"), Decimal("45006.00"))
    assert estimate(scope="standard", days=[0, 0], input_k=[0, 0], output_k=[0, 0]) == (
        0,
        0,
    )
    for invalid in [
        dict(scope="light"),
        dict(days=[30, 7]),
        dict(days=[7, 7]),
        dict(days=[7, 31]),
        dict(input_k=[True, 2]),
        dict(output_k=[-1, 2]),
        dict(price=99),
        dict(scope=[]),
    ]:
        assert estimate(**invalid) is None


def test_customer_view_preserves_batch_codes_and_service_terms(catalogue):
    from modstore_server.solution_manifest import parse_semantic_plan, workflow_reply

    question = "帮我做质检方案，也想了解试用。"
    plan = {
        "context_sources": [],
        "steps": [
            {
                "action": "用autonomy-gap-analyst核对批次LOT-010",
                "input": "批号",
                "output": "报告",
                "acceptance": "能查到LOT-010",
                "search_terms": ["autonomy-gap-analyst"],
                "requires": [],
                "sources": [1],
            }
        ],
    }
    requirements, refs = parse_semantic_plan([question], json.dumps(plan))
    draft = build_solution_manifest(catalogue, requirements)
    reply = workflow_reply(
        draft,
        db=catalogue,
        requirements=requirements,
        summary_steps=refs,
        commercial_terms="试用服务的具体条款",
    )
    summary, details = reply.split("\n## 实施明细\n")
    assert "autonomy-gap-analyst" not in reply and "LOT-010" in summary
    assert "查看官方收费和服务条款" in summary and "试用服务的具体条款" in details


@pytest.mark.asyncio
async def test_enterprise_body_progresses_during_private_planning(catalogue, monkeypatch):
    from modstore_server import agent_butler_api as facade
    from modstore_server import agent_butler_api_merged as routes
    from modstore_server import solution_capabilities

    catalog_reads = []
    original_catalog = solution_capabilities.public_planning_catalog

    def read_catalog(db):
        catalog_reads.append(db)
        return original_catalog(db)

    monkeypatch.setattr(solution_capabilities, "public_planning_catalog", read_catalog)
    question = "请帮我设计一套仓库和订单核对方案"
    plan = _semantic_fixture([question])
    steps = plan["steps"][:3]
    steps[0]["search_terms"] = ["private-lookup-id"]
    allow_second = asyncio.Event()
    allow_finish = asyncio.Event()
    monkeypatch.setattr(
        facade, "_resolve_corp_credentials", lambda *_: ("test", "example", "", None)
    )

    async def planning_stream(provider, **kwargs):
        assert kwargs["response_format"] == {"type": "json_object"}
        kwargs["on_reasoning"]("内部规划说明不得发送给客户")
        yield {"type": "delta", "delta": '{"summary_steps":[1,2,3],"context_sources":[1],"steps":['}
        yield {"type": "delta", "delta": json.dumps(steps[0], ensure_ascii=False) + ","}
        await allow_second.wait()
        yield {"type": "delta", "delta": json.dumps(steps[1], ensure_ascii=False) + ","}
        await allow_finish.wait()
        yield {"type": "delta", "delta": json.dumps(steps[2], ensure_ascii=False) + '],"delivery":' + json.dumps(STANDARD) + "}"}
        yield {"type": "finish", "finish_reason": "stop"}

    monkeypatch.setattr(facade, "chat_dispatch_stream", planning_stream)
    updates = asyncio.Queue()
    task = asyncio.create_task(
        routes._public_planned_answer(
            catalogue,
            [question],
            False,
            lambda _phase: None,
            updates.put_nowait,
            lambda: pytest.fail("unexpected reset"),
        )
    )
    try:
        first = await asyncio.wait_for(updates.get(), 2)
        assert steps[0]["action"] in first
        assert "您可以这样验收" not in first and not task.done()
        allow_second.set()
        second = await asyncio.wait_for(updates.get(), 2)
        assert "您可以这样验收" in second and not task.done()
        allow_finish.set()
        result = await asyncio.wait_for(task, 5)
        shown = first + second + updates.get_nowait()
        assert "后续安排" in shown and result["content"].startswith(shown)
        assert not any(
            value in shown
            for value in (
                "private-lookup-id",
                "内部规划",
                "summary_steps",
                "search_terms",
                "catalog_items",
            )
        )
        assert result["manifest_draft"]["steps"]
        assert list(catalog_reads) == [catalogue]
        assert "系统配置清单" in result["content"] and "配置明细" in result["content"]
        assert updates.empty()
    finally:
        allow_second.set()
        allow_finish.set()
        await task


def test_plan_preview_supports_only_covered_complete_steps():
    from modstore_server.solution_manifest import streaming_workflow_intro

    questions = ["核对订单。", "核对库存。"]
    step = _semantic_fixture(questions)["steps"][0]
    header = '{"summary_steps":[1],"context_sources":[],"steps":['
    raw_step = json.dumps(step, ensure_ascii=False)
    assert not streaming_workflow_intro(questions, header + raw_step)
    covered = header.replace('"context_sources":[]', '"context_sources":[2]')
    assert not streaming_workflow_intro(questions, covered + raw_step[:-1])
    assert step["action"] in streaming_workflow_intro(questions, covered + raw_step)


@pytest.mark.asyncio
async def test_discarded_enterprise_attempt_clears_reviewed_prefix(monkeypatch):
    from modstore_server import agent_butler_api as facade
    from modstore_server import agent_butler_api_merged as routes
    from modstore_server import solution_capabilities

    question = "设计仓库对账方案"
    step = _semantic_fixture([question])["steps"][0]
    clarification = "您用什么字段关联订单和入库单？"
    attempts = 0

    async def provider(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            yield {"type": "delta", "delta": '{"summary_steps":[1],"context_sources":[],"steps":['}
            yield {"type": "delta", "delta": json.dumps(step, ensure_ascii=False) + ","}
            yield {"type": "finish", "finish_reason": "length"}
        else:
            yield {
                "type": "delta",
                "delta": json.dumps({"clarifying_question": clarification}, ensure_ascii=False),
            }
            yield {"type": "finish", "finish_reason": "stop"}

    monkeypatch.setattr(solution_capabilities, "public_planning_catalog", lambda *_: ({}, False))
    monkeypatch.setattr(facade, "_resolve_corp_credentials", lambda *_: ("test", "model", "", None))
    monkeypatch.setattr(facade, "chat_dispatch_stream", provider)
    seen = []
    result = await routes._public_planned_answer(
        None, [question], False, lambda *_: None, seen.append, lambda: seen.append(None)
    )
    assert len(seen) == 2 and step["action"] in seen[0] and seen[1] is None
    assert result == {"success": True, "content": clarification, "message": clarification}
    assert attempts == 2


@pytest.mark.asyncio
async def test_planner_starts_with_enough_output_budget_for_complete_json(catalogue, monkeypatch):
    from modstore_server import agent_butler_api as facade
    from modstore_server import agent_butler_api_merged as routes

    question = "我们是一家50人的制造工厂，请给出完整生产管理落地方案"
    complete = json.dumps(_semantic_fixture([question]), ensure_ascii=False)
    requested = []

    async def planning_stream(provider, **kwargs):
        requested.append(kwargs["max_tokens"])
        if kwargs["max_tokens"] == 4096:
            # Production spends about 40s and finishes with length after a
            # partial JSON document; repeating the whole plan misses deadline.
            yield {"type": "delta", "delta": '{"steps":[{"action":"半截方案'}
            yield {"type": "finish", "finish_reason": "length"}
            return
        yield {"type": "delta", "delta": complete}
        yield {"type": "finish", "finish_reason": "stop"}

    monkeypatch.setattr(facade, "_resolve_corp_credentials", lambda *_: ("test", "model", "", None))
    monkeypatch.setattr(facade, "chat_dispatch_stream", planning_stream)
    requirements, summary, _, _ = await routes._semantic_solution_requirements(
        catalogue, [question], preview=lambda _summary: None
    )
    assert requested == [8192]
    assert "【待确认实施步骤】" in requirements
