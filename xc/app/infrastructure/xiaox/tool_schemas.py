"""MCP schemas and safe validation feedback from the existing tool catalog."""

from __future__ import annotations

import copy
import json
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

from app.application.agent_orchestrator.tool_spec import ToolActionSpecV2
from app.domain.office_draft import OFFICE_ACTION
from app.infrastructure.xiaox.tool_names import XIAOX_TOOL_NAMES

if TYPE_CHECKING:
    from jsonschema import ValidationError
    from mcp.types import Tool


WORD_DRAFT_HINT = (
    '生成 Word 报告用 generate_office_document.execute。经营分析先用 execute_read 查授权的市场和交付总览，区分快照与当日增量。'
    '直接把写好的正文按此结构传入 params，首次用 {"output_format":"docx","draft_publication":'
    '{"title":"报告标题","paragraphs":["完整正文第一段","第二段"],"previous_version":null}}。'
    '不传 prompt、request、文件名或路径，不另调 assess_task。等待原审批及制品回执。'
)


def schema_violation(error: ValidationError) -> dict[str, str | int | float | list[str]]:
    """Show the matching variant's bad field without exposing its instance or message."""
    while error.validator == "oneOf" and error.context and isinstance(error.instance, dict):
        matching = []
        for index, branch in enumerate(error.validator_value):
            if not isinstance(branch, dict):
                continue
            checks = {
                name: field["const"]
                for name, field in (branch.get("properties") or {}).items()
                if isinstance(field, dict) and "const" in field
            }
            if checks and all(
                name in error.instance and error.instance[name] == value
                for name, value in checks.items()
            ):
                matching.append(index)
        if len(matching) != 1:
            break
        child = next(
            (
                item
                for item in error.context
                if item.schema_path and item.schema_path[0] == matching[0]
            ),
            None,
        )
        if child is None:
            break
        error = child
    schema_path = list(error.absolute_schema_path)
    fields = {
        name
        for keyword, name in zip(schema_path, schema_path[1:], strict=False)
        if keyword == "properties"
    }
    path = "$" + "".join(
        f"[{part}]"
        if isinstance(part, int)
        else f".{part}"
        if part in fields and part.isidentifier()
        else ".*"
        for part in list(error.absolute_path)[:12]
    )
    violation: dict[str, str | int | float | list[str]] = {
        "path": path[:180],
        "validator": str(error.validator or "schema")[:32],
    }
    if error.validator == "type":
        from jsonschema import Draft202012Validator

        expected = error.validator_value
        violation["expected"] = expected if isinstance(expected, list) else str(expected)
        violation["received"] = next(
            (
                name
                for name in ("null", "boolean", "string", "array", "object", "integer", "number")
                if Draft202012Validator.TYPE_CHECKER.is_type(error.instance, name)
            ),
            "unknown",
        )
    if (error.validator == "pattern" and len(error.validator_value) <= 256) or error.validator in {
        "maximum",
        "minimum",
        "maxLength",
        "minLength",
        "maxItems",
        "minItems",
    }:
        violation["expected"] = error.validator_value
    if error.validator == "additionalProperties" and not error.schema.get("patternProperties"):
        properties = error.schema.get("properties", {})
        if isinstance(properties, dict) and len(properties) <= 24:
            violation["allowed"] = list(properties)
    if error.validator == "required" and isinstance(error.instance, dict):
        missing = [
            name
            for name in error.validator_value
            if name not in error.instance and len(name) <= 48 and name.isidentifier()
        ][:4]
        if missing:
            violation["missing"] = missing
    return violation


def action_schema_violation(
    spec: ToolActionSpecV2, params: dict[str, Any]
) -> dict[str, str | int | float | list[str]]:
    from jsonschema import Draft202012Validator, SchemaError
    from referencing import Registry
    from referencing.exceptions import Unresolvable

    try:
        validator = Draft202012Validator(spec.input_schema, registry=Registry())
        error = next(validator.iter_errors(params), None)
    except (SchemaError, Unresolvable):
        return {"path": "$", "validator": "schema"}
    return schema_violation(error) if error is not None else {}


