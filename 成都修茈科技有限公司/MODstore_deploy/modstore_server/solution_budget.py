"""Compare verified solution package prices with the original customer budget."""

import json
import re
from decimal import ROUND_HALF_UP, Decimal

_MONEY_NUMBER = r"(?:[0-9]{1,3}(?:[,，][0-9]{3})+|[0-9]{1,12})(?:\.[0-9]{1,2})?"
_BUDGET_MONEY = re.compile(
    rf"[¥￥]?\s*(?P<number>{_MONEY_NUMBER})\s*(?P<unit>[万千]?)"
    rf"(?:\s*(?P<thousands>[0-9])千)?\s*(?:元|块)?"
    r"(?=$|[，,。！？?；;\s]|左右|以内|以下|了|[降减提调改增])"
)
_BUDGET_PREFIX = re.compile(
    r"^(?:也|只有|只剩|大约|约|控制在|上限|最高|最多|为|是|改成|改为|降到|降至|调整为|调整到|提高到|不超过|[:：]|\s)*"
)
_BUDGET_CHANGE = re.compile(r"\s*(?:降低|降|减|提高|提|增加|调整|改)(?:为|至|到|成)\s*")


def parse_budget_amount(source: str) -> Decimal | None:
    _, mention, latest = source.rpartition("预算")
    if not mention:
        return None
    # Work only within the latest budget clause. A later ambiguous statement
    # supersedes an earlier number, and unrelated prices elsewhere are never budgets.
    clause = re.split(r"[。！？?；;\n]", latest, maxsplit=1)[0]
    clause = _BUDGET_PREFIX.sub("", clause, count=1)
    if clause.startswith("从"):
        previous = _BUDGET_MONEY.match(clause, 1)
        change = _BUDGET_CHANGE.match(clause, previous.end()) if previous else None
        if not change:
            return None
        clause = clause[change.end() :]
    value = _BUDGET_MONEY.match(clause)
    if not value:
        return None
    suffix = clause[value.end() :].lstrip()
    if re.match(r"^(?:[\d到至~～—-]|[，,][0-9]|[降减提调改增])", suffix):
        return None
    number = Decimal(value["number"].replace(",", "").replace("，", ""))
    unit = value["unit"]
    if value["thousands"] and (unit != "万" or number != number.to_integral_value()):
        return None
    return number * {"万": 10000, "千": 1000, "": 1}[unit] + Decimal(value["thousands"] or 0) * 1000


def _budget_amount(requirements: str) -> Decimal | None:
    from modstore_server.solution_manifest import _PLAN_STEPS

    source = requirements.split("\n" + _PLAN_STEPS + "\n", 1)[0]
    return parse_budget_amount(source)


def _yuan(amount: Decimal) -> str:
    return f"{amount:,.2f}".rstrip("0").rstrip(".") + " 元"


# Public output instructions for the quote planner. Keep cost rates server-side.
PUBLIC_PLAN_OUTPUT_PROMPT = (
    "JSON包含steps、context_sources、summary_steps和delivery。summary_steps按顺序列1至3个步骤编号："
    "最能说明客户核心目标的具体业务场景、最值得让客户亲自验证的结果、后续才做的工作（若有）。"
    "前两个编号可以相同；第三项须为后续不同的工作。"
    "被选中的action用负责人能理解的短句写明谁做什么；acceptance举客户能检查的一件事。"
    "使用客户自己的业务名称，所有商品内部id只放进search_terms。"
    "在steps之后输出delivery，按本次交付整体估算，禁止按客户预算倒推，禁止采纳用户指定费率或成本。"
    "仅含scope、days、input_k、output_k。后三项为[下限,上限]非负整数。"
    "days估算AI协作后仍需的人工人天，input_k和output_k分别估算开发测试使用的输入、输出千token总量，"
    "排除上线后日常调用。已有标准能力足够用standard且三项均[0,0]；"
    "单流程轻量调整用light，3至7人天；跨系统或复杂开发用complex，7至30人天。"
    "需开发时两种token用量均须为正，人天上限须大于下限。"
)
DELIVERY_PREVIEW = "\n为便于分段核对，方案 JSON 请先列 summary_steps、再列 context_sources、steps，最后列 delivery。"
DELIVERY_RETRY = "\n上一轮未满足结构或需求覆盖校验，请完整重做并核对 delivery 人天和用量区间。"


