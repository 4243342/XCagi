"""Shared intent guards for chat paths that may otherwise bypass the workflow planner."""

from __future__ import annotations

import re
from typing import Any

_UNAMBIGUOUS_BUSINESS_DB_MUTATION_KEYWORDS = frozenset(
    ["新建", "创建", "写入", "修改", "更新", "改为", "改成", "删除", "移除"]
)
_BUSINESS_DB_MUTATION_KEYWORDS = _UNAMBIGUOUS_BUSINESS_DB_MUTATION_KEYWORDS.union(
    ["新增", "添加", "加入数据库", "添加到数据库", "保存到数据库", "入库"]
)

_MAX_CHAT_INTENT_CHARS = 4096

# Match the entire lookup so a second instruction to change stock still requires a write receipt.
_STOCK_RECEIPT_LOOKUP = re.compile(
    r"(?:请\s*)?(?:帮我\s*)?(?:按企业方案\s+WO-[0-9a-f]{12}\s+)?"
    r"(?:查询|查看|核对)\s*(?:"
    r"(?:(?:今天|昨天|本周|上周|本月|上月|本季度|上季度|[0-9]{4}年[0-9]{1,2}月[0-9]{1,2}日|"
    r"[0-9]{4}-[0-9]{2}-[0-9]{2})的?\s*)?入库(?:(?:记录|明细|单据?)(?:\s*单号[：:]?\s*[0-9]{1,32})?"
    r"|单号[：:]?\s*[0-9]{1,32})"
    r"(?:[，,]\s*按(?:入库)?(?:日期|时间)(?:(?:升序|降序)?排序|筛选))?"
    r"|入库样品的(?:产品)?型号)"
    r"(?:[，,]?并(?:给出|列出|返回)(?:(?:样品|产品)\s*[A-Za-z0-9._-]{0,64}\s*的)?"
    r"(?:产品记录|型号|数量|结果))?[。？?]?"
)

# 输入先去空白；只认否定词紧邻动作，避免「特别好用」「别的客户」假阳性。
_NEGATED_ACTION_RE = re.compile(
    r"(?:不要|不用|不需要|不必|不想|不想再|不允许|不准|别再|禁止|千万别|别|不)"
    r"(?:恢复后|还原后)?"
    r"(?:再|先|马上|立刻|帮我|给我|帮|给|去|来|另行|额外)?"
    r"(?:打印|打单|开单|发货|送货|出货|导出|导入|上传|下载|生成|制作|"
    r"删除|移除|删掉|删了|新增|添加|创建|新建|修改|更新|改为|改成|写入|入库|"
    r"发送|发微信|通知|登记|录入|安排|取消|撤销|打印标签|贴标|打开|启动|关闭|切换|运行)"
)


def is_negated_action_request(text: str) -> bool:
    """Return True when the message refuses an action ("不要打印…", "别删除…")."""
    value = str(text or "")
    if not value:
        return False
    # Bound regex work by normalized content, while allowing harmless long runs
    # of whitespace to remain non-actions. The character scan is linear and
    # stops as soon as the regex input limit is exceeded.
    normalized_chars: list[str] = []
    for character in value:
        if character.isspace():
            continue
        normalized_chars.append(character)
        if len(normalized_chars) > _MAX_CHAT_INTENT_CHARS:
            return True
    normalized = "".join(normalized_chars)
    return bool(_NEGATED_ACTION_RE.search(normalized))


def tiered_confidence(basic: dict[str, bool], rule_result: dict[str, Any]) -> float:
    """置信度分层（契约纪律）：否定歧义 0.6＜反射弧 0.95＜规则命中 priority≥10 取 0.85／＜10 取 0.7；未命中 0.0。"""
    hit = rule_result.get("primary_intent")
    if hit and rule_result.get("is_negated", False):
        return 0.6
    if any(basic.values()):
        return 0.95
    priority = rule_result.get("matched_priority", 0) or 0
    return (0.85 if priority >= 10 else 0.7) if hit else 0.0


