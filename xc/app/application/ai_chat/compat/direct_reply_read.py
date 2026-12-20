"""Foreground platform read observation, fact formatting, and analysis reply helpers."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable

from httpx import TimeoutException
from openai import APIError

from app.application.ai_chat.compat.models import XcagiCompatChatBody
from app.infrastructure.persona.llm_client_adapter import PersonaLlmClient
from app.utils.operational_errors import RECOVERABLE_ERRORS

from .direct_reply_analysis import (
    _ANALYSIS_SYSTEM_PROMPT,
    _OPEN_ANALYSIS_RE,
    _derived_metrics,
    _deterministic_read_answer,
    _requires_read_answer,
)
from .protocols import Context, Payload

_HISTORY_CHARS = 500

logger = logging.getLogger(__name__)


def _payload(reply: str) -> Payload:
    from .reply_payload import _xcagi_compat_reply_payload

    payload = _xcagi_compat_reply_payload(reply)
    data = payload.get("data")
    data = data if isinstance(data, dict) else {}
    data.update(action="chat_reply", lane="direct", model_called=True)
    payload["data"] = data
    payload["message"] = reply
    return payload


def _failure(text: str, code: str, *, lane: str = "direct_read") -> Payload:
    payload = _payload(text)
    payload.update(success=False, execution_state="failed", error_code=code)
    payload["data"].update(lane=lane, error_code=code)
    return payload


def _format_requested(message: str) -> bool:
    text = str(message or "").casefold()
    return "json" in text or any(
        hint in message
        for hint in (
            "严格",
            "只输出",
            "只报",
            "只告诉",
            "只回答",
            "只给",
            "不要多余",
            "不要任何",
            "不要解释",
            "只包含",
        )
    )


def _facts(rows: dict, reads: dict) -> str:
    lines = []
    for key, data in rows.items():
        if "error_code" in data:
            lines.append(f"{reads[key][2]}：{data['message']}")
        elif key == "runtime":
            state = "验收已通过" if data["qualified"] else "尚未通过验收"
            lines.append(
                f"当前任务模型是 {data['model']}（供应商 {data['vendor']}），{state}。"
                "这是平台的模型标识，不能据此确定底层模型的具体代际。"
            )
        elif key == "market":
            counts = data["counts"]
            lines.append(
                f"商品总数 {counts['total']}，在架 {counts['listed']}，待审 {counts['pending']}，"
                f"受限 {counts['restricted']}，下架 {counts['delisted']}。"
            )
        elif key == "enterprise_customers":
            lines.append(f"企业客户 {data[key]} 位。")
        elif key == "delivery":
            lines.append(
                f"企业客户 {data['enterprise_customers']}，购买交付 {data['standard']['total']}，"
                f"体验交付 {data['trial']['total']}，定制工单 {data['custom']['total']}。"
            )
        elif key == "health":
            server, jobs = data["server"], data["autonomy"]
            lines.append(
                f"服务器 CPU {server['cpu_percent']}%，内存 {server['memory_percent']}%，磁盘 {server['disk_percent']}%。"
            )
            state = "健康" if jobs["status"] == "healthy" else "降级"
            lines.append(
                f"自治调度{state}，失败 {jobs['actionable_failing']}，停摆 {jobs['actionable_stale']}，"
                f"未运行 {jobs['actionable_never_run']}，待审变更 {data['change_requests']['pending']}。"
            )
            if data["failed_jobs"] is None:
                lines.append("失败作业明细不完整。")
            for job in data["failed_jobs"] or []:
                lines.append(f"{job['job_id']}（{job['last_error_code'] or '未记录错误码'}）")
        else:
            lines.append(f"当前账号最近 {data['checked']} 个任务中失败 {len(data['failed'])} 个。")
            for task in data["failed"]:
                lines.append(f"{task['task_id']}（{task['error'] or '未记录错误码'}）")
    return "\n".join(lines)


async def _observe(key: str, context: Context, reads: dict) -> dict:
    from app.application.tools.platform_read import execute_platform_read, valid_observation
    from app.application.tools.tasks import query_tasks

    tool, action, label = reads[key]
    params = {"sections": [key]} if key == "enterprise_customers" else {}
    failure: dict = {}
    for attempt in range(2):
        failure = {}
        try:
            if key == "runtime":
                from app.application.agent_runtime.configuration import get_account_runtime_status

                owner = str(context.get("local_user_id") or context["user_id"])
                status = await asyncio.to_thread(get_account_runtime_status, owner, for_task=True)
                route = status["route"]
                return {
                    "model": route["model"],
                    "vendor": route["upstream_vendor"],
                    "qualified": status["qualification"] == "passed",
                }
            if key == "tasks":
                result = await asyncio.to_thread(query_tasks, action, {}, context)
            else:
                result = await execute_platform_read(tool, action, params, context)
            if not valid_observation(tool, action, params, result):
                failure = {
                    "error_code": result.get("error_code") or "invalid_observation",
                    "message": result.get("message") or f"{label}未返回完整数据，请稍后重试。",
                }
            else:
                data = result["data"]
                if key == "tasks":
                    return {
                        "checked": len(data),
                        "verified": sum(
                            row["status"] == "completed"
                            and (row.get("execution") is None or row["execution"].get("state") in {"completed", "succeeded"})
                            and (row.get("result_verification") or {}).get("status") == "verified"
                            and row["result_verification"].get("accepted") is True
                            for row in data
                        ),
                        "failed": [
                            {
                                "task_id": row["task_id"],
                                "error": (row.get("execution") or {}).get("last_error_code"),
                            }
                            for row in data
                            if row["status"] == "failed"
                            or (row.get("execution") or {}).get("state") == "failed"
                        ],
                    }
                return data
        except (TimeoutError, TimeoutException):
            failure = {
                "error_code": "platform_read_timeout",
                "message": "接口长时间未响应，请稍后重试。",
            }
        except (RuntimeError, *RECOVERABLE_ERRORS) as exc:
            logger.warning(
                "foreground read failed tool=%s.%s error=%s", tool, action, type(exc).__name__
            )
            failure = {
                "error_code": type(exc).__name__,
                "message": f"{label}接口读取失败，请稍后重试。",
            }
        if attempt == 0:
            logger.info("foreground read retrying once tool=%s.%s", tool, action)
    return failure


async def _read_reply(
    body: XcagiCompatChatBody,
    context: Context,
    decision: dict,
    on_read: Callable[[str], None] | None,
    reads: dict,
    *,
    history: list[dict[str, str]] | None = None,
    observe=None,
) -> Payload:
    from app.application.tools.platform_read import platform_read_allowed

    keys = dict.fromkeys(decision["queries"])
    if "delivery" in keys:
        keys.pop("enterprise_customers", None)

    async def default_observe(key: str, ctx: Context) -> dict:
        return await _observe(key, ctx, reads)

    observe_fn = observe or default_observe

    async def read(key: str) -> tuple[str, dict]:
        result = await observe_fn(key, context)
        if on_read:
            state = "查询失败" if "error_code" in result else "已返回"
            on_read(f"{reads[key][2]}{state}")
        return key, result

    if on_read:
        on_read("正在读取" + "、".join(reads[key][2] for key in keys))
    rows = dict(await asyncio.gather(*(read(key) for key in keys)))
    if not await asyncio.to_thread(platform_read_allowed, context):
        return _failure("登录授权已变化，请重新登录后查询。", "platform_read_permission_denied")
    text = _facts(rows, reads)
    error = next((row["error_code"] for row in rows.values() if "error_code" in row), None)
    format_requested = _format_requested(body.message)
    if not error and format_requested:
        try:
            response = await PersonaLlmClient(temperature=0.0, max_tokens=512).chat_completion(
                [
                    {
                        "role": "system",
                        "content": "只根据给定的实时读数和原始数据回答，并严格遵守用户要求的输出格式。"
                        "要求 JSON 就整条只输出可解析的 JSON；要求只报指定数字或字段就只输出那些内容，"
                        "不加解释、标题、代码块或额外统计。不得改动数字。",
                    },
                    {
                        "role": "user",
                        "content": body.message
                        + "\n实时读数：\n"
                        + text
                        + "\n原始数据："
                        + json.dumps(rows, ensure_ascii=False),
                    },
                ]
            )
            formatted = response["choices"][0]["message"]["content"]
            if isinstance(formatted, str) and formatted.strip():
                text = formatted.strip()
        except (APIError, RuntimeError, KeyError, IndexError, TypeError, *RECOVERABLE_ERRORS):
            pass
    if not error:
        direct_answer = None if format_requested else _deterministic_read_answer(body.message, rows)
        open_analysis = bool(_OPEN_ANALYSIS_RE.search(str(body.message or "")))
        wants_analysis = (not format_requested) and (
            bool(decision.get("analysis")) or _requires_read_answer(body.message)
        )
        if (
            direct_answer
            and not open_analysis
            and not (decision.get("analysis") and "health" in rows)
        ):
            text += "\n\n" + direct_answer
        elif wants_analysis:
            derived = _derived_metrics(rows)
            analysis_messages: list[dict[str, str]] = [
                {"role": "system", "content": _ANALYSIS_SYSTEM_PROMPT},
            ]
            for item in list(history or [])[-4:]:
                if not isinstance(item, dict):
                    continue
                content = str(item.get("content") or "").strip()
                if not content:
                    continue
                role = "assistant" if str(item.get("role") or "") == "assistant" else "user"
                analysis_messages.append({"role": role, "content": content[:_HISTORY_CHARS]})
            user_content = body.message + "\n观测：" + json.dumps(rows, ensure_ascii=False)
            if derived:
                user_content += "\n已核验计算：" + json.dumps(derived, ensure_ascii=False)
            analysis_messages.append({"role": "user", "content": user_content})
            try:
                response = await PersonaLlmClient(temperature=0.0, max_tokens=8192).chat_completion(
                    analysis_messages
                )
                choice = response["choices"][0]
                analysis = choice["message"]["content"]
                if not isinstance(analysis, str) or not analysis.strip():
                    raise ValueError("empty analysis")
                text += "\n\n" + analysis.strip()
                if choice.get("finish_reason") == "length":
                    text += "\n分析达到模型输出上限，末尾内容未生成完整。"
                    error = "analysis_truncated"
            except (APIError, RuntimeError, KeyError, IndexError, TypeError, *RECOVERABLE_ERRORS):
                if direct_answer:
                    text += "\n\n" + direct_answer
                text += "\n分析模型未能完成答复，以上为本次实时读数。"
                error = "analysis_unavailable"
            if not await asyncio.to_thread(platform_read_allowed, context):
                return _failure("登录授权已变化，请重新登录后查询。", "platform_read_permission_denied")
    payload = _failure(text, error) if error else _payload(text)
    payload["data"].update(lane="direct_read", read_sources=list(keys))
    return payload
