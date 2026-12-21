"""Read purchasable employee and Mod listings for the official solutions advisor."""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Any, Callable

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from modstore_server.account_license_plans import (
    STANDARD_PLAN_ID,
    account_license_plan,
    public_personal_experience_summary,
    public_site_demo_summary,
    public_software_checkout_blocks,
    public_software_price_summary,
)
from modstore_server.catalog_publication_policy import is_private_package, require_public_manifest
from modstore_server.catalog_store import (
    load_store,
    market_archive_path,
    read_package_manifest_from_zip,
)
from modstore_server.duty_roster import all_planned_employee_ids
from modstore_server.host_foundation_pack import INFRASTRUCTURE_PKG_IDS
from modstore_server.market_catalog_api import _market_catalog_visibility_filters
from modstore_server.models import CatalogItem
from modstore_server.operational_errors import RECOVERABLE_ERRORS

_PRICE_QUESTION = re.compile(
    r"多少[钱元]|价格|报价|收费|费用|定价|售价|免费|单价|标价|price|pricing", re.I
)
_FILLER = re.compile(
    r"请问|请帮我|帮我|这个|那个|这款|那款|它的|它们|分别|是什么|多少钱|价格|报价|收费|费用|定价|售价|免费|单价|标价|推荐|适合|企业|公司|想要|我想|需要|有没有|可以|员工|模块|方案|工具|小X|price|pricing",
    re.I,
)
_TERMS = re.compile(r"[a-z0-9][a-z0-9._-]{1,127}|[\u3400-\u9fff]{2,}", re.I)


def wants_catalog_price(question: str) -> bool:
    return _PRICE_QUESTION.search(question) is not None


def _terms(question: str) -> list[str]:
    words = []
    for word in _TERMS.findall(_FILLER.sub(" ", question[:500]).lower()):
        if word.isascii():
            words.append(word)
        else:
            words.extend(word[i : i + 2] for i in range(len(word) - 1))
    return list(dict.fromkeys(words))[:20]


class CatalogLookupUnavailable(RuntimeError):
    """A failed catalog read must not be presented as a successful empty result."""


def _matching_catalog_rows(db, terms, fields):
    return db.query(CatalogItem).filter(
        *_market_catalog_visibility_filters(),
        CatalogItem.artifact.in_(("mod", "employee_pack", "bundle")),
        (CatalogItem.delist_reason == "") | CatalogItem.delist_reason.is_(None),
        ~func.lower(CatalogItem.pkg_id).in_(
            all_planned_employee_ids() | set(INFRASTRUCTURE_PKG_IDS)
        ),
        ~func.lower(CatalogItem.pkg_id).like("xcagi-%-bridge"),
        or_(
            *(
                func.lower(field).contains(term, autoescape=True)
                for term in terms
                for field in fields
            )
        ),
    )


def _verified_market_manifest(item, package, *, require_signature=False):
    if (
        not package
        or is_private_package(package)
        or package.get("market_visible") is False
        or package.get("release_channel", "stable") != "stable"
        or package.get("sha256") != item.sha256
        or str(item.version).startswith("draft-")
        or item.price is None
        or not item.price.is_finite()
        or item.price < 0
    ):
        return None
    path = market_archive_path(item.stored_filename, item.sha256)
    manifest = read_package_manifest_from_zip(path) if path else None
    if (
        not manifest
        or is_private_package(manifest)
        or manifest.get("id") != item.pkg_id
        or manifest.get("version") != item.version
    ):
        return None
    if require_signature:
        from modstore_server.customer_delivery_package import verify_delivery_package

        if package.get("stored_filename") != item.stored_filename:
            return None
        try:
            require_public_manifest(manifest)
            signed = verify_delivery_package(path.read_bytes())
        except ValueError:
            return None
        if signed.get("manifest") != manifest or signed.get("package_sha256") != item.sha256:
            return None
    return manifest


def build_solution_manifest(
    db: Session, requirements: str, *, owner_id: int | None = None, candidates=None
) -> dict:
    from modstore_server.solution_manifest import build_manifest

    return build_manifest(db, requirements, owner_id=owner_id, candidates=candidates)


