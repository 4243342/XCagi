"""Public catalog pricing is tied to a live SQL listing and the exact public archive."""

import hashlib
import json
import re
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from modstore_server.agent_butler_api import ButlerMessageDTO, CorpChatDTO, butler_corp_chat
from modstore_server.models import CatalogItem, User
from modstore_server.solution_advisor_catalog import (
    CatalogLookupUnavailable,
    advisor_catalog_items,
    asks_software_terms,
    build_solution_manifest,
    direct_software_answer,
    market_price_clause,
    public_terms_fallback,
)
from tests.fixtures.solution_catalog import CUSTOMER_QUESTION as CUSTOMER_QUESTION
from tests.fixtures.solution_catalog import STANDARD
from tests.fixtures.solution_catalog import _semantic_fixture as _semantic_fixture
from tests.fixtures.solution_catalog import catalogue as catalogue
from tests.test_catalog_auto_publish import signing_key as signing_key


def test_public_price_uses_current_listing_and_excludes_unavailable_packages(tmp_path, monkeypatch):
    monkeypatch.setenv("MODSTORE_CATALOG_DIR", str(tmp_path))
    engine = create_engine("sqlite://")
    User.__table__.create(engine)
    CatalogItem.__table__.create(engine)
    files = tmp_path / "files"
    files.mkdir()
    records = []
    with Session(engine) as db:
        for tag in (
            "ok",
            "private",
            "delisted",
            "pending",
            "missing",
            "internal",
            "hidden-manifest",
        ):
            pid = "user-customer-service-officer" if tag == "internal" else f"inventory-{tag}"
            filename = f"{tag}.zip"
            target = files / filename
            manifest = {
                "id": pid,
                "version": "1.0.2",
                "name": "库存盘点",
                "artifact": "employee_pack",
            }
            if tag == "hidden-manifest":
                manifest["visibility"] = "private"
            with zipfile.ZipFile(target, "w") as archive:
                archive.writestr("manifest.json", json.dumps(manifest))
            digest = hashlib.sha256(target.read_bytes()).hexdigest()
            if tag == "missing":
                target.unlink()
            records.append(
                {
                    "id": pid,
                    "version": "1.0.2",
                    "stored_filename": filename,
                    "sha256": digest,
                    "commerce": {"price": 999},
                    "visibility": "private" if tag == "private" else "public",
                }
            )
            db.add(
                CatalogItem(
                    pkg_id=pid,
                    name="库存盘点",
                    version="1.0.2",
                    artifact="employee_pack",
                    price=19.90,
                    stored_filename=filename,
                    sha256=digest,
                    compliance_status="pending" if tag == "pending" else "approved",
                    is_public=tag != "delisted",
                )
            )
        db.commit()
        (tmp_path / "packages.json").write_text(json.dumps({"packages": records}), encoding="utf-8")
        assert [r["pkg_id"] for r in advisor_catalog_items(db, ["库存盘点"])] == ["inventory-ok"]
        assert advisor_catalog_items(db, ["库存盘点", "多少钱"])[0]["price_cny"] == "19.90"
        item = db.query(CatalogItem).filter_by(pkg_id="inventory-ok").one()
        item.price = 0
        db.commit()
        assert advisor_catalog_items(db, ["inventory-ok"])[0]["price_cny"] == "0.00"
        assert advisor_catalog_items(db, ["海龟繁育"]) == []
        (tmp_path / "packages.json").write_text("invalid json", encoding="utf-8")
        with pytest.raises(CatalogLookupUnavailable):
            advisor_catalog_items(db, ["库存盘点"])
    engine.dispose()


@pytest.mark.asyncio
async def test_price_request_on_advisor_surface_uses_public_quote_without_model(monkeypatch):
    import modstore_server.agent_butler_api as facade

    monkeypatch.setattr(facade, "_corp_chat_rate_allow", lambda key: None)
    monkeypatch.setattr(facade, "_public_contact_client_key", lambda request: "test")
    credentials = Mock(side_effect=AssertionError("a public price requires no model"))
    monkeypatch.setattr(facade, "_resolve_corp_credentials", credentials)
    body = CorpChatDTO(
        page_id="solutions", messages=[ButlerMessageDTO(role="user", content="报价多少钱？")]
    )
    result = await butler_corp_chat(SimpleNamespace(), body, db=None, authorization=None)
    assert result["catalog_items"] == [] and "待确认" in result["content"]
    credentials.assert_not_called()