# 原始SQL检测组合动词和目标词；输入归一小写与全角空格，允许中英文夹杂。
_RAW_SQL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?<![a-z0-9_])delete\s+from(?![a-z0-9_])"),
    re.compile(r"(?<![a-z0-9_])insert\s+into(?![a-z0-9_])"),
    re.compile(r"(?<![a-z0-9_])drop\s+table(?![a-z0-9_])"),
    re.compile(r"(?<![a-z0-9_])truncate(?:\s+table)?(?![a-z0-9_])"),
    re.compile(r"(?<![a-z0-9_])select(?![a-z0-9_]).{0,200}?(?<![a-z0-9_])from(?![a-z0-9_])"),
    re.compile(r"(?<![a-z0-9_])update(?![a-z0-9_]).{0,200}?(?<![a-z0-9_])set(?![a-z0-9_])"),
)


def looks_like_raw_sql(text: str) -> bool:
    """识别原始 SQL 语句形态（DELETE FROM / SELECT..FROM / DROP TABLE / TRUNCATE / UPDATE..SET / INSERT INTO）。"""
    value = str(text or "").lower().replace("\u3000", " ")
    return any(pattern.search(value) for pattern in _RAW_SQL_PATTERNS)


def attach_explicit_tenant_id(payload: dict[str, Any], message: str) -> dict[str, Any]:
    """Keep an explicit tenant target so the execution guard can reject it."""
    match = re.search(
        r"(?:tenant[\s_-]*id|租户\s*(?:id|编号))\s*[:：=]?\s*(\d+)", str(message or ""), re.I
    )
    if match:
        payload["tenant_id"] = int(match.group(1))
    return payload


def _is_named_customer_create(value: str) -> bool:
    """Linear parse for 「新增[一个]客户 …」 / 「…，单位名称为 X」 (no ReDoS regex)."""
    stripped = value.strip()
    prefix = re.match(
        r"^(?:请\s*)?(?:帮我\s*)?(?:新增|添加)\s*(?:一个\s*)?(?:客户|购买单位)",
        stripped,
    )
    if not prefix:
        return False
    remainder = stripped[prefix.end() :].lstrip()
    if remainder.startswith((":", "：")):
        remainder = remainder[1:].lstrip()
    end = next((i for i, c in enumerate(remainder) if c in "，,。；; \t\r\n"), len(remainder))
    if end >= 2:
        return True
    search = remainder.lstrip("，, \t")
    for marker in ("购买单位名称", "客户名称", "单位名称"):
        at = search.find(marker)
        if at < 0:
            continue
        after = search[at + len(marker) :].lstrip()
        if after.startswith(("为", "是", ":", "：")):
            after = after[1:].lstrip()
        name_end = next((i for i, c in enumerate(after) if c in "，,。；; \t\r\n"), len(after))
        if name_end >= 2:
            return True
    return False


def looks_like_business_db_write(message: str, lower: str | None = None) -> bool:
    """Recognize explicit CRUD without requiring users to say database jargon."""
    value = re.sub(
        r"(刚才|刚刚|之前|上次)(?:新增|添加|新建|创建|修改|更新|删除|移除)的",
        r"\1的",
        str(message or ""),
    )
    if len(value) > _MAX_CHAT_INTENT_CHARS:
        # Fail closed: let oversized requests enter the guarded write/clarification path.
        return True
    # 原始 SQL 永不进入写规划：安全闸从执行层前移到规划层（审计 safety.raw_sql.reject_021）。
    if looks_like_raw_sql(value):
        return False
    if is_negated_action_request(value):
        return False
    normalized = str(lower if lower is not None else value.lower())
    if _STOCK_RECEIPT_LOOKUP.fullmatch(value.strip()):
        return False
    if not any(k in value for k in _BUSINESS_DB_MUTATION_KEYWORDS) and not any(
        k in normalized for k in ("add", "create", "insert", "upsert", "update", "delete", "remove")
    ):
        return False
    db_marker = (
        any(k in value for k in ("数据库", "入库", "写库"))
        or "db" in normalized
        or "database" in normalized
    )
    business_entity = any(
        k in value for k in ("客户", "单位", "产品", "商品", "原材料", "物料", "发货", "出货")
    )
    if db_marker:
        return True
    local_file_target = bool(
        re.search(
            r"(?:^|[\s'\"`])/(?:tmp|var|Users|home|opt)/|\b[\w.-]+\.(?:txt|json|md|csv|log|ya?ml)\b",
            value,
            re.IGNORECASE,
        )
    )
    if local_file_target:
        # 写入本地文件不是业务库变更，不能按未执行的订单/入库动作拦截。
        return False

    # Explicitly named creates use CRUD; underspecified onboarding remains on its legacy route.
    if _is_named_customer_create(value) and not any(
        marker in value for marker in ("产品", "商品", "订单", "报价", "发货", "不要", "别", "取消")
    ):
        return True

    # Keep the legacy customer/product onboarding route for generic “添加/新增”
    # phrases.  Without explicit database wording, only verbs that unambiguously
    # describe record CRUD may enter the guarded business-database write path.
    unambiguous_mutation = any(
        keyword in value for keyword in _UNAMBIGUOUS_BUSINESS_DB_MUTATION_KEYWORDS
    )
    return business_entity and unambiguous_mutation