def advisor_catalog_items(db: Session | None, conversation: list[str]) -> list[dict[str, str]]:
    if not conversation:
        return []
    question = conversation[-1]
    terms = _terms(question)
    if not terms and len(conversation) > 1:
        question = conversation[-2]
        terms = _terms(question)
    if not terms:
        return []
    if db is None:
        raise CatalogLookupUnavailable("公开市场目录暂不可用")
    try:
        query = _matching_catalog_rows(db, terms, (CatalogItem.pkg_id, CatalogItem.name))
        candidates = query.order_by(CatalogItem.rank_score.desc(), CatalogItem.id).limit(48).all()

        if not candidates:
            return []

        def relevance(item):
            title, pid = item.name.lower(), item.pkg_id.lower()
            return (
                pid in question.lower() or title in question.lower(),
                sum(term in title or term in pid for term in terms),
            )

        packages = {
            (row.get("id"), row.get("version")): row
            for row in load_store(strict=True)["packages"]
            if isinstance(row, dict)
        }
        result = []
        for item in sorted(candidates, key=relevance, reverse=True)[:12]:
            package = packages.get((item.pkg_id, item.version))
            if _verified_market_manifest(item, package) is None:
                continue
            result.append(
                {
                    "name": item.name[:128],
                    "pkg_id": item.pkg_id,
                    "version": item.version,
                    "price_cny": format(item.price, ".2f"),
                    "url": f"/market/catalog/{item.id}",
                }
            )
            if len(result) == 3:
                break
        return result
    except RECOVERABLE_ERRORS as exc:
        raise CatalogLookupUnavailable("公开市场目录暂不可用") from exc


def catalog_quote(items: list[dict[str, Any]]) -> str:
    if not items:
        return "暂未在当前公开市场目录核实到匹配的可用商品。请补充员工、模块或业务环节的名称；具体价格和企业项目报价待确认。"
    lines = ["已核实的公开市场单品标价（人民币）："]
    for item in items:
        lines.append(
            f"{item['name']}（{item['pkg_id']}，v{item['version']}）：¥{item['price_cny']}，{item['url']}"
        )
    lines.append("企业项目实施范围、服务费用和最终报价须由生态伙伴评估，并由双方确认。")
    return "\n".join(lines)