def test_catalog_failure_is_not_empty_result():
    broken = Mock()
    broken.query.side_effect = RuntimeError("storage unavailable")
    with pytest.raises(CatalogLookupUnavailable):
        advisor_catalog_items(broken, ["库存盘点"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "question", ["了解本地部署和收费", "¥999 起定制和 ¥3,000 买断分别包含哪些权益？"]
)
async def test_official_terms_are_answered_without_market_or_model(monkeypatch, question):
    import modstore_server.agent_butler_api as facade
    import modstore_server.solution_advisor_catalog as catalog

    monkeypatch.setattr(facade, "_corp_chat_rate_allow", lambda *_: None)
    monkeypatch.setattr(facade, "_public_contact_client_key", lambda *_: "test")
    monkeypatch.setattr(
        facade, "_resolve_corp_credentials", lambda *_: pytest.fail("unexpected LLM")
    )
    monkeypatch.setattr(
        catalog, "advisor_catalog_items", lambda *_: pytest.fail("unexpected market query")
    )
    body = CorpChatDTO(
        page_id="solutions", messages=[ButlerMessageDTO(role="user", content=question)]
    )
    result = await butler_corp_chat(SimpleNamespace(), body, db=None, authorization=None)
    content = result["content"]
    assert "3,000 元" in content and "999 元起" in content
    assert "客户、商品、订单与出货管理及 AI 入口" in content
    assert "验收方式和总报价" in content
    assert "不转为 AI 余额" in content and "/pricing.html" in content
    if "本地部署" in question:
        assert "客户自己的电脑" in content and "/download" in content


@pytest.fixture
def public_client():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import modstore_server.agent_butler_api as facade

    app = FastAPI()
    app.include_router(facade.router)
    app.dependency_overrides[facade.get_db] = lambda: None
    with TestClient(app) as client:
        yield client


@pytest.mark.parametrize("endpoint", ["corp-chat", "corp-chat/stream"], ids=["json", "sse"])
@pytest.mark.parametrize(
    "question",
    [
        "我现在就要买 ¥99 体验版或 ¥3,000 买断，具体点哪里付款开通？",
        "先跳过方案，我要购买99元体验版，给我付款链接。",
        "直接购买3000元买断，在哪里下单付款？",
        "不要继续做方案，我现在就要买 ¥99 体验版或 ¥3,000 买断，具体点哪里付款开通？",
        "先不想听方案了，就买99元体验版，付款链接呢？",
        "不要继续做方案，我现在就要买 ¥99 体验版，能不能直接给付款链接？",
        "不想继续听方案，能否给我 ¥3,000 买断的支付链接？",
        "不要继续方案，直接买99元体验，付款后如何开通？",
    ],
    ids=[
        "both-plans",
        "trial-only",
        "buyout-only",
        "skip-planning",
        "stop-plan-followup",
        "can-give-link",
        "could-give-link",
        "future-activation",
    ],
)
def test_paid_checkout_followup_keeps_clickable_entries_without_model(
    monkeypatch,
    public_client,
    endpoint,
    question,
):
    from fastapi import HTTPException

    import modstore_server.agent_butler_api as facade
    import modstore_server.solution_advisor_catalog as catalog

    monkeypatch.setattr(facade, "_corp_chat_rate_allow", lambda *_: None)
    monkeypatch.setattr(facade, "_public_contact_client_key", lambda *_: "test")
    credentials = Mock(side_effect=HTTPException(503, "model unavailable"))
    monkeypatch.setattr(facade, "_resolve_corp_credentials", credentials)
    lookup = Mock(return_value=[])
    monkeypatch.setattr(catalog, "advisor_catalog_items", lookup)
    monkeypatch.setattr(
        "modstore_server.xiaoc_cs_ssot.knowledge_block_for_query", lambda *a, **kw: ""
    )
    response = public_client.post(
        f"/api/agent/butler/{endpoint}",
        json={
            "page_id": "solutions",
            "messages": [
                {
                    "role": "user",
                    "content": "我们做出货单 Excel、特殊格式对账和月底考勤，请设计企业方案。",
                },
                {
                    "role": "assistant",
                    "content": "建议先核对业务范围；特殊格式对账和考勤需要确认规则。",
                },
                {"role": "user", "content": question},
            ],
        },
    )
    assert response.status_code == 200
    if endpoint.endswith("/stream"):
        events = [
            json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")
        ]
        assert not any(event["type"] == "error" for event in events)
        results = [event["result"] for event in events if event["type"] == "result"]
        assert len(results) == 1
        result = results[0]
        visible = ""
        for event in events:
            if event["type"] == "reset":
                visible = ""
            elif event["type"] == "delta":
                visible += event["text"]
        assert visible == result["content"]
    else:
        result = response.json()
    content = result["content"]
    links = re.findall(r"\[([^\]]+)\]\(([^)]+)\)", content)
    for plan in ("saas-trial-30", "saas-permanent-standard"):
        assert any(
            href == f"/market/account-plans?plan={plan}&source=official-site" for _, href in links
        )
    assert "saas-personal-free" not in content
    assert "登录" in content and "支付" in content
    assert result["message"] == content
    credentials.assert_not_called()
    lookup.assert_not_called()


@pytest.mark.parametrize(
    "question",
    [
        "我要购买99元库存模块，在哪里付款？",
        "我要买3000元的AI员工，给我下单链接。",
        "我要购买99元AI会员，哪里支付？",
        "99元体验版已经付款，为什么还不能用？",
        "我买的3000元买断想退款，在哪里申请？",
        "99元体验版到期怎么续费？",
        "我现在要买99元体验版，特殊格式对账和考勤能当天一键套用吗？",
        "不想买99体验先看方案。",
        "99体验付款失败。",
        "我不想现在买99元体验版，只想先看看介绍",
        "我不打算现在购买3000元买断，先了解一下",
        "我不需要购买标准软件，先介绍一下功能",
        "我买了99元体验版，怎么开通？",
        "我购买了3000元买断，请问哪里开通？",
        "我想购买3000元定制服务，具体点哪里付款？",
        "我要支付99元的定制订单，入口在哪？",
        "99元体验版付款后无法登录，怎么开通？",
        "我想买99元体验，能不能发工资？",
    ],
)
def test_checkout_shortcut_preserves_other_products_support_and_business_questions(question):
    assert not direct_software_answer(question)


def test_compound_question_publishes_official_terms_and_preserves_workflow(
    monkeypatch, public_client
):
    import modstore_server.agent_butler_api as facade

    monkeypatch.setattr(facade, "_corp_chat_rate_allow", lambda *_: None)
    monkeypatch.setattr(facade, "_public_contact_client_key", lambda *_: "test")
    monkeypatch.setattr(
        facade, "_resolve_corp_credentials", lambda *_: ("test", "example", "", None)
    )
    monkeypatch.setattr(
        "modstore_server.xiaoc_cs_ssot.knowledge_block_for_query", lambda *a, **kw: ""
    )
    monkeypatch.setattr(
        facade,
        "chat_dispatch",
        AsyncMock(
            return_value={
                "ok": True,
                "finish_reason": "stop",
                "content": (
                    "### 确认输入与规则\n按订单编号比对两张表。"
                    "### 30 天企业体验\n[购买 ¥99 企业体验](/market/account-plans?plan=saas-trial-30&source=official-site)。\n"
                    "### ¥3,000 软件买断\n[购买 ¥3,000 买断](/market/account-plans?plan=saas-permanent-standard&source=official-site)。\n"
                    "¥999 起定制和 ¥3,000 买断的具体权益尚未在权威市场目录中得到确认。\n\n"
                    "### 价格边界\n买断要 8,888 元。\n"
                    "按订单号联查发货与回款，按行输出。\n"
                    "### 试跑演示\n点这个链接就能开通演示环境。\n"
                    "在本地新建以下两条样例记录。\n"
                    "| 订单号 | 订单价格 | 回款 |\n| --- | ---: | ---: |\n"
                    "| DEMO-017 | ¥120 | ¥95 |\n"
                    "按订单号关联，订单金额减去回款金额。\n"
                    "预期结果：DEMO-017 差额为 25 元。\n\n### 核对结果\n请标出差异行。"
                ),
            }
        ),
    )
    question = "订单对账怎么做？¥999 起定制和 ¥3,000 买断的具体权益是什么？能试跑、看无剪辑演示吗？"
    response = public_client.post(
        "/api/agent/butler/corp-chat",
        json={
            "page_id": "solutions",
            "messages": [{"role": "user", "content": question}],
        },
    )
    assert response.status_code == 200
    result = response.json()
    content = result["content"]
    assert result["message"] == content
    assert "8,888" not in content and "按订单号联查发货与回款，按行输出。" in content
    assert "### 试跑演示" in content and "| 订单号 | 订单价格 | 回款 |" in content
    assert "| DEMO-017 | ¥120 | ¥95 |" in content
    assert "按订单号关联，订单金额减去回款金额。" in content
    assert "预期结果：DEMO-017 差额为 25 元。" in content
    assert "按订单编号比对两张表" in content and "请标出差异行" in content
    assert "尚未在权威市场目录" not in content and "就能开通" not in content
    assert "999 元起" in content and "3,000 元" in content and "及 AI 入口" in content
    assert "无剪辑演示的可用性待确认" in content
    for plan in ("saas-trial-30", "saas-permanent-standard"):
        assert content.count(f"/market/account-plans?plan={plan}&source=official-site") == 2


def test_market_quote_outage_remains_distinct_from_an_empty_market(monkeypatch, public_client):
    import modstore_server.agent_butler_api as facade
    import modstore_server.solution_advisor_catalog as market

    monkeypatch.setattr(facade, "_corp_chat_rate_allow", lambda *_: None)
    monkeypatch.setattr(facade, "_public_contact_client_key", lambda *_: "test")
    monkeypatch.setattr(
        facade, "_resolve_corp_credentials", lambda *_: pytest.fail("unexpected LLM")
    )
    lookup = Mock(side_effect=CatalogLookupUnavailable("offline"))
    monkeypatch.setattr(market, "advisor_catalog_items", lookup)
    query = {
        "page_id": "solutions",
        "messages": [{"role": "user", "content": "库存Mod标价是 999 元吗？"}],
    }
    unavailable = public_client.post("/api/agent/butler/corp-chat", json=query)
    assert unavailable.status_code == 503 and "市场目录暂不可用" in unavailable.text
    lookup.side_effect = None
    lookup.return_value = []
    empty = public_client.post("/api/agent/butler/corp-chat", json=query)
    assert empty.status_code == 200 and empty.json()["catalog_items"] == []
    assert "暂未在当前公开市场目录" in empty.json()["content"]


def test_software_followup_and_employee_followup_keep_their_subject():
    assert asks_software_terms(["准备本地部署", "怎么收费？"])
    assert not asks_software_terms(["库存盘点员工", "多少钱？"])
    assert market_price_clause("软件买断多少钱？库存盘点插件多少钱？") == "库存盘点插件多少钱"
    assert market_price_clause("标准软件价格？库存Mod标价多少？") == "库存Mod标价多少"
    assert not asks_software_terms(["库存Mod标价是 999 元吗？"])


@pytest.mark.parametrize("failure", ["truncated", "unavailable"])
def test_official_fallback_discards_failed_generation_and_lists_verifiable_results(
    monkeypatch,
    public_client,
    failure,
):
    from fastapi import HTTPException

    import modstore_server.agent_butler_api as facade

    monkeypatch.setattr(facade, "_corp_chat_rate_allow", lambda *_: None)
    monkeypatch.setattr(facade, "_public_contact_client_key", lambda *_: "test")
    monkeypatch.setattr(
        "modstore_server.xiaoc_cs_ssot.knowledge_block_for_query", lambda *a, **kw: ""
    )
    credentials = Mock(return_value=("test", "example", "", None))
    if failure == "unavailable":
        credentials.side_effect = HTTPException(503, "unavailable")
    monkeypatch.setattr(facade, "_resolve_corp_credentials", credentials)
    dispatch = AsyncMock(
        return_value={
            "ok": True,
            "finish_reason": "length",
            "content": "不可发布的半句草稿",
            "reasoning_trace": "private provider thoughts",
        }
    )
    monkeypatch.setattr(facade, "chat_dispatch", dispatch)
    question = "两张表如何对账？¥999 起定制和 ¥3,000 买断的价格边界，能试跑并看无剪辑演示吗？"
    response = public_client.post(
        "/api/agent/butler/corp-chat",
        json={
            "page_id": "solutions",
            "messages": [{"role": "user", "content": question}],
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["answer_source"] == "official_terms_fallback"
    assert "个性化业务分析本轮暂时不可用" in body["content"]
    assert "999 元起" in body["content"] and "3,000 元" in body["content"]
    assert "虚构数据" in body["content"] and "DEMO-017 少收 25 元" in body["content"]
    assert "120 − 95 = 25" in body["content"] and "差额为 0 元" in body["content"]
    assert "不可发布" not in response.text and "private provider" not in response.text
    assert dispatch.await_count == (2 if failure == "truncated" else 0)

    ordinary = public_client.post(
        "/api/agent/butler/corp-chat",
        json={
            "page_id": "solutions",
            "messages": [{"role": "user", "content": "帮我对两张表查找差额"}],
        },
    )
    assert ordinary.status_code == 503 and "999" not in ordinary.text


@pytest.mark.parametrize(
    "personal, verified",
    [
        ({"amount_cents": 0, "license_type": "free"}, True),
        ({"amount_cents": 275000}, False),
        (None, False),
    ],
)
def test_missing_personal_plan_metadata_does_not_break_the_software_quote(
    monkeypatch, personal, verified
):
    from modstore_server import account_license_plans as catalog

    lookup = catalog.account_license_plan
    monkeypatch.setattr(
        catalog,
        "account_license_plan",
        lambda key: personal if key == catalog.PERSONAL_PLAN_ID else lookup(key),
    )
    answer = catalog.public_software_price_summary()
    assert "3,000 元" in answer and "999 元起" in answer
    assert ("**个人免费体验**：¥0" in answer) is verified
    assert ("saas-personal-free" in answer) is verified


@pytest.mark.asyncio
@pytest.mark.parametrize("question", ["了解 AI 员工", "咨询产品价格", "售后与技术支持"])
async def test_reception_direct_answers_route_product_interest_not_support(monkeypatch, question):
    import modstore_server.agent_butler_api as facade

    monkeypatch.setattr(facade, "_corp_chat_rate_allow", lambda *_: None)
    monkeypatch.setattr(facade, "_public_contact_client_key", lambda *_: "test")
    monkeypatch.setattr(
        facade, "_resolve_corp_credentials", lambda *_: pytest.fail("unexpected LLM")
    )
    body = CorpChatDTO(page_id="home", messages=[ButlerMessageDTO(role="user", content=question)])
    result = await butler_corp_chat(SimpleNamespace(), body, db=None, authorization=None)
    content = result["content"]
    if question == "售后与技术支持":
        assert "/market/customer-service" in content
        assert "带着需求找小X" not in content
    else:
        assert "带着需求找小X" in content
        assert "/solutions.html#online-consultation" in content
        assert ("岗位" if "员工" in question else "3,000 元") in content


def test_semantic_composition_keeps_multiple_system_mods_and_explicit_gap(catalogue):
    from modstore_server.solution_manifest import semantic_requirements, workflow_reply

    questions = ["打通仓库、采购和财务，再按公司规则生成利润分析。"]
    plan = {
        "context_sources": [],
        "steps": [
            {
                "action": "关联入库、采购和财务记录，按利润规则汇总",
                "input": "采购单、库存流水及财务明细",
                "output": "利润分析表",
                "acceptance": "每笔记录可追溯，合计金额一致",
                "search_terms": [
                    "xcagi-wms",
                    "procurement-test",
                    "finance-test",
                    "客户利润计算规则",
                ],
                "sources": [1],
                "requires": [],
            }
        ],
    }
    requirements = semantic_requirements(questions, json.dumps(plan, ensure_ascii=False))
    draft = build_solution_manifest(catalogue, requirements)
    items = draft["steps"][0]["items"]
    assert [item["package_id"] for item in items if item["status"] == "ready"] == [
        "xcagi-wms",
        "procurement-test",
        "finance-test",
    ]
    assert items[-1] == {"kind": "custom", "status": "pending_custom", "name": "客户利润计算规则"}
    reply = workflow_reply(draft, db=catalogue, requirements=requirements)
    assert "可供选用：WMS 仓储管理" in reply and "待核实的功能：客户利润计算规则" in reply
    assert "3,000 元" in reply
    assert "MXE1-" not in reply


def test_public_capability_terms_resolve_to_baseline_release_or_review(
    catalogue, monkeypatch, tmp_path
):
    from modstore_server import solution_capabilities as caps
    from modstore_server.enterprise_solution_manifest import SolutionManifest
    from modstore_server.solution_manifest import (
        build_manifest,
        semantic_requirements,
        workflow_reply,
    )

    monkeypatch.setattr(caps, "_host_source_root", lambda: tmp_path)
    candidates, _ = caps.public_planning_catalog(catalogue)
    # Registry metadata can change ahead of its signed release.
    candidates["finance-test"]["tags"].append("尚未发布的新算法")
    candidates["finance-shadow"] = {
        **candidates["finance-test"],
        "id": "finance-shadow",
        "tags": [],
    }
    suggestions = caps.configuration_term_index(candidates, {})
    assert suggestions["逐单核对实收差额"] == "finance-test"
    assert suggestions["试验读取"] is None
    steps = [
        ["商品档案", "基础库存"],  # Ordinary ERP scope.
        ["finance-test", "库存台账"],  # Explicit ID selects the signed release.
        ["试验读取"],  # Both table readers declare this capability.
        ["尚未发布的新算法"],  # This label exists only in planning metadata.
        ["跨店库存实时同步"],  # Specific integration, beyond the standard ledger.
        ["逐单核对实收差额"],  # A tag alone can suggest but never bind a product.
        ["FMS 财务管理"],  # A source-only homonym also makes the name ambiguous.
    ]
    plan = {
        "context_sources": [],
        "steps": [
            {
                "action": "核对经办记录",
                "input": "业务明细",
                "output": "核对记录",
                "acceptance": "记录一致",
                "search_terms": terms,
                "sources": [1],
                "requires": [],
            }
            for terms in steps
        ],
    }
    requirements = semantic_requirements(
        ["同步业务记录并核对差额"], json.dumps(plan, ensure_ascii=False)
    )
    draft = build_manifest(catalogue, requirements, candidates=candidates)
    SolutionManifest.model_validate(draft)
    assert [
        item["package_id"]
        for step in draft["steps"]
        for item in step["items"]
        if item["status"] == "ready"
    ] == ["finance-test"]
    assert draft["steps"][0]["items"][0]["name"] == "复用标准版轻量 ERP（产品档案、基础库存）"
    assert [item["status"] for item in draft["steps"][1]["items"]] == ["ready"]
    assert [step["items"][0]["name"] for step in draft["steps"][2:]] == [
        terms[0].casefold() for terms in steps[2:]
    ]
    details = workflow_reply(draft)
    assert "标准版基础能力：产品档案、基础库存" in details
    assert "待核实的功能：复用标准版" not in details


def test_configuration_selects_real_system_and_separates_unpublished_candidates(
    catalogue, monkeypatch, tmp_path
):
    from modstore_server import solution_capabilities as caps
    from modstore_server.solution_manifest import semantic_requirements, workflow_reply

    root = tmp_path / "configuration-source"
    (root / "config").mkdir(parents=True)
    (root / "config" / "industry_baseline.json").write_text(
        json.dumps(
            {
                "system_mod_ids": ["xcagi-wms", "xcagi-mes", "xcagi-qms"],
                "onboarding_open_industry_ids": ["食品制造"],
                "industry_packages": {
                    "食品制造": {
                        "mod_id": "food-beverage-industry",
                        "product_name": "食品饮料制造行业包",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    (root / "config" / "industry_presets.json").write_text(
        json.dumps(
            {
                "company_industry_catalog": {
                    "options": [
                        {"id": "食品制造", "name": "食品与饮料制造", "aliases": ["食品加工"]}
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    for pid, name, visible in (
        ("xcagi-mes", "MES 生产执行管理", True),
        ("xcagi-qms", "QMS 质量管理", False),
    ):
        path = root / "mods" / pid
        path.mkdir(parents=True)
        (path / "manifest.json").write_text(
            json.dumps(
                {
                    "id": pid,
                    "name": name,
                    "artifact": "mod",
                    "scope": "global",
                    "public_listing": visible,
                    "version": "1.0.0",
                }
            ),
            encoding="utf-8",
        )
    monkeypatch.setattr(caps, "_host_source_root", lambda: root)
    question = "食品厂的生产仓储和批次追溯方案"
    plan = {
        "context_sources": [],
        "steps": [
            {
                "action": "登记生产批次并核对库存",
                "input": "工单和库存",
                "output": "批次记录",
                "acceptance": "批次与库存一致",
                "search_terms": ["仓储管理", "生产管理", "食品加工", "自有配方规则"],
                "sources": [1],
                "requires": [],
            }
        ],
    }
    requirements = semantic_requirements([question], json.dumps(plan))
    manifest = build_solution_manifest(catalogue, requirements)
    ready = [item for item in manifest["steps"][0]["items"] if item["status"] == "ready"]
    assert [item["package_id"] for item in ready] == ["xcagi-wms"]
    text = workflow_reply(manifest, db=catalogue, requirements=requirements)
    config = text.split("\n## 系统配置清单\n")[1].split("\n## 实施明细\n")[0]
    assert "WMS 仓储管理" in config and "1,000 元" in config
    assert "MES 生产执行管理 · 现有配置候选" in config
    assert "食品饮料制造行业包 · 现有配置候选" in config
    assert "QMS 质量管理" not in config
    assert "自有配方规则" in config
    summary, details = config.split("### 配置明细")
    assert "标准版自带" in summary and "WMS 仓储管理" in summary and "工期参考" in summary
    assert "已核验可选模块或员工 1 项" in summary and "已匹配现有候选 2 项" in summary
    assert "有 1 项业务能力需核实覆盖范围" in summary and "自有配方规则" not in summary
    assert "**待核实的业务能力**" in details and "自有配方规则" in details
    assert "**定制 MOD**" not in details and "**基础 MOD**" not in details
    assert config.count("/market/catalog/") == 1
    assert build_solution_manifest(catalogue, requirements) == manifest


@pytest.mark.asyncio
async def test_public_proposal_keeps_unsigned_market_candidate_in_configuration_only(
    catalogue, monkeypatch
):
    import modstore_server.agent_butler_api as facade
    from modstore_server import solution_capabilities as caps

    monkeypatch.setattr(caps, "_host_source_root", lambda: None)
    monkeypatch.setattr(facade, "_corp_chat_rate_allow", lambda *_: None)
    monkeypatch.setattr(facade, "_public_contact_client_key", lambda *_: "test")
    monkeypatch.setattr(
        facade, "_resolve_corp_credentials", lambda *_: ("test", "example", "", None)
    )
    plan = {
        "delivery": STANDARD,
        "context_sources": [],
        "steps": [
            {
                "action": "核对采购订单并归档",
                "input": "采购单",
                "output": "归档记录",
                "acceptance": "可按单号查看",
                "search_terms": ["采购订单", "unsigned-old", "自有归档规则"],
                "sources": [1],
                "requires": [],
            }
        ],
    }
    dispatch = AsyncMock(
        return_value={"ok": True, "finish_reason": "stop", "content": json.dumps(plan)}
    )
    monkeypatch.setattr(facade, "chat_dispatch", dispatch)
    request = CorpChatDTO(
        page_id="solutions", messages=[ButlerMessageDTO(role="user", content="请设计采购归档方案")]
    )
    result = await butler_corp_chat(SimpleNamespace(), request, db=catalogue, authorization=None)
    prompt = json.loads(dispatch.await_args.kwargs["messages"][1]["content"])[
        "capability_candidates"
    ]
    assert "unsigned-old" in {row["id"] for row in prompt["candidates"]}
    assert "采购订单" in prompt["standard_erp_capabilities"]
    configuration = result["content"].split("\n## 系统配置清单\n")[1].split("\n## 实施明细\n")[0]
    assert "未签名归档 · 现有配置候选" in configuration and "本次可复用：采购订单" in configuration
    assert "**待核实的业务能力**\n- 自有归档规则" in configuration
    assert "/market/catalog/" not in configuration
    assert all(
        "package_id" not in item
        for step in result["manifest_draft"]["steps"]
        for item in step["items"]
    )
    assert (
        build_solution_manifest(catalogue, result["manifest_requirements"])
        == result["manifest_draft"]
    )


def test_qualified_live_planner_terms_suggest_systems_without_quoting(catalogue, monkeypatch):
    from modstore_server import solution_capabilities as caps
    from modstore_server.solution_manifest import build_manifest, semantic_requirements

    monkeypatch.setattr(caps, "_host_source_root", lambda: None)
    candidates = {
        pid: {"id": pid, "name": name, "type": "system", "tags": []}
        for pid, name in (
            ("xcagi-wms", "WMS 仓储管理"),
            ("xcagi-mes", "MES 生产管理"),
            ("xcagi-qms", "QMS 质量管理"),
        )
    }
    terms = [
        "WMS库存盘点",
        "MES生产工单",
        "QMS来料检验",
        "MES 来料检验",
        "WMS自有温控接口",
        "SCM补货计划",
    ]
    plan = {
        "context_sources": [],
        "steps": [
            {
                "action": "核对食品厂仓储、车间与质检能力",
                "input": "现有台账",
                "output": "配置方案",
                "acceptance": "逐项核对",
                "search_terms": terms,
                "sources": [1],
                "requires": [],
            }
        ],
    }
    requirements = semantic_requirements(["请设计仓储、车间和来料检验方案"], json.dumps(plan))
    manifest = build_manifest(catalogue, requirements, candidates=candidates)
    # The fixture includes a signed WMS. A combined phrase alone is advisory.
    assert all("package_id" not in item for step in manifest["steps"] for item in step["items"])
    configuration = "\n".join(caps._configuration_lines(manifest, {}, {}, candidates=candidates))
    for row in candidates.values():
        assert row["name"] + " · 现有配置候选" in configuration
    unresolved = configuration.partition("**待核实的业务能力**")[2]
    assert all(term.casefold() in unresolved for term in terms[3:])
    assert all(term.casefold() not in unresolved for term in terms[:3])
    assert "/market/catalog/" not in configuration


def test_explicit_employee_survives_omission_from_live_planner_terms(catalogue, monkeypatch):
    from modstore_server import solution_capabilities as caps
    from modstore_server.solution_manifest import (
        build_manifest,
        semantic_requirements,
        workflow_reply,
    )

    monkeypatch.setattr(caps, "_host_source_root", lambda: None)
    employee = {
        "id": "excel-generate-employee",
        "name": "Excel 生成员",
        "type": "employee",
        "tags": [],
    }
    candidates = {employee["id"]: employee}
    task = {
        "action": "整理业务数据",
        "input": "台账",
        "output": "清单",
        "acceptance": "数据一致",
        "search_terms": ["冷链采集接口"],
        "sources": [1],
        "requires": [],
    }
    plan = json.dumps({"context_sources": [], "steps": [task]})
    requirements = semantic_requirements(["还想用 Excel 生成员出表，同时评估冷链采集接口"], plan)
    draft = build_manifest(catalogue, requirements, candidates=candidates)
    text = workflow_reply(draft, db=catalogue, requirements=requirements, candidates=candidates)
    assert "Excel 生成员 · 您点名的岗位" in text and "完整模块与岗位目录暂未载入" in text
    assert all("package_id" not in item for step in draft["steps"] for item in step["items"])
    assert (
        caps._requested_employee_ids("想用Excel生成员出表。后来决定不用Excel生成员", candidates)
        == set()
    )
    assert caps._requested_employee_ids("已有 Excel 生成员，想用其他岗位", candidates) == set()
    duplicate = {**employee, "id": "other-workbook"}
    assert not caps._requested_employee_ids(
        "请用 Excel 生成员", {**candidates, duplicate["id"]: duplicate}
    )


@pytest.mark.parametrize(
    ("registry_title", "source_title", "expected"),
    [
        ("来料验收员", "物料检验员", "来料验收员"),
        ("service-test", "物料检验员", "物料检验员"),
        ("service-test", None, "岗位名称待核实的 AI 员工"),
    ],
)
def test_public_employee_name_in_configuration(
    catalogue, monkeypatch, registry_title, source_title, expected
):
    from modstore_server import solution_capabilities as caps

    pid = "service-test"
    item = catalogue.query(CatalogItem).filter_by(pkg_id=pid).one()
    item.name = pid
    catalogue.flush()
    store = caps.load_store(strict=True)
    record = next(entry for entry in store["packages"] if entry["id"] == pid)
    record.update(name=registry_title, employee={"label": "仅内部可见的岗位"})
    monkeypatch.setattr(caps, "load_store", lambda **_: store)
    source = {pid: {"name": source_title}} if source_title else {}
    monkeypatch.setattr(caps, "public_configuration_candidates", lambda: source)

    candidates, _ = caps.public_planning_catalog(catalogue)
    step = {"action": "能力：service-test；工作：安排验收", "items": []}
    lines = caps._configuration_lines({"steps": [step]}, {}, {}, candidates=candidates)
    assert any(f"- {expected} · 现有配置候选" in line for line in lines)
    assert "仅内部可见的岗位" not in str(candidates) + str(lines)


@pytest.mark.parametrize("separator, amount", [("，", "5,000"), (",", "5,000"), ("，", "5，000")])
def test_budget_fallback_uses_business_facts_and_catalog_prices(separator, amount):
    question = f"我们是15人五金批发公司，出货单用Excel，还要核对库存和考勤{separator}{amount}预算。"
    assert asks_software_terms([question])
    result = public_terms_fallback(question)
    content = result["content"]
    assert result["answer_source"] == "official_terms_fallback"
    assert "15 人团队" in content
    assert "5,000 − 3,000" in content and "= 2,000 元" in content
    assert "1,001 元" not in content and "按实际工作量" in content
    assert "出货管理" in content and "库存：" in content and "考勤：" in content
    assert content.index("初步配置") < content.index("当前官方收费")
    assert "saas-trial-30" in content and "saas-permanent-standard" in content
    assert "manifest_draft" not in result