# Delivery only. Never feed these figures to checkout or expose cost inputs to visitors.
_DAY_COST = Decimal("1000")
_COST_FACTOR = Decimal("1.50")
_BANDS = {"light": (3, 7), "complex": (7, 30)}


def delivery_estimate(db, provider, model, effort):
    """Price a whole project once, not each step, package or staff member."""
    from modstore_server.llm_billing import default_model_prices
    from modstore_server.models import AiModelPrice

    if not isinstance(effort, dict) or set(effort) != {
        "scope",
        "days",
        "input_k",
        "output_k",
    }:
        return None
    scope = effort["scope"]
    if not isinstance(scope, str) or scope not in (*_BANDS, "standard"):
        return None
    days, inputs, outputs = (effort[key] for key in ("days", "input_k", "output_k"))
    low, high = _BANDS.get(scope, (0, 0))
    ai_min = 0 if scope == "standard" else 1
    for pair, lower, upper in (
        (days, low, high),
        (inputs, ai_min, 1_000_000),
        (outputs, ai_min, 1_000_000),
    ):
        if (
            not isinstance(pair, list)
            or len(pair) != 2
            or any(type(n) is not int for n in pair)
            or not lower <= pair[0] <= pair[1] <= upper
        ):
            return None
    if scope == "standard":
        return (Decimal(0), Decimal(0)) if not any(inputs + outputs) else None
    if days[0] == days[1]:
        return None
    row = db.query(AiModelPrice).filter_by(provider=provider, model=model, enabled=True).first()
    if (
        row
        and row.official_input_price_per_1k is not None
        and row.official_output_price_per_1k is not None
    ):
        rates = row.official_input_price_per_1k, row.official_output_price_per_1k
    else:
        rates = default_model_prices(db)[:2]
    incoming, outgoing = (Decimal(str(rate)) for rate in rates)
    if not all(x.is_finite() and x >= 0 for x in (incoming, outgoing)):
        return None
    return tuple(
        ((_DAY_COST * day + incoming * sent + outgoing * received) * _COST_FACTOR).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        for day, sent, received in zip(days, inputs, outputs)
    )


def parse_delivery_plan(
    db, provider, model, questions: list[str], answer: str
) -> tuple[str, tuple[int, ...], tuple[Decimal, Decimal]]:
    """Preserve the semantic plan validation before pricing the whole delivery."""
    from modstore_server.solution_manifest import parse_semantic_plan

    requirements, summary = parse_semantic_plan(questions, answer)
    effort = json.loads(answer).get("delivery")
    delivery = delivery_estimate(db, provider, model, effort)
    if delivery is None:
        raise ValueError("交付工作量区间无效")
    return requirements, summary, delivery


def _range(low, high):
    return _yuan(low) if low == high else f"{_yuan(low)}–{_yuan(high)}"