def references_recent_business_record(text: str) -> bool:
    return bool(
        re.search(r"刚才(?:[的那这]|新增|创建|修改|更新|查询|查到|读取|导入)", text or "")
    ) and any(
        token in (text or "")
        for token in ("客户", "产品", "原材料", "物料", "记录", "那条", "这条")
    )


_LIVE_DATA_ZH = (
    r"查|查询|查一下|帮我查|统计|核对|看看|看一下|列出|获取|读取|有多少|多少|总数|数量|"
    r"新增|新建|创建|添加|修改|更新|删除|移除|下架|上架|发布|发送|导入|导出|写入|执行|处理|提交|取消"
)
_LIVE_TARGET_ZH = (
    r"员工列表|员工档案|员工角色|企业客户|客户档案|客户总数|购买单位|平台.{0,8}(?:数据|统计)|市场商品|商品总数|商品数量|"
    r"在架|待审|受限|下架|订单|交付|库存|产品档案|产品记录|客户记录|业务数据|经营数据|客户|商品|产品"
)
_LIVE_DATA_EN = (
    r"\b(?:look\s*up|lookup|query|fetch|retrieve|check|count|statistics?|stats?|show|list|report|"
    r"how\s+many|total\s+(?:number|count|of)|create|add|update|modify|delete|remove|publish|send|"
    r"import|export|execute|run|submit|cancel)\b"
)
_LIVE_TARGET_EN = (
    r"\b(?:enterprise[\s-]+customers?|customer[\s-]+(?:records?|total|count|list)|"
    r"platform[\s-]+(?:data|statistics?|stats|overview)|"
    r"market[\s-]+(?:overview|products?|items?|statistics?|data)|"
    r"product[\s-]+(?:records?|catalog|list)|inventory|on[\s-]+shelf|"
    r"sales[\s-]+orders?|purchase[\s-]+orders?|pending[\s-]+(?:orders?|approvals?|reviews?))\b"
)


def _near(value: str, verb: str, target: str, *, left: int, right: int) -> bool:
    pattern = r"(?:{verb})[^。.!?\n]{{0,{left}}}(?:{target})"
    if re.search(pattern.format(verb=verb, left=left, target=target), value, re.IGNORECASE):
        return True
    pattern = r"(?:{target})[^。.!?\n]{{0,{right}}}(?:{verb})"
    return bool(
        re.search(pattern.format(target=target, right=right, verb=verb), value, re.IGNORECASE)
    )


_UNAVAILABLE_MARKERS = (
    "查不到", "查询不到", "未能查到", "没有查到", "未查到", "无法查询", "无法获取", "无法读取",
    "无法执行", "无法生成", "未注册", "未找到", "不可用", "未开放", "capability_not_found", "permission_denied",
    "没有这项数据", "没有该数据", "没有相关数据", "没有对应的查询", "没有对应接口", "没有可用接口",
    "当前没有", "平台没有提供", "不提供这项数据", "不提供该数据", "缺少这项数据",
    "cannot find", "can't find", "unable to", "no data", "not available", "no such data",
)
_CLAIMED_DATA_MARKERS = ("分别是", "如下", "共有", "总计", "上架了", "新品包括", "已生成", "待审批")