# Standard software is sold separately from employee/Mod listings. Price-only
# follow-ups inherit their subject from the preceding customer question.
_SOFTWARE_SUBJECT = re.compile(
    r"买断|定制|本地部署|私有化部署|软件|宿主|标准功能|两档(?:价格|权益)|两种套餐|"
    r"XCAGI(?![^，。？?]{0,8}(?:员工|Mod|插件|模块))|(?:¥|￥)?\s*(?:999|3[,，]?000)\s*(?:起|档|买断|定制)|AI\s*(?:用量|费用|怎么收费)",
    re.I,
)
_PRICE_FOLLOWUP = re.compile(
    r"(?:那|它|这个|这款|请问|请问一下)?(?:怎么收费|多少钱|价格呢|费用呢|有哪些权益|包含什么)[？?呢啊。！!\s]*",
    re.I,
)
_SERVICE_CONTEXT = re.compile(r"试跑|试用|体验|演示|售后|保障|退款")
# Remove vendor claims only. Currency, prices and SKU/field names also occur in
# customer examples and reconciliation tables, where they are operational data.
_PLAN_CLAIM = re.compile(
    r"买断|定制(?:费用|收费|起价|起步|报价|价格|权益)|(?:套餐|两档|两种方案).{0,18}(?:价|权益|确认|核实)|"
    r"(?:软件|标准版|AI).{0,8}(?:权益|永久|按量|另计|续费|续租费|余额|价格|收费)|"
    r"(?:下面|以下|下列).{0,16}(?:官方(?:购买|付款|支付|下单|开通)?(?:入口|链接|页面)|(?:购买|付款|支付|下单|开通)(?:入口|链接|页面))|"
    r"(?:\d+\s*天\s*(?:全功能)?体验(?:版)?|企业体验(?:版)?).{0,16}(?:[¥￥]\s*\d|\d+\s*元)|"
    r"购买\s*(?:\d+\s*天\s*)?企业体验版?|/market/account-plans\b|"
    r"(?:权益|官网(?:价格|定价)|软件(?:目录|条款)).{0,30}(?:确认|核实|收录)|"
    r"(?:员工|Mod|插件|模块).{0,12}(?:标价|售价|报价).{0,10}(?:[¥￥]|\d+\s*元)|/pricing\.html",
    re.I,
)
_PRICE_HEADING = re.compile(
    r"^\s*#{1,6}\s*(?:\d+[.、]\s*)?(?:官网)?(?:价格|报价|收费|定价|软件权益|购买权益)(?:边界|说明|与权益|及权益)?\s*$"
)
_PRICE_ONLY = re.compile(
    r"^\s*[-*| ]*(?:[¥￥]\s*[\d,，.]+|[\d,，.]+\s*元)(?:\s*(?:起|每月|一次性|待确认))?\s*[。| ]*$"
)
_DENIAL_ONLY = re.compile(
    r"^\W*(?:以上|上述|这些|目前|官方|暂时|尚)?(?:未确认|未核实|待确认|待核实|无法确认|无法核实)[。！ ]*$"
)
_SERVICE_CLAIM = re.compile(
    r"(?:点这|点此|点击|就能开通|现在(?:就)?可以|已经?(?:开通|开放|上线|安排)|随时(?:可|能)|立即(?:开通|体验|访问)|"
    r"这里(?:是|有)|(?:直接|免费)(?:进入|开通|访问|使用)).{0,28}(?:试跑|演示|试用环境|试用账号|录像)|"
    r"(?:试跑环境|演示环境|演示入口|演示链接|无剪辑(?:演示|录像)|试用账号).{0,24}(?:可直接|已(?:开通|上线|开放)|"
    r"随时可用|免费开放|立即访问|https?://|]\()|"
    r"(?:人工支持|售后|退款|响应).{0,22}(?:保证|承诺|无条件|[0-9一二两三四五六七八九十]+\s*(?:分钟|小时|个?工作日|天内))|"
    r"(?:https?://|]\(/)\S*(?:sandbox|playground|/demo|/trial)(?:\b|[/#?])",
    re.I,
)
_HEADING = re.compile(r"^\s*#{1,6}\s+")


# Only explicit customer budget amounts and recognizable business needs are
# used for this preliminary, non-installable calculation.
_BUDGET_AMOUNT = r"(?:\d{1,3}(?:[,，]\d{3})+|\d{1,9})(?:\.\d{1,2})?"
_BUSINESS_BUDGET = re.compile(
    rf"(?:预算\s*(?:约|大概|为|是|上限)?\s*[:：]?\s*[¥￥]?\s*(?P<after>{_BUDGET_AMOUNT})"
    rf"(?![\d.]|[,，]\d)\s*(?P<after_unit>元|人民币)?"
    rf"|(?<![\d.])(?<![\d.,，][,，])[¥￥]?\s*(?P<before>{_BUDGET_AMOUNT})"
    rf"\s*(?:元|人民币)?\s*(?:的)?预算)"
)
_BUDGET_RANGE = re.compile(
    r"\d\s*(?:元|人民币)?\s*(?:[-‐‑‒–—―−－~～至到/]|或者?)" r"\s*(?:大约|大概|约)?\s*[¥￥]?\s*\d"
)
_BUDGET_DELIMITERS = "，,。.;；:：!?！？、()（）[]【】"
_BUSINESS_WORK = (
    (
        r"五金|批发|贸易|商贸",
        "商品、订单与出货管理：先整理商品编码、客户和出货单字段，再核对订单与实际出货。",
    ),
    (
        r"库存|进销存|盘点|仓库|五金|批发",
        "库存：按商品编码核对期初、入库、出库和结存，先用脱敏样表验证差异。",
    ),
    (r"考勤|打卡|排班", "考勤：先核对人员、班次和异常记录，再确认现有考勤数据是否需要单独对接。"),
    (
        r"对账|应收|回款|算账",
        "对账：按订单号核对应收和实收，输出差额与异常清单；规则和数据来源需确认。",
    ),
    (
        r"Excel|表格|单据|出货单",
        "表格：保留现有模板与原始记录，先验证导入字段和输出格式，不直接覆盖业务数据。",
    ),
)


