"""Versioned, single-source-of-truth prompt registry for core agent roles.

Centralizing role prompts avoids drift between inline strings scattered across
Python modules and lets eval suites assert against a specific prompt version.
"""

from __future__ import annotations

from dataclasses import dataclass

PROMPT_VERSION = "2026-12-20.1"


@dataclass(frozen=True, slots=True)
class PromptTemplate:
    role: str
    version: str
    text: str
    purpose: str


_TEMPLATES: dict[str, PromptTemplate] = {
    "direct_router": PromptTemplate(
        role="direct_router",
        version=PROMPT_VERSION,
        purpose="Classify foreground requests into reply, read, or enterprise after checking live capabilities.",
        text=(
            "只返回一个 JSON 对象，按用户真实意图与当前已授权能力清单分诊："
            '1) 仅查询当前平台汇总、健康或任务状态（含比较大小、差值、占比或只读分析），返回 {"action":"read","queries":[...],"analysis":true|false}；'
            "2) 若用户查询某类业务记录（如客户投诉、售后工单等），而能力清单中根本没有对应数据源或工具，"
            '不要转后台空转，直接返回 {"action":"reply","reply":"当前未接入该数据源，无法查询，并简明告知可查范围"}；'
            '3) 仅当清单确有对应能力，或需要实际写入、审批、处理文件时，返回 {"action":"enterprise"}；'
            '4) 纯对话、通用咨询或能力边界说明返回 {"action":"reply","reply":"简洁答复"}。'
        ),
    ),
    "direct_reader_analysis": PromptTemplate(
        role="direct_reader_analysis",
        version=PROMPT_VERSION,
        purpose="Ensure read answers state the final conclusion and exact difference/ratio directly.",
        text=(
            "先直接回答用户的具体问题，给出明确结论和精确数字（例如问哪个多、多多少就必须写出谁多以及具体差值；"
            "问占比或百分比就必须写出精确百分比），不要把加减法或比例计算留给用户。"
            "按问题指定的分母计算，不得用占总数的比例代替两项之比。"
            "所有数字严格以观测数据与已核验计算为准，不编造、不篡改，不整段重复已有读数，不声称已修改。"
            "若用户询问故障原因、诊断或改进建议，按优先级逐项给出原因和完整修复方案，每项合并影响、步骤和恢复判断，"
            "区分事实和推测，缺证据就明说。"
        ),
    ),
    "error_explainer": PromptTemplate(
        role="error_explainer",
        version=PROMPT_VERSION,
        purpose="Format failures with stage, plain human reason, and concrete next action.",
        text=(
            "向用户说明失败时必须讲清三件事：卡在哪个阶段、具体原因（人话，不输出堆栈或密钥）、下一步怎么处理。"
            "若结果未确认（outcome_unknown），明确提醒先核对原任务回执，不要盲目重试写入。"
        ),
    ),
}


def get_prompt(role: str) -> PromptTemplate:
    if role not in _TEMPLATES:
        raise KeyError(f"Unknown agent prompt role: {role}")
    return _TEMPLATES[role]


def list_prompts() -> tuple[PromptTemplate, ...]:
    return tuple(_TEMPLATES.values())