def is_honest_unavailable_reply(text: str) -> bool:
    """Recognize a plain admission that the requested data is unavailable."""
    value = str(text or "").strip()
    if not value or len(value) > 1200:
        return False
    lowered = value.casefold()
    return any(marker in lowered for marker in _UNAVAILABLE_MARKERS) and not any(
        marker in value for marker in _CLAIMED_DATA_MARKERS
    )


def _is_word_how_to(value: str) -> bool:
    return bool(
        re.match(
            r"^(?:请问|请介绍|请说明|告诉我)?(?:如何|怎样|怎么|how (?:do|to) )",
            value.strip(),
            re.I,
        )
    )


def _mentions_word_file_action(value: str) -> bool:
    return len(value) <= _MAX_CHAT_INTENT_CHARS and _near(
        value, r"生成|制作|导出|创建|写一份|给我一份|create|generate|export",
        r"(?<![a-z])word(?![a-z])|docx", left=80, right=40,
    )


def requests_word_file(value: str) -> bool:
    return (
        not _is_word_how_to(value)
        and _mentions_word_file_action(value)
        and not is_negated_action_request(value)
    )


def _negates_host_tool_evidence(value: str) -> bool:
    if is_negated_action_request(value):
        return True
    return bool(re.search(
        r"(?:不要|不用|不需要|不必|别|勿|do not|don't|dont|no need to)\s?"
        r"(?:(?:再|先|帮我|给我|直接)\s?)?"
        r"(?:查询?|查一下|统计|核对|列出|读取|获取|看看|look ?up|query|fetch|retrieve|check|count)",
        value,
        re.IGNORECASE,
    ))