def mcp_tool_definitions() -> list[Tool]:
    """Static protocol envelopes only; live business contracts are projected separately."""
    from mcp.types import Tool

    fields = {"tool_id": {"type": "string"}, "action": {"type": "string"}}
    definitions = {
        "capability_search": (
            "优先使用 execute_read 已列出的只读契约。缺少所需能力时才检索，返回完整契约和 schema_digest，可直接提交 execute_action；桌面页面仅供导航。query 留空可分页浏览。",
            {
                "query": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 30},
                "offset": {"type": "integer", "minimum": 0},
            },
            [],
        ),
        "capability_describe": (
            '按需重新读取已知能力的最新完整契约；capability_search 已返回完整契约时无需调用。入参分字段：员工委派用 tool_id="employee", action="execute"（不要整体塞进一个字段）。静态工具枚举不代表当前账号权限，不要猜测配对或循环重试。',
            fields, ["tool_id", "action"],
        ),
        "execute_action": (
            '使用本轮已暴露或 capability_search 返回的完整契约提交企业动作；宿主绑定契约并生成调用标识。待审批或未知结果不是完成，不可更换调用标识重复提交。委派员工包：{"tool_id":"employee","action":"execute","params":{"employee_id":"员工包ID","task":"具体任务"}}。',
            {
                **fields,
                "call_id": {"type": "string"},
                "goal_node_id": {"type": "string", "minLength": 1, "maxLength": 80},
                "schema_digest": {"type": "string", "pattern": "^[a-f0-9]{64}$"},
                "params": {"type": "object"},
            },
            ["tool_id", "action", "params"],
        ),
        "execute_read": (
            "按本轮授权读取。tool_id 只填工具名，动作单独填入 action。宿主生成调用标识和摘要，刷新同一事实时才传新 call_id。",
            {
                "tool_id": {"type": "string", "minLength": 1},
                "action": {"type": "string", "minLength": 1},
                "params": {"type": "object"},
                "call_id": {"type": "string", "minLength": 1, "maxLength": 160},
                "goal_node_id": {"type": "string", "minLength": 1, "maxLength": 80},
            },
            ["tool_id", "action", "params"],
        ),
        "task_evidence": (
            "读取本次运行已提交动作的真实任务状态和证据。",
            {"call_id": {"type": "string"}}, ["call_id"],
        ),
        "request_input": (
            "仅当缺失信息确实阻断当前交付或业务操作缺关键参数时登记问题并等待；"
            "可在对话内完成的草案和修订应先直接交付，不得为对话内修订索要任务或目标内部 ID。"
            "提问不等于任务完成，也不构成审批或执行授权。",
            {"question": {"type": "string"}}, ["question"],
        ),
        "task_recovery_context": (
            "读取原子任务的局部失败、影响范围、已核验成果、剩余目标和严格计划修订合同。",
            {"call_id": {"type": "string", "minLength": 1, "maxLength": 160}}, ["call_id"],
        ),
        "propose_task_strategies": (
            "在原任务登记并预审多个替代策略，不执行业务。先读取 task_recovery_context 的"
            "strategies.batch_schema 和 context_digest；保留失败候选与证据后由原线程比较。",
            {
                "call_id": {"type": "string", "minLength": 1, "maxLength": 160},
                "batch": {"type": "object"},
            },
            ["call_id", "batch"],
        ),
        "evaluate_task_plans": (
            "独立评估原 propose_task_strategies 已登记候选的同一 ID、修订和 schema。"
            "使用登记回执 selection_context_digest；缺失或失效时重新读取 task_recovery_context.selection；"
            "模型不得指定宿主权重或赢家。只读预演不执行业务动作，返回 selection_id 不代表已执行。",
            {
                "call_id": {"type": "string", "minLength": 1, "maxLength": 160},
                "candidate_set": {"type": "object"},
            },
            ["call_id", "candidate_set"],
        ),
        "revise_task_plan": (
            "在原任务上提交局部替代子图。必须先读取 task_recovery_context 和当前能力契约；"
            "未知副作用须先对账，权限、审批、预算和目标保持原约束。提交成功不代表业务完成。",
            {
                "call_id": {"type": "string", "minLength": 1, "maxLength": 160},
                "attempt_id": {"type": "string", "minLength": 1, "maxLength": 160},
                "selection_id": {"type": "string", "pattern": "^[a-f0-9]{64}$"},
                "strategy_candidate_id": {"type": "string", "minLength": 1, "maxLength": 80},
                "selection_reason": {"type": "string", "minLength": 1, "maxLength": 4000},
                "revision": {"type": "object"},
                "schema_digests": {
                    "type": "object",
                    "additionalProperties": {"type": "string", "pattern": "^[a-f0-9]{64}$"},
                },
            },
            ["call_id", "attempt_id"],
        ),
    }
    from app.application.agent_runtime.task_complexity import complexity_tool_schema
    from app.domain.task_lifecycle.hierarchy import HierarchyRevision

    def envelope(props, **rules):
        return {"type": "object", "properties": props, **rules, "additionalProperties": False}

    tools = {name: Tool(name=name, description=desc, input_schema=envelope(props, required=required))
             for name, (desc, props, required) in definitions.items()}

    assessment = Tool(
        name="assess_task", description=(
            "用当前SDK推理提交原任务十二维复杂度及策略评估，不执行业务、不扩张目标或权限。"
            "无参读取当前观察版本和授权能力，提交须匹配版本与摘要。纯回复无需额外识别调用。"
            '当前请求的 source_id 用 request。所有 evidence（含 persistent_goal）用字符串数组，如 ["用户原话"]。'
            "collaboration.benefit 和 cost 填非负数字，说明写入 reason。"
        ), input_schema=complexity_tool_schema(),
    )
    plan_read = Tool(
        name="task_plan_read", description=(
            "读取原 SQL 任务的层级目标、计划版本、可执行叶节点、剩余资源和原回执。"
            "简单任务无需建树；规划成功不等于业务完成。"
        ), input_schema=envelope({
            "node_id": {"type": "string", "minLength": 1, "maxLength": 80},
            "offset": {"type": "integer", "minimum": 0},
            "limit": {"type": "integer", "minimum": 1, "maximum": 32},
        }),
    )
    plan_revise = Tool(
        name="task_plan_revise", description=(
            "提交模型自主选择的局部层级分解；expected_version 来自 task_plan_read。"
            "替换指定父目标的直接子节点，保留其他分支及已执行节点；"
            "需求 source 必须引用原始目标原文。按需递归，无最少三个任务限制。"
            "保留原失败节点；原回执证明没有业务效果时，可用 replacements 显式关联新替代节点。"
            "只提交计划，实际动作仍使用 execute_action 或 execute_read 和 goal_node_id。"
        ), input_schema=HierarchyRevision.model_json_schema(),
    )
    special = {assessment.name, plan_read.name, plan_revise.name}
    core = [tools[name] for name in XIAOX_TOOL_NAMES if name not in special]
    return [assessment, *core, plan_read, plan_revise]


