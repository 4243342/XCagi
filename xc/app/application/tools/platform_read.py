"""Read platform operating facts through the original market authority, not tenant ERP.

Only a live, non-impersonating platform administrator with an actor-bound market
session may discover or execute these fixed read contracts.
"""
from __future__ import annotations

import asyncio
import os
import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode

from app.utils.operational_errors import RECOVERABLE_ERRORS

_MARKET_KEYS = ("total", "pending", "listed", "restricted", "delisted")
_DELIVERY_KEYS = (
    "purchased_accounts", "pending_install", "pending_first_login", "completed",
    "customer_installed_devices", "internal_receipts_excluded", "internal_device_ids_configured",
)
_PRODUCT_FIELDS = ("id", "pkg_id", "name", "version", "artifact", "is_public", "compliance_status")


def platform_read_allowed(context: dict[str, Any], *, resolved_actor: Any = None) -> bool:
    from app.application.admin_control.cron_authority import company_operator
    from app.application.desktop_admin_gate import is_desktop_runtime
    from app.infrastructure.auth.agent_mod_scope import (
        AgentModAuthorizationError,
        _bound_actor,
        company_control_session,
    )
    from app.infrastructure.auth.tenant_context import is_platform_admin

    try:
        if is_desktop_runtime() or context.get("_mod_authorization"):
            return False
        actor = resolved_actor if resolved_actor is not None else _bound_actor(context)
        binding = context.get("_actor_authorization")
        if not isinstance(binding, dict) or not company_control_session(binding):
            return False
        market = binding["market_authorization"]
        tenant = binding.get("execution_tenant_id")
        if tenant:
            # Chat persists a numeric tenant. Keep the original identity for revalidation.
            if type(local := context.get("tenant_id")) is int:
                context = {**context, "tenant_id": str(local)}
            if str(market.get("session_tenant_id")) != tenant or not company_operator(
                context, os.environ.get("XCAGI_COMPANY_READ_OPERATOR")
            ):
                return False
        elif context.get("tenant_id") or not is_platform_admin(actor):
            return False
        owner = market.get("session_owner_id")
        return (
            market.get("account_kind") == "admin"
            and type(owner) is int and owner > 0
            and market.get("account_owner_id") in (None, owner)
            and not binding.get("mod_id")
        )
    except (AgentModAuthorizationError, *RECOVERABLE_ERRORS):
        return False


class ReadFailure(Exception):
    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message
        super().__init__(message)


def _count(value: Any) -> int:
    if type(value) is not int or value < 0:
        raise ReadFailure("platform_read_invalid_receipt", "市场统计回执不完整，不能将缺失数据视为零。")
    return value


def _counts(value: Any, keys: tuple[str, ...]) -> dict[str, int]:
    if not isinstance(value, dict):
        raise ReadFailure("platform_read_invalid_receipt", "市场统计回执缺少统计字段。")
    return {key: _count(value.get(key)) for key in keys}


async def _read(path: str, authorization: str) -> dict[str, Any]:
    from app.fastapi_routes.market_account import _proxy_json

    health = path in {"/api/scheduler/runtime", "/api/admin/duty-graph/health"}
    result = await _proxy_json(
        "GET", path, authorization=authorization, return_error_payload=True,
        sensitive=True, timeout=22.0 if health else 15.0, retries=2 if health else 1,
    )
    if not isinstance(result, dict) or result.get("__proxy_error__") or result.get("success") is False:
        status = result.get("status_code") if isinstance(result, dict) else getattr(result, "status_code", None)
        if status in (401, 403):
            raise ReadFailure("platform_read_permission_denied", "市场管理员登录或授权已失效。")
        raise ReadFailure("platform_read_unavailable", "市场服务查询失败，未取得可信统计。")
    return result


def _execution_host_status() -> dict:
    """Only aggregate metrics for this server process and its host, never task identities."""
    from pathlib import Path

    import psutil

    from app.application.agent_orchestrator.task_dispatcher import get_agent_task_dispatcher

    dispatcher = get_agent_task_dispatcher().snapshot()
    return {
        "source": "execution_host",
        "cpu_percent": psutil.cpu_percent(interval=0.1),
        "memory_percent": psutil.virtual_memory().percent,
        "disk_percent": psutil.disk_usage(Path.cwd().anchor).percent,
        "dispatcher": {
            key: dispatcher[key] for key in ("running", "active_count", "max_workers", "draining")
        },
    }