def _business_budget_context(question: str) -> tuple[Decimal, list[str]] | None:
    ranges = tuple(_BUDGET_RANGE.finditer(question))
    amounts: set[Decimal] = set()
    for match in _BUSINESS_BUDGET.finditer(question):
        start, end = match.span("after" if match.group("after") is not None else "before")
        if any(start < item.end() and item.start() < end for item in ranges):
            return None
        if match.group("after") is not None:
            tail = question[match.end() :].lstrip()
            # A numeric prefix of an unsupported unit or currency is not a yuan amount.
            if not match.group("after_unit") and tail and tail[0] not in _BUDGET_DELIMITERS:
                return None
        else:
            prefix = question[: match.start()].rstrip()
            # Accept a known business phrase boundary, but not a preceding sign or currency.
            if prefix and (
                (
                    prefix[-1] not in _BUDGET_DELIMITERS
                    and not any(
                        re.search(rf"(?:{pattern})$", prefix, re.I) for pattern, _ in _BUSINESS_WORK
                    )
                )
                or re.search(r"[\d.][,，.]$", prefix)
            ):
                return None
        amounts.add(
            Decimal(
                (match.group("after") or match.group("before")).replace(",", "").replace("，", "")
            )
        )
    work = [advice for pattern, advice in _BUSINESS_WORK if re.search(pattern, question, re.I)]
    if len(amounts) != 1 or not work:
        return None
    budget = next(iter(amounts))
    return (budget, work) if budget > 0 else None


def has_business_budget_context(question: str) -> bool:
    return _business_budget_context(question) is not None


def _business_budget_advice(question: str) -> str:
    context = _business_budget_context(question)
    if context is None:
        return ""
    budget, work = context

    def money(value: Decimal) -> str:
        return format(value, ",.2f").rstrip("0").rstrip(".")

    team = re.search(r"(?<!\d)(\d{1,4})\s*(?:名|个)?(?:人|员工)", question)
    team_note = f"按您提到的 {int(team.group(1))} 人团队，" if team else ""
    lines = [
        "### 先按您的业务做初步配置",
        f"{team_note}如果 {money(budget)} 元是首期总预算，建议先验证最耗时的业务，再决定是否购买额外模块或定制。",
        *[f"- {item}" for item in work],
    ]
    plan = account_license_plan(STANDARD_PLAN_ID) or {}
    amount = plan.get("amount_cents")
    if type(amount) is int and amount > 0:
        license_cost = Decimal(amount) / 100
        remaining = budget - license_cost
        if remaining >= 0:
            lines.append(
                f"**预算核算**：{money(budget)} − {money(license_cost)}（标准软件买断）"
                f" = {money(remaining)} 元，余款用于待确认的模块、定制及 AI 用量。"
            )
            lines.append("请描述具体流程，生成方案后按实际工作量估算交付费用。")
        else:
            lines.append(
                f"按当前标准软件买断金额，首期预算还差 {money(-remaining)} 元；"
                "可以先了解企业体验，不建议在范围和总价未确认前承诺完整实施。"
            )
    lines.append(
        "以上是依据已提供需求和官方收费事实的初步估算，不是已核实的安装方案或正式报价。"
        "可先提供脱敏样表及希望得到的结果，核对模块可用性、费用和验收范围；无需重述本轮需求。"
    )
    return "\n\n".join(lines)


def asks_software_terms(recent: list[str]) -> bool:
    if not recent:
        return False
    question = recent[-1].strip()
    if has_business_budget_context(question):
        return True
    if _SOFTWARE_SUBJECT.search(question):
        return bool(
            wants_catalog_price(question)
            or re.search(
                r"买断|多少钱|收费|权益|套餐|起价|总价|包含什么|包含哪些|999|3[,，]?000", question
            )
        )
    return bool(
        len(recent) > 1
        and _PRICE_FOLLOWUP.fullmatch(question)
        and _SOFTWARE_SUBJECT.search(recent[-2])
    )