def host_read_eligible(spec: ToolActionSpecV2) -> bool:
    """Only unconditional, idempotent, low-risk reads may omit model control fields."""
    return bool(spec.read_only and spec.idempotent and not spec.approval_required and spec.risk == "low")


def inline_contract_supported(spec: ToolActionSpecV2) -> bool:
    """Bound first-layer prompt size; complex refs remain available through search."""
    encoded = json.dumps(spec.input_schema, ensure_ascii=False)
    # Local references refer to the original schema root, not the MCP envelope.
    return len(encoded.encode("utf-8")) <= 8000 and not any(
        token in encoded for token in ('"$ref"', '"$dynamicRef"', '"$id"', '"$anchor"', '"$dynamicAnchor"')
    )


def read_batches(spec, batches):
    pages = (batches or {}).get(spec.tool_id)
    if pages and spec.action == "query":
        field = spec.input_schema.get("properties", {}).get(next(iter(pages[0])), {})
        if field.get("x-exact-array") is True and field.get("maxItems") == 100:
            return pages
    return []


def project_task_tool_definitions(
    definitions: Iterable[Tool], specs: Iterable[ToolActionSpecV2], *, batches=None,
) -> list[Tool]:
    """Render a small live task projection of the existing authority, never a new catalog."""
    selected = [spec for spec in specs if inline_contract_supported(spec)][:8]
    reads = [spec for spec in selected if host_read_eligible(spec)]

    def pair(spec: ToolActionSpecV2) -> dict[str, Any]:
        return {"tool_id": {"const": spec.tool_id}, "action": {"const": spec.action}}

    def read_params(spec):
        raw = copy.deepcopy(spec.input_schema)
        pages = read_batches(spec, batches)
        if not pages:
            return raw
        return {"oneOf": [
            {"allOf": [raw, {"not": {"required": ["original_batch"]}}]},
            {"type": "object", "required": ["original_batch"], "additionalProperties": False,
             "properties": {"original_batch": {"type": "integer", "minimum": 1, "maximum": len(pages),
                                                "description": "原名单每 100 项一批，按原顺序从 1 开始"}}},
        ]}

    projected = []
    for original in definitions:
        tool = copy.deepcopy(original)
        if tool.name in {"execute_action", "capability_describe"}:
            # Never publish the whole static registry (or the Cartesian product
            # of its tool/action enums). Search remains the full-catalog path.
            for field in ("tool_id", "action"):
                tool.input_schema["properties"][field] = {"type": "string"}
            tool.input_schema.pop("allOf", None)
            if tool.name == "execute_action" and selected:
                if any((spec.tool_id, spec.action) == OFFICE_ACTION for spec in selected):
                    tool.description += " " + WORD_DRAFT_HINT
                if any((spec.tool_id, spec.action) == ("desktop_automation", "computer_observe") for spec in selected):
                    tool.description += (
                        " 仅当任务确实需要查看桌面应用或网页界面（如当前窗口、界面操作）时才观察界面，"
                        "不要用于文件读写、数据查询、账号密码或系统隐私权限设置；没有对应能力时如实说明。"
                        'tool_id="desktop_automation",action="computer_observe",params={"include_controls":true}。'
                        "操作仅在授权内按当前界面进行，操作后重新观察。"
                    )
                tool.input_schema["allOf"] = [
                    {
                        "if": {"required": ["tool_id", "action"], "properties": pair(spec)},
                        "then": {"properties": {
                            "params": copy.deepcopy(spec.input_schema),
                            "schema_digest": {
                                "type": "string",
                                "description": f"{spec.description[:300]} 当前契约摘要：{spec.schema_digest}",
                            },
                        }},
                    }
                    for spec in selected
                ]
        elif tool.name == "execute_read":
            if not reads:
                continue
            tool.input_schema["oneOf"] = [
                {
                    "description": spec.description[:300],
                    "required": ["tool_id", "action", "params"],
                    "properties": {**pair(spec), "params": read_params(spec)},
                }
                for spec in reads
            ]
            tool.description += " 当前可直接读取：" + "、".join(
                f"tool_id={spec.tool_id}, action={spec.action}（{spec.description[:100]}）" for spec in reads
            )
        projected.append(tool)
    return sorted(projected, key=lambda tool: tool.name != "execute_read")