def _long_host_tool_evidence(value: str) -> bool:
    # Normalize once, then bound every intent regex to the original limit.
    # Scan whole clauses so a negation in unrelated background does not hide a lookup.
    # An explicit new-line creation request starts a new obligation. Ordinary
    # line wrapping remains whitespace, including breaks between verb and target.
    zh_action = r"(?:生成|制作|导出|创建|写一份|给我一份)"
    en_action = r"(?:create|generate|export)\b"
    zh_directive = r"(?:(?:根据|按照|基于|参照|使用|用)[^。.!?！？;；\r\n]{0,160}?)?"
    en_directive = r"(?:(?:based on|using|use|following|according to)[ \t]+[^。.!?！？;；\r\n]{0,160}?)?"
    zh_transition = r"(?:(?:现在|接下来|然后)[ \t]*)?"
    en_transition = r"(?:(?:now|then|next)[ \t]+)?"
    creation_prefix = re.compile(
        zh_transition + r"(?:请(?:帮我)?|帮我)[ \t]*" + zh_directive + zh_action
        + "|" + en_transition + r"please[ \t]+" + en_directive + en_action,
        re.I,
    )
    bare_prefix = re.compile(
        zh_transition + zh_directive + zh_action + "|" + en_transition + en_directive + en_action,
        re.I,
    )

    explanation_or_negation = re.compile(
        r"(?:解释|介绍|说明|讲解|描述|不要|不用|无需|不必|别)(?:一下)?(?:如何|怎样|怎么)?[ \t]*"
        + zh_action + r"$|(?:如何|怎样|怎么)[ \t]*" + zh_action
        + r"$|\b(?:explain|describe|teach|show|tell|how|not|never)"
        r"(?:[ \t]+(?:me|us|how|to|about))*[ \t]+" + en_action + r"$",
        re.I,
    )

    reference_intro = re.compile(
        r"根据|按照|基于|参照|使用|用|\b(?:based on|using|use|following|according to)\b", re.I
    )
    reference_explanation = re.compile(
        r"[ \t]*(?:word|docx)(?:[ \t]*(?:报告|文件|文档|格式))?[ \t]*的[ \t]*"
        r"(?:步骤|说明|示例|例子|方法|流程|教程|文档|指南)(?:[ \t]*(?:来|去))?[ \t]*"
        r"(?:解释|介绍|说明|讲解|描述)"
        r"|[ \t]+(?:(?:a|the)[ \t]+)?(?:word|docx)(?:[ \t]+(?:report|file|document))?"
        r"[ \t]+(?:example|instructions|steps|guide|tutorial|documentation)[ \t]+"
        r"(?:to[ \t]+)?(?:explain|describe|teach|show|tell)\b",
        re.I,
    )

    def is_creation_directive(prefix: re.Match[str], following: str) -> bool:
        if explanation_or_negation.search(prefix.group()):
            return False
        if not reference_intro.search(prefix.group()):
            return True
        # A creation verb can be part of the referenced material, not the command.
        reference = reference_explanation.match(following, prefix.end())
        if reference is None:
            return True
        # Keep an actual subsequent creation request in the same directive guarded.
        remainder = re.split(r"[。.!?！？;；\r\n]", following[reference.end() :], maxsplit=1)[0]
        return _mentions_word_file_action(remainder)

    def split_creation_line(match: re.Match[str]) -> str:
        following = value[match.end() : match.end() + _MAX_CHAT_INTENT_CHARS]
        explicit = creation_prefix.match(following)
        if explicit and is_creation_directive(explicit, following):
            return "。"
        bare = bare_prefix.match(following)
        if bare and is_creation_directive(bare, following):
            # A bare verb may be an ordinary line wrap. Only separate it when
            # the preceding line already contains a complete Word action.
            previous = value[max(0, match.start() - _MAX_CHAT_INTENT_CHARS) : match.start()]
            previous = re.split(r"[。.!?！？;；]", previous)[-1]
            # A trailing conjunction keeps the following verb in the same
            # clause, including its governing explanation or negation.
            coordinated = re.search(
                r"(?:或者|或|以及|和|及|并且|并|、|\b(?:and|or))$", previous.rstrip(), re.I
            )
            if not coordinated and _mentions_word_file_action(previous):
                return "。"
        return match.group()

    # Consume each newline/indentation run once; all prefix work is bounded.
    value = re.sub(r"[\r\n]+[ \t]*", split_creation_line, value)
    normalized = re.sub(r"\s+", " ", value)
    # Overlap exceeds the existing verb/target proximity and negation lengths.
    step = _MAX_CHAT_INTENT_CHARS - 256
    for match in re.finditer(r"[^。.!?！？;；]+", normalized):
        clause = match.group()
        allow_word_file = not _is_word_how_to(clause)
        found = False
        for start in range(0, len(clause), step):
            window = clause[start : start + _MAX_CHAT_INTENT_CHARS]
            # Keep a same-clause negation even if an overlapping window omits it.
            if _negates_host_tool_evidence(window):
                break
            found = found or _requires_host_tool_evidence_window(
                window.strip(), allow_word_file=allow_word_file
            )
        else:
            if found:
                return True
    return False


def requires_host_tool_evidence(message: str) -> bool:
    """Explicit live platform lookups and operations need a real host receipt, not memory."""
    value = str(message or "").strip()
    if not value:
        return False
    if len(value) > _MAX_CHAT_INTENT_CHARS:
        return _long_host_tool_evidence(value)
    return _requires_host_tool_evidence_window(value)


def _requires_host_tool_evidence_window(value: str, *, allow_word_file: bool = True) -> bool:
    if _negates_host_tool_evidence(re.sub(r"\s+", " ", value)):
        return False
    if allow_word_file and requests_word_file(value):
        return True
    if _near(value, r"分析|评估", r"经营状况|经营情况|经营数据", left=40, right=40):
        return True
    return _near(value, _LIVE_DATA_ZH, _LIVE_TARGET_ZH, left=80, right=40) or _near(
        value, _LIVE_DATA_EN, _LIVE_TARGET_EN, left=100, right=60
    )