# Only explicit public entry-point requests bypass model reasoning. Questions
# about real execution, uncut evidence, support or a business workflow do not.
_PUBLIC_ENTRY_REQUEST = re.compile(
    r"(?:请问|官网|首页|xcagi|产品|个人版|个人|软件|[¥￥]?0元?|免费体验|免费版|免费|"
    r"播放演示|演示视频|演示|视频|在哪里|在哪|怎么|如何|能否|能不能|可以|是否|有没有|有|"
    r"看|观看|播放|打开|进入|注册|申请|使用|体验|和|与|及|以及|的|吗|呢|入口|链接|"
    r"是什么|需要|填表|先|直接|就|是|要|给我|提供)+",
    re.I,
)


_CHECKOUT_FOLLOWUP = re.compile(
    r"(?:(?:那|那么|请问|现在|我|我们|我现在|我们现在)?(?:可以|能否|能不能|是否|想|想要|要)?"
    r"(?:直接)?(?:购买|付款|支付|下单|开通)(?:吗|么|呢)?"
    r"|(?:那|那么|请问|现在)?(?:怎么|如何|在哪|在哪里|哪里|哪儿)(?:直接)?(?:购买|付款|支付|下单|开通)"
    r"|(?:那|那么|请问)?(?:请|可以|能否|能不能)?(?:直接)?(?:给我|发我|发给我|提供)"
    r"(?:两个|两条|这两个|这两条|对应的)?(?:官方的|官方)?(?:购买|付款|支付|下单|开通)(?:入口|链接)(?:吗|么|呢)?"
    r")(?:(?:不需要|不用|无需|不必|是否需要|需要|要不要)(?:先)?(?:提交|填写|填)(?:企业|业务)?需求表(?:吗|么|呢)?)?"
)


def _previous_software_options(previous_answer: str) -> bool:
    # Conversation text supplies only intent context, never prices or destinations.
    return (
        "saas-trial-30" in previous_answer and "saas-permanent-standard" in previous_answer
    ) or (
        "体验" in previous_answer
        and "买断" in previous_answer
        and bool(re.search(r"(?<!\d)99(?!\d)", previous_answer))
        and bool(re.search(r"(?<!\d)3[,，]?000(?!\d)", previous_answer))
    )


def direct_software_answer(question: str, *, previous_answer: str = "") -> str:
    """Handle the site's pricing controls and short, explicit plan questions offline."""
    question = re.sub(r"[\s？?。！!、，,]+", "", question).casefold()
    question = re.sub(
        r"(?:能否|能不能)(?=(?:直接)?(?:给我?|提供|发我?|发给我)"
        r"(?:[¥￥\d]|元|软件|买断|体验版?|企业|付款|支付|下单|购买|开通|的|一个|一条)*(?:链接|入口))",
        "",
        question,
    )
    if _CHECKOUT_FOLLOWUP.fullmatch(question) and _previous_software_options(previous_answer):
        return public_software_price_summary(for_checkout=True)
    # A checkout request takes precedence over revising an earlier proposal.
    # Keep product selection, operational questions and payment support in consultation.
    if (
        re.search(
            r"买断|体验版|企业体验|30天体验|[¥￥]99|99元|[¥￥]?3000元?|xcagi|标准(?:软件|版)",
            question,
        )
        and re.search(
            r"付款|支付|下单|开通|购买|(?:要|想|就|直接|现在|马上|立即)买|怎么买|哪里买|哪儿买",
            question,
        )
        and not re.search(
            r"mod|模块|插件|员工|会员|定制|发票|充值|续费|续期|退款|退货|取消订单|扣款|失败|报错|付不了|无法支付|打不开|"
            r"(?:已|已经|刚刚|之前).{0,8}(?:付|支付|买|购|开通)|(?:买|购买|付|支付)(?:了|过)|不生效|未生效|没开通|未开通|不能用|无法登录|未激活|没激活|"
            r"(?:不想|不要|不打算|不需要|暂不|先不|不再|还不|不)(?:现在|马上|立即|再|继续|先|就|要|去|直接){0,3}(?:买|购买|开通|付款|支付)|"
            r"对账|考勤|出货单|库存|演示|试跑|支持|能做|可以做|能否|能不能",
            question,
        )
    ):
        return public_software_price_summary(for_checkout=True)
    if len(question) <= 80 and _PUBLIC_ENTRY_REQUEST.fullmatch(question):
        public_entries = []
        if re.search(r"免费体验|免费版|个人免费|[¥￥]0|0元", question):
            public_entries.append(public_personal_experience_summary())
        if re.search(r"演示|视频", question):
            public_entries.append(public_site_demo_summary())
        if public_entries:
            return "\n\n".join(public_entries)
    if question == "了解本地部署和收费":
        return (
            "XCAGI 桌面端部署在客户自己的电脑上。先按系统选择[桌面端安装包](/download)，"
            "企业网络、数据源对接与现场实施范围按项目确认。\n\n" + public_software_price_summary()
        )
    if re.fullmatch(
        r"(?:请问)?(?:咨询产品价格|xcagi(?:标准软件|软件买断)?(?:多少钱|怎么收费|的?价格(?:是多少)?))",
        question,
    ):
        return public_software_price_summary()
    if (
        len(question) < 100
        and re.search(r"买断|定制|软件|标准版|xcagi", question)
        and not re.sub(
            r"(?:[¥￥\d]+|xcagi|人民币|元起?|起步价|起|标准版|标准|软件|定制|买断|永久|业务|价格|"
            r"具体|各自|分别|两档|套餐|权益|服务|的|跟|与|和|或|以及|请问|有|哪些|什么|包含|包括|"
            r"多少|钱|收费|怎么|是|区别|差别|不同)",
            "",
            question,
        )
    ):
        return public_software_price_summary()
    return ""


