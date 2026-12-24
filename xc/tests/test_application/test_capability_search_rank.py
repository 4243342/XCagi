from types import SimpleNamespace

from jsonschema import Draft202012Validator

from app.application import capability_catalog
from app.application.agent_orchestrator import tool_spec
from app.application.agent_orchestrator.tool_spec import get_tool_action_spec
from app.application.capability_catalog import capability_search_score
from app.infrastructure.xiaox.tool_schemas import (
    mcp_tool_definitions,
    project_task_tool_definitions,
)
from app.infrastructure.xiaox.tools import XiaoxToolBridge


def test_natural_chinese_market_and_delivery_queries_rank_real_domains():
    query = "帮我查市场商品数量和客户交付中心统计"
    market = capability_search_score(query, "market.overview", "市场总览、商品总数、在架、待审核")
    delivery = capability_search_score(query, "delivery.overview", "客户交付中心、企业客户数量、交付统计")
    unrelated = capability_search_score(query, "inventory.query", "仓库物料库存查询")
    assert market > unrelated
    assert delivery > unrelated
    assert capability_search_score("market.overview", "market.overview", "市场总览") == 1000


def test_platform_overviews_use_dynamic_read_without_fixed_shortcuts():
    specs = [get_tool_action_spec("market", "overview"), get_tool_action_spec("delivery", "overview")]
    tools = {tool.name: tool for tool in project_task_tool_definitions(mcp_tool_definitions(), specs)}
    assert not {"execute_market_overview", "execute_delivery_overview"} & tools.keys()
    schema = tools["execute_read"].input_schema
    validator = Draft202012Validator(schema)
    for spec in specs:
        assert validator.is_valid({"tool_id": spec.tool_id, "action": spec.action, "params": {}})
    assert "call_id" not in schema["required"] and "schema_digest" not in schema["required"]


def test_task_projection_exposes_only_exact_authorized_pairs_and_keeps_search_fallback():
    spec = get_tool_action_spec("market", "overview")
    definitions = mcp_tool_definitions()
    projected = {tool.name: tool for tool in project_task_tool_definitions(definitions, [spec])}
    read = projected["execute_read"].input_schema
    Draft202012Validator.check_schema(read)
    validator = Draft202012Validator(read)
    valid = {"tool_id": "market", "action": "overview", "params": {}}
    assert validator.is_valid(valid)
    assert not validator.is_valid({**valid, "action": "catalog_query"})
    assert not validator.is_valid({**valid, "params": {"tenant_id": "other"}})
    assert "call_id" not in read["required"] and "schema_digest" not in read["required"]
    assert "enum" not in projected["execute_action"].input_schema["properties"]["tool_id"]
    assert "schema_digest" not in projected["execute_action"].input_schema["required"]
    assert "execute_read" not in {
        tool.name for tool in project_task_tool_definitions(definitions, [])
    }
    assert not next(tool for tool in definitions if tool.name == "execute_read").input_schema.get("oneOf")


def test_natural_market_question_ignores_conversational_wrappers():
    for question in ("请问市场有多少商品", "麻烦帮我查一下市场有几个商品"):
        market = capability_search_score(question, "market.overview", "市场总览、商品总数、在架")
        unrelated = capability_search_score(question, "customers.query", "查询客户档案")
        assert market > unrelated


def test_exact_identity_retains_priority():
    assert capability_search_score("MARKET.OVERVIEW", "market.overview", "市场总览") == 1000


def test_registered_domain_and_business_synonyms_are_searchable():
    assert capability_search_score(
        "查询存货", "industry_warehouse.report", "月度明细", domain="库存"
    ) > capability_search_score(
        "查询存货", "customer.report", "月度明细", domain="客户"
    )
    assert capability_search_score("采购单", "purchase.query", "采购订单")


def test_plural_entity_ids_expose_write_actions_for_chinese_domain_queries():
    assert capability_search_score("客户", "customers.create", "购买单位管理") > 0
    assert capability_search_score("新增客户", "customers.create", "购买单位管理") > 0
    assert capability_search_score("创建产品", "products.create", "商品管理") > 0
    assert capability_search_score(
        "写入物料", "business_db.write", "受控业务数据库读写工具。允许访问 customers、products、materials"
    ) > 0


def test_business_write_and_finance_queries_rank_entity_action_first():
    assert capability_search_score(
        "记录一笔收入", "finance.create_transaction", "登记收入、支出等财务交易"
    ) > capability_search_score("记录一笔收入", "market.overview", "市场总览")
    assert capability_search_score(
        "入库", "inventory.stock_in", "库存仓库、库位、入库、出库与调拨管理"
    ) > capability_search_score("入库", "market.overview", "市场总览")
    assert capability_search_score(
        "给晨光电子下订单，产品C300，数量5",
        "sales.create_order",
        "销售订单与销售到收款闭环管理",
    ) > capability_search_score(
        "给晨光电子下订单，产品C300，数量5", "mrp.create_order", "物料订单"
    )


