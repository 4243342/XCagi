"""Enterprise XiaoC delegation to the current account's authorized AI employees.

The tool projects the same entitlement and execution boundary as
``POST /api/employees/{employee_id}/execute`` so XiaoC cannot execute an
employee the signed-in account cannot already run in the workbench.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any
from urllib.parse import quote

from starlette.concurrency import run_in_threadpool

from modstore_server.operational_errors import RECOVERABLE_ERRORS
from modstore_server.services.employee import (
    ManagementDispatchRequired,
    get_default_employee_client,
    require_store_execution_id,
)

logger = logging.getLogger(__name__)

EMPLOYEE_TOOL_NAME = "delegate_employee"
EMPLOYEE_TOOL_NAMES = frozenset({EMPLOYEE_TOOL_NAME})
RECEIPT_PREFIX = "employee-butler:"
_MAX_TASK_CHARS = 12_000
_MAX_REPLY_CHARS = 4_000
_MAX_MESSAGE_CHARS = 400
_MAX_TOOL_EMPLOYEES = 80
_FAILED_OUTPUT_STATUSES = {"failed", "error", "blocked", "cancelled", "rejected", "timeout"}


def enterprise_delegate_eligible(user: Any) -> bool:
    return (
        user is not None
        and getattr(user, "is_enterprise", False) is True
        and getattr(user, "is_admin", False) is not True
        and getattr(user, "deleted_at", None) is None
        and getattr(user, "is_active", True) is not False
    )


def _short_text(value: Any, limit: int) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    return text[:limit]


def authorized_employees(db: Any, user: Any) -> list[dict[str, str]]:
    """Return executable store employees for this account, in catalog order."""
    if not enterprise_delegate_eligible(user) or db is None:
        return []
    user_id = getattr(user, "id", None)
    if not isinstance(user_id, int) or user_id <= 0:
        return []
    try:
        from modstore_server.employee_api_support import (
            _annotate_employee_list_row,
            _employee_id_from_list_row,
        )
        from modstore_server.employee_executor import list_employees as list_employees_exec
        from modstore_server.employee_runtime import accessible_employee_pack_ids

        rows = [_annotate_employee_list_row(row) for row in list_employees_exec()]
        candidates: list[tuple[str, dict[str, Any]]] = []
        for row in rows:
            employee_id = _employee_id_from_list_row(row)
            if not employee_id:
                continue
            if row.get("is_duty_employee") or not row.get("is_store_employee"):
                continue
            if str(row.get("compliance_status") or "").lower() == "delisted":
                continue
            candidates.append((employee_id, row))
        if not candidates:
            return []
        visible = accessible_employee_pack_ids(
            db, user_id, (employee_id for employee_id, _ in candidates), execute=True
        )
    except RECOVERABLE_ERRORS:
        logger.warning("enterprise XiaoC employee catalog unavailable", exc_info=True)
        return []
    employees: list[dict[str, str]] = []
    seen: set[str] = set()
    for employee_id, row in candidates:
        if employee_id not in visible:
            continue
        try:
            require_store_execution_id(employee_id)
        except ManagementDispatchRequired:
            continue
        key = employee_id.strip().lower()
        if key in seen:
            continue
        seen.add(key)
        employees.append(
            {
                "employee_id": employee_id,
                "name": _short_text(row.get("name") or row.get("label") or employee_id, 80)
                or employee_id,
                "description": _short_text(row.get("description") or row.get("summary") or "", 140),
            }
        )
    return employees


def _employees_for_tool(employees: list[dict[str, str]]) -> list[dict[str, str]]:
    if len(employees) <= _MAX_TOOL_EMPLOYEES:
        return employees
    trimmed = [dict(item) for item in employees[:_MAX_TOOL_EMPLOYEES]]
    trimmed[0]["note"] = f"另有 {len(employees) - _MAX_TOOL_EMPLOYEES} 个已授权员工未列出"
    return trimmed


def _delegate_tool(employees: list[dict[str, str]]) -> dict[str, Any]:
    ids = [item["employee_id"] for item in employees]
    catalog = json.dumps(_employees_for_tool(employees), ensure_ascii=False)
    return {
        "type": "function",
        "function": {
            "name": EMPLOYEE_TOOL_NAME,
            "description": (
                "把明确的业务任务交给当前企业已授权的 AI 员工执行。"
                "根据用户需求和可用员工列表自行选择最合适的 employee_id，"
                "把用户给出的业务信息、输入和期望产出完整写进 task。"
                "只在用户明确要求完成或处理某项任务时调用；普通闲聊、能力咨询或平台操作不要调用。"
                "可用员工（JSON）：" + catalog
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "employee_id": {
                        "type": "string",
                        "enum": ids,
                        "description": "选中的 AI 员工 ID，只能从可用员工列表中选择",
                    },
                    "task": {
                        "type": "string",
                        "description": "交给该员工的完整任务说明，包含用户已给出的业务信息、输入数据和期望产出",
                    },
                },
                "required": ["employee_id", "task"],
            },
        },
    }


async def employee_delegate_tools_for_user(user: Any, db: Any = None) -> list[dict[str, Any]]:
    if not enterprise_delegate_eligible(user):
        return []
    employees = authorized_employees(db, user)
    if not employees:
        return []
    return [_delegate_tool(employees)]


def employee_delegate_context(user: Any, db: Any = None) -> str:
    if not enterprise_delegate_eligible(user):
        return ""
    employees = authorized_employees(db, user)
    if not employees:
        return (
            "【企业 AI 员工委派】当前账号没有已授权的 AI 员工。"
            "用户要求完成业务任务时，如实说明需要先在 AI 市场购买或授权员工，"
            "可引导到 /market/ 浏览，不要编造员工或执行结果。"
        )
    lines = [
        "【企业 AI 员工委派】你可以在企业端小C里把用户的业务任务交给本企业已授权的 AI 员工执行。",
        "用户明确提出要完成、处理或生成某项业务任务时，从下方可用员工中自主选择最匹配的一位，"
        "调用 delegate_employee 工具并把任务说明写完整；不要自称 AI 员工，也不要自己编造办理结果。",
        "只有 delegate_employee 的工具回执才代表员工已处理；普通咨询、闲聊或平台操作照常直接回答，不必调用。",
        "可用 AI 员工（JSON）：",
        json.dumps(_employees_for_tool(employees), ensure_ascii=False),
    ]
    return "\n".join(lines)


def _receipt_id(request_id: str, index: int) -> str:
    base = _short_text(request_id, 120) or "local"
    return f"{RECEIPT_PREFIX}{base}:{index}"


def _rejected(
    receipt_id: str,
    message: str,
    *,
    employee_id: str = "",
    employee_name: str = "",
) -> dict[str, Any]:
    return {
        "request_id": receipt_id,
        "success": False,
        "execution_state": "rejected",
        "employee_id": employee_id,
        "employee_name": employee_name,
        "message": _short_text(message, _MAX_MESSAGE_CHARS),
    }


def _text_from_value(value: Any, depth: int = 0) -> str:
    if depth > 3:
        return ""
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return ""
        if text[:1] in "{[" and len(text) < 200_000:
            try:
                parsed = json.loads(text)
            except (ValueError, TypeError):
                return text
            inner = _text_from_value(parsed, depth + 1)
            if inner:
                return inner
        return text
    if isinstance(value, dict):
        for key in (
            "answer",
            "summary",
            "text",
            "content",
            "markdown",
            "message",
            "output",
            "result",
            "reply",
        ):
            if key in value:
                text = _text_from_value(value.get(key), depth + 1)
                if text:
                    return text
        return ""
    if isinstance(value, list):
        parts = [_text_from_value(item, depth + 1) for item in value]
        return "\n\n".join(part for part in parts if part)
    return ""


def _sanitize_downloads(result: dict[str, Any]) -> list[dict[str, str]]:
    raw = result.get("output_downloads")
    if not isinstance(raw, list):
        return []
    downloads: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for item in raw[:10]:
        if not isinstance(item, dict):
            continue
        job_id = str(item.get("job_id") or "").strip()
        filename = str(item.get("filename") or "").strip()
        if not re.fullmatch(r"[0-9a-fA-F]{16,64}", job_id):
            continue
        if not filename or "/" in filename or "\\" in filename:
            continue
        if Path(filename).name != filename:
            continue
        key = (job_id, filename)
        if key in seen:
            continue
        seen.add(key)
        downloads.append(
            {
                "job_id": job_id,
                "filename": filename,
                "label": _short_text(item.get("label") or filename, 80) or filename,
            }
        )
    return downloads


def _summarize_employee_result(result: Any) -> dict[str, Any]:
    """Project an employee runtime result into a bounded, user-visible receipt."""
    if isinstance(result, str):
        text = result.strip()
        if text:
            return {
                "success": True,
                "execution_state": "completed",
                "reply_text": text,
                "output_downloads": [],
                "message": "",
            }
        return {
            "success": False,
            "execution_state": "failed",
            "reply_text": "",
            "output_downloads": [],
            "message": "员工没有返回结果。",
        }
    if not isinstance(result, dict):
        return {
            "success": False,
            "execution_state": "failed",
            "reply_text": "",
            "output_downloads": [],
            "message": "员工返回了无法识别的结果。",
        }
    raw_outputs = result.get("outputs")
    outputs: list[Any] = raw_outputs if isinstance(raw_outputs, list) else []
    texts: list[str] = []
    errors: list[str] = []
    for output in outputs:
        if not isinstance(output, dict):
            text = _text_from_value(output)
            if text:
                texts.append(text)
            continue
        status = str(output.get("status") or "").strip().lower()
        failed = (
            output.get("ok") is False
            or bool(output.get("error"))
            or bool(output.get("blocked"))
            or status in _FAILED_OUTPUT_STATUSES
        )
        text = _text_from_value(
            {
                key: output.get(key)
                for key in (
                    "answer",
                    "summary",
                    "output",
                    "text",
                    "content",
                    "message",
                    "result",
                )
                if key in output
            }
        )
        if failed:
            errors.append(
                _short_text(
                    output.get("error") or text or output.get("status") or "员工动作执行失败",
                    _MAX_MESSAGE_CHARS,
                )
            )
            continue
        if text:
            texts.append(text)
    reconciliation = bool(
        result.get("requires_reconciliation") or result.get("reconciliation_required")
    )
    top_failed = (
        result.get("ok") is False
        or bool(result.get("blocked_by_life_policy"))
        or str(result.get("status") or "").strip().lower() in _FAILED_OUTPUT_STATUSES
    )
    if not texts:
        top_text = _text_from_value(
            {
                key: result.get(key)
                for key in (
                    "answer",
                    "summary",
                    "text",
                    "message",
                    "final_output",
                    "output",
                    "result",
                )
                if key in result
            }
        )
        if top_text:
            texts.append(top_text)
    if not texts and not errors and not top_failed and not reconciliation:
        human = _text_from_value(result.get("human_report"))
        if human:
            texts.append(human)
    downloads = _sanitize_downloads(result)
    if reconciliation:
        return {
            "success": False,
            "execution_state": "unknown",
            "requires_reconciliation": True,
            "reply_text": "",
            "output_downloads": downloads,
            "message": "员工执行结果需要核对，请先核对员工任务记录，再决定是否重试。",
        }
    if top_failed or errors:
        message = (
            "; ".join(part for part in errors if part)
            or _short_text(result.get("error"), _MAX_MESSAGE_CHARS)
            or "员工执行失败，请稍后重试。"
        )
        return {
            "success": False,
            "execution_state": "failed",
            "reply_text": "",
            "output_downloads": downloads,
            "message": _short_text(message, _MAX_MESSAGE_CHARS),
        }
    if not outputs and not texts:
        declared_ok = result.get("ok") is True or str(result.get("status") or "").lower() in {
            "ok",
            "success",
            "completed",
        }
        if not declared_ok:
            return {
                "success": False,
                "execution_state": "failed",
                "reply_text": "",
                "output_downloads": downloads,
                "message": "员工没有返回可确认的结果。",
            }
    reply_text = "\n\n".join(dict.fromkeys(t.strip() for t in texts if t.strip()))
    if not reply_text:
        reply_text = "员工已完成任务，但没有返回文字结果。"
    if len(reply_text) > _MAX_REPLY_CHARS:
        reply_text = (
            reply_text[:_MAX_REPLY_CHARS].rstrip() + f"\n…（已截断，原文约 {len(reply_text)} 字符）"
        )
    return {
        "success": True,
        "execution_state": "completed",
        "reply_text": reply_text,
        "output_downloads": downloads,
        "message": "",
    }


def _publish_execution_event(
    employee_id: str,
    user_id: int,
    task: str,
    result: Any,
    failure: str | None,
) -> None:
    try:
        from modstore_server import webhook_dispatcher
        from modstore_server.eventing.contracts import EMPLOYEE_EXECUTION_COMPLETED

        summary: Any = ""
        if isinstance(result, dict):
            summary = {
                key: result.get(key)
                for key in ("status", "ok", "duration_ms", "tokens_used")
                if key in result
            }
        elif isinstance(result, str):
            summary = result[:512]
        webhook_dispatcher.publish_event(
            EMPLOYEE_EXECUTION_COMPLETED,
            aggregate_id=str(employee_id),
            data={
                "employee_id": employee_id,
                "user_id": int(user_id),
                "task": task[:256],
                "status": "failure" if failure else "success",
                "error": failure or "",
                "result_summary": summary,
            },
            source="modstore-xiaoc-employee-delegate",
        )
    except RECOVERABLE_ERRORS:
        pass


async def employee_delegate_receipt(
    user: Any,
    db: Any,
    name: str,
    args: Any,
    *,
    request_id: str = "",
    index: int = 0,
) -> dict[str, Any]:
    receipt_id = _receipt_id(request_id, index)
    if name not in EMPLOYEE_TOOL_NAMES:
        return _rejected(receipt_id, "未知的员工委派工具。")
    if not enterprise_delegate_eligible(user):
        return _rejected(receipt_id, "当前账号不支持 AI 员工委派。")
    if db is None:
        return _rejected(receipt_id, "员工委派服务暂不可用。")
    payload = args if isinstance(args, dict) else {}
    employee_id = str(payload.get("employee_id") or "").strip()
    task = str(payload.get("task") or "").strip()
    if not employee_id:
        return _rejected(receipt_id, "请指定要调用的 AI 员工。")
    if not task:
        return _rejected(receipt_id, "请补充要交给 AI 员工的任务说明。")
    if len(task) > _MAX_TASK_CHARS:
        return _rejected(receipt_id, f"任务说明过长（上限 {_MAX_TASK_CHARS} 字）。")
    employees = authorized_employees(db, user)
    matched = next(
        (item for item in employees if item["employee_id"].lower() == employee_id.lower()),
        None,
    )
    if matched is None:
        return _rejected(receipt_id, "该 AI 员工未授权或当前账号不可用。")
    resolved_id = matched["employee_id"]
    employee_name = matched["name"]
    try:
        require_store_execution_id(resolved_id)
    except ManagementDispatchRequired:
        return _rejected(receipt_id, "该员工仅管理端可用。", employee_id=resolved_id)
    from modstore_server.employee_api_support import _user_may_execute_employee_pack

    if not _user_may_execute_employee_pack(db, int(user.id), resolved_id):
        return _rejected(
            receipt_id,
            "您无权执行该员工，请先购买或订阅套餐。",
            employee_id=resolved_id,
            employee_name=employee_name,
        )
    failure: str | None = None
    try:
        result = await run_in_threadpool(
            get_default_employee_client().execute_task,
            employee_id=resolved_id,
            task=task,
            input_data={},
            user_id=int(user.id),
        )
    except ManagementDispatchRequired as exc:
        return _rejected(
            receipt_id,
            str(exc.detail) if isinstance(exc.detail, str) else str(exc),
            employee_id=resolved_id,
            employee_name=employee_name,
        )
    except RECOVERABLE_ERRORS as exc:
        failure = str(exc)
        result = None
    _publish_execution_event(resolved_id, int(user.id), task, result, failure)
    if failure is not None:
        return {
            "request_id": receipt_id,
            "success": False,
            "execution_state": "unknown",
            "requires_reconciliation": True,
            "employee_id": resolved_id,
            "employee_name": employee_name,
            "message": "员工执行结果未确认，请先核对员工任务记录，勿重复提交。",
        }
    summary = _summarize_employee_result(result)
    receipt: dict[str, Any] = {
        "request_id": receipt_id,
        "success": summary["success"],
        "execution_state": summary["execution_state"],
        "employee_id": resolved_id,
        "employee_name": employee_name,
        "message": summary["message"],
    }
    if summary.get("requires_reconciliation"):
        receipt["requires_reconciliation"] = True
    if summary["success"]:
        receipt["reply_text"] = summary["reply_text"]
        receipt["output_downloads"] = summary["output_downloads"]
    return receipt


def format_employee_receipt_brief(result: dict[str, Any]) -> str:
    employee_name = _short_text(result.get("employee_name"), 60)
    if result.get("success") is True:
        lines = [f"【AI 员工「{employee_name or 'AI 员工'}」已处理】"]
        lines.append(str(result.get("reply_text") or "员工已完成任务。").strip())
        downloads = result.get("output_downloads") or []
        if isinstance(downloads, list) and downloads:
            lines.append("可下载产出：")
            for item in downloads:
                if not isinstance(item, dict):
                    continue
                job_id = str(item.get("job_id") or "")
                filename = str(item.get("filename") or "")
                label = _short_text(item.get("label") or filename, 80)
                if not job_id or not filename:
                    continue
                url = f"/api/employees/downloads/{job_id}/{quote(filename)}"
                lines.append(f"- [{label}]({url})")
        return "\n".join(lines)
    reason = str(result.get("message") or "员工未能完成该任务").strip()
    if employee_name:
        return f"AI 员工「{employee_name}」未完成：{reason}"
    return f"未执行员工委派：{reason}"