def needs_consultation(recent: list[str]) -> bool:
    return bool(
        recent
        and (
            asks_software_terms(recent)
            or _SOFTWARE_SUBJECT.search(recent[-1])
            or _SERVICE_CONTEXT.search(recent[-1])
        )
    )


def market_price_clause(question: str) -> str:
    for clause in re.split(r"[？?。；;，]", question):
        if re.search(
            r"(?<![a-z0-9_])mod(?![a-z0-9_])|mod(?:包|插件)|AI\s*员工|数字员工|员工包|插件|模块",
            clause,
            re.I,
        ) and wants_catalog_price(clause):
            return clause
    return ""


# Re-render only existing official checkout destinations. Model labels, prices
# and neighboring promises never supply any part of the authoritative section.
_CHECKOUT_LINK = re.compile(
    r"\]\((?:https://xiu-ci\.com)?/market/account-plans\?plan="
    r"(saas-trial-30|saas-permanent-standard)(?:&source=official-site)?\)"
)


def _verified_checkout_blocks(model_text: str) -> dict[str, str]:
    return public_software_checkout_blocks() if _CHECKOUT_LINK.search(model_text) else {}


def public_business_advice(model_text: str, question: str) -> str:
    """Keep operational instructions and examples independently of vendor claims."""
    check_services = bool(_SERVICE_CONTEXT.search(question))
    checkout_blocks = _verified_checkout_blocks(model_text)
    emitted_checkout: set[str] = set()
    advice: list[str] = []
    price_section = False
    pending_headings: list[tuple[int, str]] = []
    for line in model_text.splitlines():
        if _HEADING.match(line) and not _CHECKOUT_LINK.search(line):
            level = len(line.lstrip()) - len(line.lstrip().lstrip("#"))
            while pending_headings and pending_headings[-1][0] >= level:
                pending_headings.pop()
            price_section = bool(_PRICE_HEADING.match(line) or _PLAN_CLAIM.search(line))
            if not price_section and not _PLAN_CLAIM.search(line):
                pending_headings.append((level, line))
            continue
        kept = []
        for sentence in re.split(r"(?<=[。！？；;])", line):
            checkout_ids = [
                match.group(1)
                for match in _CHECKOUT_LINK.finditer(sentence)
                if match.group(1) in checkout_blocks
            ]
            if checkout_ids:
                for plan_id in checkout_ids:
                    if plan_id not in emitted_checkout:
                        kept.append("\n\n" + checkout_blocks[plan_id] + "\n\n")
                        emitted_checkout.add(plan_id)
                continue
            if _PLAN_CLAIM.search(sentence):
                continue
            if price_section and (
                _PRICE_ONLY.fullmatch(sentence) or _DENIAL_ONLY.fullmatch(sentence)
            ):
                continue
            if check_services and _SERVICE_CLAIM.search(sentence):
                continue
            kept.append(sentence)
        filtered = "".join(kept)
        if filtered.strip() and pending_headings:
            advice.extend(heading for _, heading in pending_headings)
            pending_headings.clear()
        if filtered.strip() or not line.strip():
            advice.append(filtered)
    return "\n".join(advice).strip()