def test_denied_candidates_do_not_consume_projection_budget(monkeypatch):
    specs = {
        (f"fixture_{i:02d}", "query"): tool_spec.ToolActionSpecV2(
            tool_id=f"fixture_{i:02d}", action="query", description="库存查询",
            input_schema={"type": "object", "properties": {}},
        )
        for i in range(30)
    }
    permitted = ("fixture_29", "query")
    monkeypatch.setattr(tool_spec, "build_tool_specs_v2", lambda **kwargs: specs)
    monkeypatch.setattr(
        capability_catalog, "authorized_tool_specs",
        lambda context, **kwargs: {
            key: value for key, value in kwargs["specs"].items() if key == permitted
        },
    )
    monkeypatch.setattr(XiaoxToolBridge, "_allowed", classmethod(lambda cls, *a, **kw: True))
    binding = SimpleNamespace(metadata={}, context={}, run=SimpleNamespace(metadata={}))
    found = list(XiaoxToolBridge.visible_actions(
        binding, ["库存查询"], candidate_limit=8, inline_only=True,
    ))
    assert [(spec.tool_id, spec.action) for spec in found] == [permitted]


def test_employee_history_breaks_only_relevance_ties():
    from app.application.capability_catalog import rank_available_employees

    def employee(identity, label, completed, failed, status="observed"):
        return {
            "employee_id": identity,
            "label": label,
            "execution_facts": {"history": {
                "status": status, "verified_completed": completed, "failed": failed,
            }},
        }

    rows = [
        employee("a", "库存", 1, 4),
        employee("b", "库存", 8, 1),
        employee("c", "库存", 1000, 0, status="unknown"),
        employee("unrelated", "客服", 100, 0),
    ]
    assert [row["employee_id"] for row in rank_available_employees("库存", rows)] == [
        "b", "c", "a",
    ]


def test_semantic_domain_matches_bilingual_paraphrases():
    assert capability_search_score(
        "仓里还有多少货", "inventory.balance", "stock on hand"
    ) > capability_search_score(
        "仓里还有多少货", "payroll.count", "salary total"
    )
    assert capability_search_score("迟到记录", "attendance.list", "timekeeping entries") > 0
    assert capability_search_score("看看", "inventory.read", "stock on hand") == 0


def test_hybrid_search_recovers_semantic_only_paraphrase(monkeypatch):
    from app.application import capability_catalog as ranking

    rows = [
        ("fixture.alpha", "处理周转异常", ""),
        ("fixture.beta", "登记新员工", ""),
    ]
    monkeypatch.setattr(ranking, "_semantic_scores", lambda query, rows: {"fixture.alpha": 0.92})
    assert ranking.capability_search_score("解决积压", "fixture.alpha", "处理周转异常") == 0
    scores = ranking.capability_search_scores("解决积压", rows)
    assert scores["fixture.alpha"] > 0
    assert scores["fixture.beta"] == 0
    assert ranking.capability_search_scores("fixture.beta", rows)["fixture.beta"] == 1000


def test_hybrid_search_unavailable_preserves_lexical_results(monkeypatch):
    from app.application import capability_catalog as ranking

    monkeypatch.setattr(ranking, "_semantic_scores", lambda query, rows: {})
    rows = [("inventory.balance", "库存明细", ""), ("payroll.list", "薪资明细", "")]
    assert ranking.capability_search_scores("存货", rows) == {
        identity: ranking.capability_search_score("存货", identity, description, domain=domain)
        for identity, description, domain in rows
    }


def test_cached_local_embedding_never_uses_remote_or_unloaded_models(monkeypatch):
    from app.infrastructure.llm.embedding_service import EmbeddingService

    def forbidden(*args):
        raise AssertionError("must not load weights or invoke unrestricted embedding")

    for mode in ("remote", "hash", "disabled", "fastembed", "local"):
        service = EmbeddingService(mode=mode)
        monkeypatch.setattr(service, "embed", forbidden)
        monkeypatch.setattr(service, "_get_local_model", forbidden)
        monkeypatch.setattr(service, "_get_fastembed_model", forbidden)
        assert service.embed_cached_local(["内部任务"]) == []


def test_dense_recall_does_not_bypass_live_scope(monkeypatch):
    spec = tool_spec.ToolActionSpecV2(
        tool_id="fixture_alpha", action="query", description="处理周转异常",
        input_schema={"type": "object", "properties": {}},
    )
    monkeypatch.setattr(tool_spec, "build_tool_specs_v2", lambda **kwargs: {
        (spec.tool_id, spec.action): spec,
    })
    monkeypatch.setattr(
        capability_catalog, "_semantic_scores", lambda *_: {"fixture_alpha.query": 0.95}
    )
    monkeypatch.setattr(capability_catalog, "authorized_tool_specs", lambda *a, **kw: {})
    binding = SimpleNamespace(metadata={}, context={}, run=SimpleNamespace(metadata={}))
    assert list(XiaoxToolBridge.visible_actions(binding, ["解决积压"])) == []