async def _operations_health(authorization: str) -> dict:
    from app.application.tool_execution_deadline import remaining_invocation_seconds

    # Include the single transport retry in the same deadline for both health ledgers.
    async with asyncio.timeout(remaining_invocation_seconds(45.0)):
        host, runtime, duty = await asyncio.gather(
            asyncio.to_thread(_execution_host_status),
            _read("/api/scheduler/runtime", authorization),
            _read("/api/admin/duty-graph/health", authorization),
        )
    summary = runtime.get("summary")
    changes = duty.get("change_requests")
    status = runtime.get("status")
    if (
        type(runtime.get("ok")) is not bool
        or status != ("healthy" if runtime["ok"] else "degraded")
        or runtime.get("error") or runtime.get("source") == "local"
        or not isinstance(summary, dict) or summary.get("error")
        or not isinstance(runtime.get("jobs"), list)
        or duty.get("ok") is not True or duty.get("source") == "local" or duty.get("error")
        or not isinstance(changes, dict) or changes.get("error")
    ):
        raise ReadFailure("platform_read_invalid_receipt", "自治运行或待审变更的原始统计尚未核实。")
    counts = _counts(summary, ("actionable_failing", "actionable_stale", "actionable_never_run"))
    if runtime["ok"] and any(counts.values()):
        raise ReadFailure("platform_read_invalid_receipt", "自治健康标记与调度账本不一致。")
    failures = [
        {key: job.get(key) for key in ("job_id", "last_error_code")}
        for job in runtime["jobs"] if isinstance(job, dict) and job.get("diagnostic_scope") == "current"
        and job.get("state") == "failing" and isinstance(job.get("job_id"), str) and job["job_id"]
    ]
    return {
        "failed_jobs": failures if len(failures) == counts["actionable_failing"] else None,
        "observed_at": datetime.now(UTC).isoformat(),
        "server": host,
        "autonomy": {"source": "scheduler_runtime", "status": status, **counts},
        "change_requests": {"source": "duty_graph_health", **_counts(changes, ("pending", "failed"))},
    }


async def _market(action: str, params: dict, authorization: str) -> dict:
    query = {"limit": 1} if action == "overview" else {
        "limit": params.get("limit", 20), "offset": params.get("offset", 0),
        "status": params.get("status", ""), "search": params.get("search", ""),
    }
    result = await _read("/api/admin/catalog?" + urlencode(query), authorization)
    counts = _counts(result.get("counts"), _MARKET_KEYS)
    if action == "overview":
        return {"counts": counts, "source": "market_admin_catalog"}
    items = result.get("items")
    if not isinstance(items, list) or any(not isinstance(row, dict) for row in items):
        raise ReadFailure("platform_read_invalid_receipt", "商品目录回执格式无效。")
    return {
        "items": [{key: row[key] for key in _PRODUCT_FIELDS if key in row} for row in items],
        "total": _count(result.get("total")), "counts": counts,
        "offset": query["offset"], "limit": query["limit"], "source": "market_admin_catalog",
    }


async def _delivery(kind: str, authorization: str) -> dict:
    if kind == "custom":
        result = await _read("/api/customer-service/custom-deliveries/statistics?limit=100", authorization)
        stages = result.get("stage_counts")
        if not isinstance(stages, dict) or any(
            key not in {"commerce", "queued", "production", "acceptance", "rework", "delivering", "delivered", "unknown"}
            for key in stages
        ):
            raise ReadFailure("platform_read_invalid_receipt", "定制交付统计回执格式无效。")
        total = _count(result.get("total"))
        sampled = _count(result.get("sampled"))
        stage_counts = {key: _count(value) for key, value in stages.items()}
        if sum(stage_counts.values()) != sampled or sampled > total:
            raise ReadFailure("platform_read_invalid_receipt", "定制交付统计口径不一致。")
        return {"total": total, "sampled": sampled, "stage_counts": stage_counts,
                "stage_counts_complete": sampled == total, "source": "custom_delivery_tickets"}
    result = await _read(f"/api/admin/customer-deliveries/{kind}?limit=1", authorization)
    summary = _counts(result.get("summary"), _DELIVERY_KEYS)
    total = _count(result.get("total"))
    if summary["purchased_accounts"] != total:
        raise ReadFailure("platform_read_invalid_receipt", "交付总数与原始统计不一致。")
    if result.get("summary_scope") != "all_matching_accounts":
        raise ReadFailure("platform_read_invalid_receipt", "交付服务尚未提供全量统计回执，不能把分页当作总数。")
    return {"total": total, "summary": summary, "source": f"{kind}_delivery_accounts"}


