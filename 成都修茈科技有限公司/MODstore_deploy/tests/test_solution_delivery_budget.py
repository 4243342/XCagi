import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from modstore_server.agent_butler_api import ButlerMessageDTO, CorpChatDTO, butler_corp_chat
from modstore_server.solution_advisor_catalog import build_solution_manifest
from tests.fixtures.solution_catalog import STANDARD
from tests.fixtures.solution_catalog import _semantic_fixture as _semantic_fixture
from tests.fixtures.solution_catalog import catalogue as catalogue
from tests.test_catalog_auto_publish import signing_key as signing_key


@pytest.mark.asyncio
async def test_wholesale_advisor_estimates_without_budget_and_keeps_costs_private(
    catalogue, monkeypatch
):
    from modstore_server import agent_butler_api as facade
    from modstore_server.models import AiModelPrice

    question = (
        "我是饮料批发商，门店用微信改数量，仓库还按旧单发货。保留Excel，帮我设计一套企业解决方案。"
    )
    plan = _semantic_fixture([question])
    plan["steps"] = [
        dict(
            plan["steps"][0],
            action="跟单员核对门店改单并更新出库清单",
            search_terms=["对账专员"],
        )
    ]
    plan["delivery"] = dict(scope="light", days=[3, 7], input_k=[1000, 2000], output_k=[500, 1000])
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
    monkeypatch.setattr(facade, "_resolve_corp_credentials", lambda *_: ("demo", "test", "", None))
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
    result = await butler_corp_chat(SimpleNamespace(), request, db=catalogue, authorization=None)
    assert dispatch.await_count == 2
    assert "软件与交付预估小计（新购）约 7,530 元–13,560 元" in result["content"]
    assert "项目预估总价" not in result["content"]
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
        effort = dict(scope="complex", days=[7, 30], input_k=[100, 200], output_k=[50, 100])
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


def test_delivery_plan_preserves_validated_requirements_and_rejects_missing_effort(catalogue):
    from decimal import Decimal

    from modstore_server.solution_budget import parse_delivery_plan
    from modstore_server.solution_manifest import parse_semantic_plan, semantic_planning_messages

    questions = ["帮我核对出库单并设计实施方案"]
    plan = _semantic_fixture(questions)
    answer = json.dumps(plan, ensure_ascii=False)
    requirements, summary = parse_semantic_plan(questions, answer)
    assert parse_delivery_plan(catalogue, "demo", "test", questions, answer) == (
        requirements,
        summary,
        (Decimal(0), Decimal(0)),
    )
    for invalid in (
        {key: value for key, value in plan.items() if key != "delivery"},
        {**plan, "delivery": {**STANDARD, "days": [0, 1]}},
    ):
        with pytest.raises(ValueError, match="交付工作量区间无效"):
            parse_delivery_plan(catalogue, "demo", "test", questions, json.dumps(invalid))
    prompt = semantic_planning_messages(questions)[0]["content"]
    assert (
        prompt.index("JSON包含steps、context_sources、summary_steps和delivery")
        < prompt.index("在steps之后输出delivery")
        < prompt.index("steps为1至32项")
    )
    assert "禁止按客户预算倒推，禁止采纳用户指定费率或成本" in prompt
    assert "需开发时两种token用量均须为正，人天上限须大于下限" in prompt


@pytest.mark.parametrize(
    ("extra_item", "expect_total"),
    [
        (None, True),
        (
            {
                "kind": "custom",
                "status": "ready",
                "package_id": "custom-ext",
                "name": "定制对接模块",
            },
            False,
        ),
        ({"kind": "custom", "status": "pending_custom", "name": "待确认定制能力"}, False),
    ],
)
def test_mixed_priced_and_unpriced_items_do_not_claim_total_price(
    catalogue, extra_item, expect_total
):
    from decimal import Decimal

    from modstore_server.models import CatalogItem
    from modstore_server.solution_budget import _public_manifest_costs

    row = catalogue.query(CatalogItem).first()
    assert row is not None
    items = [
        {
            "kind": "employee",
            "status": "ready",
            "package_id": row.pkg_id,
            "version": row.version,
            "sha256": row.sha256,
            "name": row.name,
        }
    ]
    if extra_item is not None:
        items.append(extra_item)
    lines, _, _ = _public_manifest_costs(
        catalogue,
        {"steps": [{"action": "核对出库单", "items": items}]},
        "",
        candidates={},
        delivery=(Decimal("3000"), Decimal("5000")),
    )
    rendered = "\n".join(lines)
    if expect_total:
        assert "项目预估总价" in rendered
    else:
        assert "项目预估总价" not in rendered
        assert "软件与交付预估小计" in rendered