def test_business_history_breaks_only_relevance_ties(monkeypatch):
    specs = {
        (name, "query"): tool_spec.ToolActionSpecV2(
            tool_id=name, action="query", description="库存查询",
            input_schema={"type": "object", "properties": {}},
        )
        for name in ("fixture_a", "fixture_b", "fixture_c")
    }
    monkeypatch.setattr(tool_spec, "build_tool_specs_v2", lambda **kwargs: specs)
    monkeypatch.setattr(capability_catalog, "_semantic_scores", lambda *_: {})
    monkeypatch.setattr(
        capability_catalog, "authorized_tool_specs",
        lambda context, **kwargs: kwargs["specs"],
    )
    monkeypatch.setattr(
        capability_catalog, "capability_history_rates",
        lambda context, identities: {"fixture_a.query": 0.2, "fixture_b.query": 0.9},
    )
    monkeypatch.setattr(XiaoxToolBridge, "_allowed", classmethod(lambda cls, *a, **kw: True))
    binding = SimpleNamespace(metadata={}, context={}, run=SimpleNamespace(metadata={}))
    found = list(XiaoxToolBridge.visible_actions(binding, ["库存"]))
    assert [spec.tool_id for spec in found] == ["fixture_b", "fixture_c", "fixture_a"]


def test_ready_hierarchy_projection_prioritizes_authorized_contracts(monkeypatch):
    from app.application import capability_catalog
    from app.application.agent_orchestrator import tool_spec
    from app.domain.task_lifecycle import hierarchy
    from app.infrastructure.xiaox.tools import XiaoxToolBridge

    specs = {
        (name, "query"): tool_spec.ToolActionSpecV2(
            tool_id=name, action="query", description=description,
            input_schema={"type": "object", "properties": {}},
        )
        for name, description in (
            ("fixture_inventory", "库存查询"),
            ("fixture_delivery", "客户交付记录"),
            ("fixture_denied", "无关能力"),
        )
    }
    monkeypatch.setattr(tool_spec, "build_tool_specs_v2", lambda **kwargs: specs)
    monkeypatch.setattr(capability_catalog, "_semantic_scores", lambda *_: {})
    monkeypatch.setattr(
        capability_catalog, "authorized_tool_specs",
        lambda context, **kwargs: {
            key: value for key, value in kwargs["specs"].items() if key[0] != "fixture_denied"
        },
    )
    monkeypatch.setattr(XiaoxToolBridge, "_allowed", classmethod(lambda cls, *a, **kw: True))
    monkeypatch.setattr(hierarchy, "hierarchy_snapshot", lambda *_: {
        "ready_node_ids": ["next", "denied"],
        "nodes": {
            "next": {"capability": {"tool_id": "fixture_delivery", "action": "query"}},
            "denied": {"capability": {"tool_id": "fixture_denied", "action": "query"}},
        },
    })
    binding = SimpleNamespace(
        metadata={}, context={},
        run=SimpleNamespace(message="库存", metadata={"runtime_hierarchy": {"version": 1}}),
    )
    assert [spec.tool_id for spec in XiaoxToolBridge._task_specs(binding)] == [
        "fixture_delivery", "fixture_inventory",
    ]

def test_public_exact_lookup_does_not_substitute_other_authorized_actions(monkeypatch):
    target = ("super_employee", "develop")
    other = ("employee", "context")
    specs = {
        key: tool_spec.ToolActionSpecV2(
            tool_id=key[0], action=key[1], description="研发任务",
            input_schema={"type": "object", "properties": {}},
        )
        for key in (target, other)
    }
    monkeypatch.setattr(tool_spec, "build_tool_specs_v2", lambda **kwargs: specs)
    monkeypatch.setattr(capability_catalog, "capability_history_rates", lambda *args: {})
    monkeypatch.setattr(capability_catalog, "_semantic_scores", lambda *args: {})
    permitted = {other}
    monkeypatch.setattr(
        capability_catalog, "authorized_tool_specs",
        lambda context, **kwargs: {
            key: value for key, value in kwargs["specs"].items() if key in permitted
        },
    )
    monkeypatch.setattr(XiaoxToolBridge, "_allowed", classmethod(lambda cls, *a, **kw: True))
    binding = SimpleNamespace(metadata={}, context={}, run=SimpleNamespace(metadata={}))

    def pairs(words, **kwargs):
        return [
            (spec.tool_id, spec.action)
            for spec in XiaoxToolBridge.visible_actions(binding, words, **kwargs)
        ]

    assert pairs(["super_employee.develop"], exact_lookup=True) == []
    assert pairs(["研发任务"], exact_lookup=True) == [other]
    permitted.add(target)
    assert pairs(["super_employee.develop"], exact_lookup=True) == [target]
    binding.metadata["allowed_actions"] = ["employee.context"]
    assert pairs(["super_employee.develop"], exact_lookup=True) == []