async def _enterprise_count(authorization: str) -> int:
    result = await _read("/api/admin/users?limit=1&offset=0&is_enterprise=true", authorization)
    return _count(result.get("total"))


_DELIVERY_SECTION_LABELS = {
    "enterprise_customers": "企业客户数量", "standard": "买断交付", "trial": "体验交付", "custom": "定制交付",
}
_DELIVERY_SECTIONS = tuple(_DELIVERY_SECTION_LABELS)


async def _delivery_overview(params: dict, authorization: str) -> dict:
    sections = params.get("sections", _DELIVERY_SECTIONS)

    async def read_section(section: str):
        try:
            if section == "enterprise_customers":
                return await _enterprise_count(authorization)
            return await _delivery(section, authorization)
        except (ReadFailure, PermissionError, *RECOVERABLE_ERRORS) as exc:
            if isinstance(exc, ReadFailure):
                code, message = exc.code, exc.message
            elif isinstance(exc, PermissionError):
                code, message = "platform_read_permission_denied", "当前平台管理员登录已失效。"
            else:
                code, message = "platform_read_unavailable", "未取得可信统计。"
            raise ReadFailure(code, f"{_DELIVERY_SECTION_LABELS[section]}：{message}") from exc

    values = await asyncio.gather(*(read_section(section) for section in sections))
    return dict(zip(sections, values, strict=True))


def valid_observation(tool: str, action: str, params: dict, output: dict) -> bool:
    """Check a host-bound read against its original sources without another RPC."""
    data = output.get("data")
    if output.get("success") is not True:
        return False
    if (tool, action) == ("tasks", "query"):
        return (
            isinstance(data, list) and len(data) == output.get("count")
            and all(isinstance(row, dict) and row.get("task_id") and row.get("status") for row in data)
        )
    if not isinstance(data, dict):
        return False
    try:
        if (tool, action) == ("market", "overview"):
            _counts(data.get("counts"), _MARKET_KEYS)
            return data.get("source") == "market_admin_catalog"
        if (tool, action) == ("market", "operations_health"):
            autonomy = data["autonomy"]
            _counts(autonomy, ("actionable_failing", "actionable_stale", "actionable_never_run"))
            _counts(data["change_requests"], ("failed", "pending"))
            return (
                data["server"]["source"] == "execution_host"
                and autonomy["source"] == "scheduler_runtime"
                and autonomy["status"] in ("healthy", "degraded")
                and data["change_requests"]["source"] == "duty_graph_health"
                and bool(data.get("observed_at"))
            )
        if (tool, action) == ("delivery", "overview"):
            if not data or set(data) != set(params.get("sections", _DELIVERY_SECTIONS)):
                return False
            for key, value in data.items():
                if key == "enterprise_customers":
                    _count(value)
                else:
                    _count(value["total"])
                    source = "custom_delivery_tickets" if key == "custom" else f"{key}_delivery_accounts"
                    if value["source"] != source:
                        return False
            return True
    except (KeyError, TypeError, ReadFailure):
        return False
    return False


_MARKET_COUNTERS = {
    "市场商品总数": "total", "商品总数": "total", "在架数量": "listed",
    "在架商品数": "listed", "在架数": "listed",
}
_DELIVERY_COUNTERS = {"企业客户数", "交付订单数", "购买交付", "购买交付数"}


def dashboard_count_labels(request: str) -> list[str]:
    match = re.fullmatch(
        r"(?:请)?(?:帮我)?(?:查询|查一下|查下|列出|查看)?(?:当前|现在|实时)?(?:的)?"
        r"(?P<fields>[^。！？；\n]{1,100}?)(?:[，,]?(?:并)?(?:请)?(?:直接|只需|仅)?(?:列出|返回|给出)数字)?[。？?]?",
        request.strip(),
    )
    if not match:
        return []
    labels = [name.strip() for name in re.split(r"[、，,和及/]", match["fields"])]
    fields = set(labels)
    supported = _MARKET_COUNTERS.keys() | _DELIVERY_COUNTERS
    return labels if len(fields) == len(labels) and fields <= supported else []


