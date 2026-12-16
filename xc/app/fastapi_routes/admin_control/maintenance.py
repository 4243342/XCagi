"""One authenticated target for loop reads and commands; never replay on another host."""

from __future__ import annotations

import json
import os
import re
from typing import Any
from urllib.parse import parse_qs, urlsplit

from fastapi import Body, Query, Request
from fastapi.responses import JSONResponse

from app.application.admin_control.protocols import AdminGate, AdminResult, ErrorPolicy, MarketProxy


def _confirmed_run(payload: object) -> bool:
    if not isinstance(payload, dict):
        return False
    receipt = payload.get("result", payload)
    if not isinstance(receipt, dict):
        return False
    if any(node.get(flag) is False for node in (payload, receipt) for flag in ("ok", "success")):
        return False
    run_id = receipt.get("run_id")
    if not isinstance(run_id, str) or not run_id.strip():
        return False
    if receipt.get("status") == "completed":
        return True
    policy = receipt.get("policy_decision")
    if (
        receipt.get("status") != "completed_merged"
        or not isinstance(policy, dict)
        or policy.get("action") != "auto_merged_low_risk"
    ):
        return False
    merge = policy.get("merge_result")
    if not isinstance(merge, dict) or merge.get("ok") is not True or merge.get("merge_requested"):
        return False
    commit = merge.get("merge_commit_sha")
    return (
        isinstance(commit, str)
        and re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", commit) is not None
        and bool(commit.strip("0"))
    )


def _maintenance_run_response(payload: AdminResult) -> AdminResult:
    body = payload
    if isinstance(payload, JSONResponse):
        if not 200 <= payload.status_code < 300:
            return payload
        body = json.loads(bytes(payload.body))
    if _confirmed_run(body):
        return payload
    return JSONResponse(
        {
            "ok": False,
            "code": "maintenance_run_unconfirmed",
            "message": "未取得有效的维护运行回执，请核对原任务状态；不要自动重发。",
            "result": body,
        },
        status_code=409,
    )


class SelfMaintenance:
    def __init__(self, *, errors: ErrorPolicy, proxy: MarketProxy, gate: AdminGate) -> None:
        self._errors, self._proxy, self._gate = errors, proxy, gate

    async def _self_maintenance_local_or_proxy(
        self,
        request: Request,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
    ):
        prefix = "/api/ops/self-maintenance/"
        if not path.startswith(prefix):
            return None
        denied = self._gate(request)
        if denied is not None:
            return denied
        # Cloud is the default. Local runs require an explicit existing deployment flag.
        local = os.environ.get("MODSTORE_LOCAL_AUTOMATION", "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        parsed = urlsplit(path)
        operation = parsed.path.removeprefix(prefix)
        if method.upper() == "POST" and operation == "run/":
            return JSONResponse({"message": "不支持的维护操作"}, status_code=404)
        is_run = method.upper() == "POST" and operation == "run"
        try:
            if not local:
                payload = await self._proxy(request, method, path, json_body=json_body)
            else:
                from app.application import self_maintenance_app_service as svc
                from app.application.market_account import _authorization_from_request

                auth = _authorization_from_request(request, json_body or {})
                body = json_body or {}
                if operation == "status" and method.upper() == "GET":
                    limit = int(parse_qs(parsed.query).get("limit", [80])[0])
                    payload = await svc.get_runtime_status_local(limit=limit, authorization=auth)
                elif operation == "governance-review" and method.upper() == "POST":
                    payload = await svc.governance_review_local(
                        note=str(body.get("note") or ""), authorization=auth
                    )
                elif is_run:
                    payload = await svc.force_run_local(
                        reason=str(body.get("reason") or "admin_force_run"), authorization=auth
                    )
                else:
                    return JSONResponse({"message": "不支持的维护操作"}, status_code=404)
            if is_run:
                return _maintenance_run_response(payload)
            if isinstance(payload, dict) and method.upper() == "GET":
                from app.application.modstore_local_client import modstore_base_url
                from app.infrastructure.market_bridge.settings import _market_api_base_url

                host = urlsplit(modstore_base_url() if local else _market_api_base_url()).hostname
                return {
                    **payload,
                    "control_plane": {"target": "local" if local else "market", "host": host},
                }
            return payload
        except self._errors.recoverable() as exc:
            self._errors.logger.warning(
                "self-maintenance target unavailable: %s", type(exc).__name__
            )
            return JSONResponse(
                {
                    "ok": False,
                    "message": "维护监控服务连接失败，请检查已配置的运营服务；任务未自动重发。",
                },
                status_code=502,
            )

    async def local_self_maintenance_status(
        self,
        request: Request,
        limit: int = Query(default=80, ge=1, le=300),
    ):
        """Compatibility URL; shares the configured control plane with all loop actions."""
        return await self._self_maintenance_local_or_proxy(
            request,
            "GET",
            f"/api/ops/self-maintenance/status?limit={limit}",
        )

    async def local_self_maintenance_governance_review(
        self,
        request: Request,
        body: dict[str, Any] = Body(default_factory=dict),
    ):
        return await self._self_maintenance_local_or_proxy(
            request,
            "POST",
            "/api/ops/self-maintenance/governance-review",
            json_body=body,
        )