def stream_commercial_advice(
    question: str, publish: Callable[[str], None]
) -> Callable[[str], None]:
    """Release only completed sentences accepted by the same commercial text filters."""
    from modstore_server.account_license_plans import reject_conflicting_software_quote

    received = ""
    shown = ""
    boundaries = "。！？；;\n"

    def accept(piece: str) -> None:
        nonlocal received, shown
        received += piece
        if not any(mark in piece for mark in boundaries):
            return
        end = max(received.rfind(mark) for mark in boundaries) + 1
        complete = received[:end]
        advice = public_business_advice(complete, question)
        if not advice or not advice.startswith(shown) or advice == shown:
            return
        try:
            reject_conflicting_software_quote(advice)
        except RuntimeError:
            return
        publish(("" if shown else "\n\n") + advice[len(shown) :])
        shown = advice

    return accept


def public_commercial_answer(advice: str, question: str) -> str:
    sections = ["## 当前官方收费与服务边界\n\n" + public_software_price_summary()]
    if re.search(r"试跑|演示", question):
        sections.append(
            "自助试跑环境与无剪辑演示的可用性待确认。可先用脱敏样例列出输入、预期输出与验收条件，再确认能否安排演示。"
        )
    if re.search(r"售后|保障|退款", question):
        sections.append("人工支持范围、响应时限和退款条件须按具体订单或书面服务约定确认。")
    if advice:
        sections.append(advice)
    return "\n\n".join(sections)


def public_terms_fallback(question: str) -> dict[str, Any]:
    """Serve verified facts without incorporating any failed model output."""
    advice = ""
    if re.search(r"试跑|演示", question):
        advice = (
            "### 可手算的订单对账示例（虚构数据）\n\n"
            "在订单表填入订单 DEMO-017、应收 120 元，在回款表填入同一订单号、实收 95 元。"
            "按订单号关联两张表，用应收减去实收。预期输出为 DEMO-017 少收 25 元（120 − 95 = 25）。"
            "把实收改为 120 元重算，预期差额为 0 元。"
        )
    budget_advice = _business_budget_advice(question)
    if budget_advice:
        text = (
            "本轮未完成模型详细分析，先依据您提供的需求和已确认的官方收费做初步核算。\n\n"
            + budget_advice
            + "\n\n"
            + public_commercial_answer(advice, question)
        )
    else:
        text = "个性化业务分析本轮暂时不可用。\n\n" + public_commercial_answer(advice, question)
    return {
        "success": True,
        "content": text,
        "message": text,
        "answer_source": "official_terms_fallback",
    }


def _render_public_solution(
    db,
    requirements: str,
    summary_steps: tuple[int, ...],
    candidates: dict,
    *,
    include_terms: bool,
    question: str,
    delivery=None,
) -> dict:
    from modstore_server.agent_butler_api import HTTPException
    from modstore_server.solution_manifest import _PLAN_HEADER, _PLAN_STEPS, workflow_reply

    # Public proposals must come from the validated semantic planner. The
    # legacy delimiter parser remains available for historical/admin handoffs
    # but must never turn a visitor's prose into a public installation plan.
    if (
        not requirements.startswith(_PLAN_HEADER + "\n")
        or "\n" + _PLAN_STEPS + "\n" not in requirements
    ):
        raise HTTPException(503, "本轮尚未生成完整业务方案，请重试。")
    draft = build_solution_manifest(db, requirements, candidates=candidates)
    terms = public_commercial_answer("", question) if include_terms else ""
    text = workflow_reply(
        draft,
        db=db,
        requirements=requirements,
        summary_steps=summary_steps,
        delivery=delivery,
        commercial_terms=terms,
        candidates=candidates,
    )
    return {
        "success": True,
        "content": text,
        "message": text,
        "manifest_draft": draft,
        "manifest_requirements": requirements,
        "answer_source": "semantic_solution",
    }