def dashboard_count_goals(request: str, rows: list[dict], output: str, span_id: str) -> list[dict]:
    """Only compare a complete list of counters. Free prose needs semantic review."""
    from app.domain.task_lifecycle.agent_runtime_results import receipt_verified

    labels = dashboard_count_labels(request)
    if not labels or not 1 <= len(rows) <= 2:
        return []
    values: dict[str, tuple[int, str]] = {}
    seen = set()
    for row in rows:
        tool = row.get("tool_id")
        if (
            tool not in ("market", "delivery") or tool in seen or row.get("action") != "overview"
            or row.get("read_only") is not True or not receipt_verified(row)
        ):
            return []
        seen.add(tool)
        calls = row["receipt"].get("tool_calls")
        if not isinstance(calls, list) or len(calls) != 1 or not isinstance(calls[0], dict):
            return []
        call = calls[0]
        result = call.get("output")
        if (
            (call.get("tool_id"), call.get("action"), call.get("status")) != (tool, "overview", "completed")
            or call.get("params") != row.get("params") or not isinstance(result, dict)
            or not valid_observation(tool, "overview", row["params"], result)
        ):
            return []
        data = result["data"]
        child = row["child_run_id"]
        if tool == "market":
            for label, key in _MARKET_COUNTERS.items():
                values[label] = (data["counts"][key], child)
        else:
            if "standard" in data:
                values["购买交付"] = values["购买交付数"] = (data["standard"]["total"], child)
            if "enterprise_customers" in data:
                values["企业客户数"] = (data["enterprise_customers"], child)
            kinds = ("standard", "trial", "custom")
            if all(kind in data for kind in kinds):
                values["交付订单数"] = (sum(data[kind]["total"] for kind in kinds), child)
    if not all(name in values for name in labels):
        return []
    if output.strip() != "\n".join(f"{name}：{values[name][0]}" for name in labels):
        return []
    return [
        {
            "goal_id": f"counter_{i}", "source_id": "request", "source": name,
            "source_span_ids": [span_id], "kind": "read", "status": "satisfied",
            "reason": f"{name}与原始统计回执一致。", "evidence_ids": [values[name][1]],
        }
        for i, name in enumerate(labels, 1)
    ]


async def execute_platform_read(tool_id: str, action: str, params: dict, context: dict) -> dict:
    from app.application.agent_orchestrator.tool_permission import actor_tool_denial
    from app.application.agent_orchestrator.tool_spec import validate_tool_call
    from app.application.market_llm.authentication import authenticated_agent_session_id
    from app.fastapi_routes.market_account import _auth_header, resolve_valid_market_access_token

    if (tool_id, action) not in {
        ("market", "overview"), ("market", "catalog_query"), ("market", "operations_health"),
        ("delivery", "overview"),
        ("delivery", "standard_query"), ("delivery", "trial_query"), ("delivery", "custom_query"),
    }:
        return {"success": False, "error_code": "capability_not_found", "message": "未知平台读取能力。"}
    validation = validate_tool_call(tool_id, action, params)
    if not validation.ok:
        return {"success": False, "error_code": validation.error_code, "message": validation.message}
    try:
        denial = actor_tool_denial(tool_id, action, context, params)
        if denial is not None:
            return {"success": False, "error_code": "platform_read_permission_denied",
                    "message": "仅当前已登录的平台管理员可查询平台经营数据。"}
        sid = authenticated_agent_session_id(context)
        token = await resolve_valid_market_access_token(sid, allow_latest=False)
        authorization = _auth_header(token or "")
        if not authorization or not platform_read_allowed(context):
            raise ReadFailure("platform_read_permission_denied", "当前平台管理员会话未绑定有效市场授权。")
        if (tool_id, action) == ("market", "operations_health"):
            data = await _operations_health(authorization)
        elif tool_id == "market":
            data = await _market(action, params, authorization)
        elif action == "overview":
            data = await _delivery_overview(params, authorization)
        else:
            data = await _delivery(action.removesuffix("_query"), authorization)
        if not platform_read_allowed(context):
            raise ReadFailure("platform_read_permission_denied", "读取期间账号授权发生变化。")
        return {"success": True, "data": data}
    except ReadFailure as exc:
        return {"success": False, "error_code": exc.code, "message": exc.message}
    except PermissionError:
        return {"success": False, "error_code": "platform_read_permission_denied",
                "message": "当前平台管理员登录已失效。"}
    except RECOVERABLE_ERRORS:
        return {"success": False, "error_code": "platform_read_unavailable",
                "message": "市场数据暂不可读，未取得可信统计。"}