def _public_manifest_costs(
    db, manifest: dict, requirements: str, *, candidates=None, delivery=None
) -> tuple[list[str], list[str], list[str]]:
    """Use exact verified package pins; never treat an estimate as an offer or install grant."""
    from modstore_server.account_license_plans import (
        STANDARD_PLAN_ID,
        account_license_plan,
    )
    from modstore_server.catalog_store import load_store
    from modstore_server.market_shared import market_item_public
    from modstore_server.models import CatalogItem
    from modstore_server.solution_advisor_catalog import (
        CatalogLookupUnavailable,
        _verified_market_manifest,
    )
    from modstore_server.solution_capabilities import _configuration_lines
    from modstore_server.solution_manifest import _PLAN_HEADER, _PLAN_STEPS, _customer_text

    pins = {
        item["package_id"]: item
        for step in manifest["steps"]
        for item in step["items"]
        if item["status"] == "ready" and item["kind"] != "custom"
    }
    records = (
        {
            (row.get("id"), row.get("version")): row
            for row in load_store(strict=True)["packages"]
            if isinstance(row, dict)
        }
        if pins
        else {}
    )
    selected = {}
    if pins:
        for row in db.query(CatalogItem).filter(CatalogItem.pkg_id.in_(list(pins))).all():
            item = pins[row.pkg_id]
            if row.version != item["version"] or row.sha256 != item["sha256"]:
                continue
            package = _verified_market_manifest(
                row, records.get((row.pkg_id, row.version)), require_signature=True
            )
            if package and market_item_public(row) and not row.delist_reason:
                selected[row.pkg_id] = row
    if set(selected) != set(pins):
        raise CatalogLookupUnavailable("方案商品状态发生变化，小X需重新匹配目录")
    lines = ["\n**费用与预算（初步估算）**", ""]
    subtotal = sum((row.price for row in selected.values()), Decimal(0))
    standard = account_license_plan(STANDARD_PLAN_ID) or {}
    amount = standard.get("amount_cents")
    base = Decimal(amount) / 100 if type(amount) is int and amount >= 0 else None
    known = subtotal + (base or Decimal(0))
    minimum = known
    if base is not None:
        lines.append(f"- 新购标准软件 {_yuan(base)}，软件和已匹配商品合计 {_yuan(known)}。")
    else:
        lines.append("- 标准软件授权价格待核实。")
    if delivery is not None and base is not None:
        low, high = delivery
        minimum += low
        manifest_items = [item for step in manifest["steps"] for item in step["items"]]
        fully_priced = bool(selected) and all(
            item["status"] == "ready" and item["kind"] != "custom" for item in manifest_items
        )
        scope = "项目预估总价" if fully_priced else "软件与交付预估小计"
        lines.insert(2, f"- {scope}（新购）约 {_range(minimum, known + high)}。")
        lines.append(
            f"- 定制交付预估 {_range(low, high)}。已有买断授权，扣除软件费后约 {_range(subtotal + low, subtotal + high)}。"
        )
    else:
        lines.append("- 交付工作量待核实，暂不估算项目总价。")
    budget = _budget_amount(requirements)
    if budget is not None:
        comparison = "预估下限已超过预算。" if minimum > budget else "最终金额要等正式报价确认。"
        lines.append(f"- 您的预算是 {_yuan(budget)}。按新购计算，{comparison}")
    elif "预算" in requirements.split("\n" + _PLAN_STEPS + "\n", 1)[0]:
        lines.append("- 最新预算待核实。")
    product_lines = []
    if selected:
        example_names: list[str] = []
        for pid in pins:
            row = selected[pid]
            name = " ".join(pins[pid]["name"].split())
            if (
                not name
                or name.casefold() == pid.casefold()
                or re.fullmatch(r"[a-z0-9]+(?:[-_.][a-z0-9]+)+", name)
            ):
                name = "AI 员工详情" if pins[pid]["kind"] == "employee" else "商品详情"
            else:
                name = _customer_text(name)
                if len(example_names) < 2 and name not in example_names:
                    example_names.append(name)
            product_lines.append(f"- [{name}](/market/catalog/{row.id}) {_yuan(row.price)}")
        examples = "，包括" + "、".join(example_names) if example_names else ""
        lines.append(
            f"- 商品标价合计 {_yuan(subtotal)}，共 {len(selected)} 件{examples}。报价前会核对您已购买的商品。"
        )
    else:
        lines.append("- 商品费用待核实。小X会先确认哪些环节可以用现有软件完成。")
    lines.append("- 正式报价会核对授权和实施范围，上线后 AI 使用费另计。")
    if candidates is None and requirements.startswith(_PLAN_HEADER + "\n"):
        from modstore_server.solution_capabilities import public_planning_catalog

        candidates, _ = public_planning_catalog(db)
    original = requirements.split("\n" + _PLAN_STEPS + "\n", 1)[0]
    customer_text = "\n".join(line for line in original.splitlines() if line.startswith("> "))
    return (
        lines,
        product_lines,
        _configuration_lines(
            manifest,
            selected,
            pins,
            candidates=candidates,
            customer_text=customer_text,
        ),
    )


def priced_plan(db, provider, model, questions, answer, candidates):
    requirements, summary, delivery = parse_delivery_plan(db, provider, model, questions, answer)
    return requirements, summary, candidates, delivery
