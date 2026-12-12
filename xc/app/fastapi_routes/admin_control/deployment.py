"""Deployment control-plane operations with explicit callback dependencies."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import Body, Query, Request
from fastapi.responses import JSONResponse

from app.application.admin_control.protocols import AdminGate, ErrorPolicy


def _request_owner(request: Request) -> tuple[int | None, ...] | None:
    from app.application.session_account_meta import load_session_account_meta
    from app.fastapi_routes.domains.misc.helpers import _session_id_from_request

    sid = _session_id_from_request(request)
    meta = load_session_account_meta(sid, require_current_admin=True) if sid else None
    if not meta or meta.get("account_kind") != "admin" or not meta.get("market_is_admin"):
        return None
    keys = ("market_user_id", "local_user_id", "tenant_id", "impersonating_market_user_id")
    owner = tuple(meta.get(key) for key in keys)
    if not any(owner[:2]) or any(v is not None and type(v) is not int for v in owner):
        return None
    return owner


class Deployment:
    def __init__(self, *, errors: ErrorPolicy, gate: AdminGate) -> None:
        self._errors = errors
        self._gate = gate

    async def admin_deploy_check(self, request: Request, channel: str = Query("stable")):
        """管理端检查本地版本、update 中转站版本、企业端待更新状态。"""
        gate = self._gate(request)
        if gate is not None:
            return gate
        normalized_channel = "staging" if str(channel).strip() == "staging" else "stable"
        from app.domain.app_pure.admin_deploy_push import check_deploy_updates

        data = await asyncio.to_thread(check_deploy_updates, normalized_channel)
        return {"success": True, "data": data}

    async def admin_deploy_push(
        self,
        request: Request,
        body: dict[str, Any] = Body(default_factory=dict),
    ):
        """管理端推送更新包到 update 中转站；企业端自行拉取。"""
        gate = self._gate(request)
        if gate is not None:
            return gate
        payload = dict(body or {})
        channel = "staging" if str(payload.get("channel") or "").strip() == "staging" else "stable"
        options = {
            "include_backend": bool(payload.get("include_backend", True)),
            "include_frontend": bool(payload.get("include_frontend", True)),
            "skip_pack": bool(payload.get("skip_pack", False)),
            "channel": channel,
        }
        ssh_key = str(payload.get("ssh_key") or "").strip()
        if ssh_key:
            options["ssh_key"] = ssh_key
        try:
            from app.domain.app_pure.admin_deploy_push import (
                start_deploy_push,
                valid_deploy_request_id,
            )

            if "request_id" in payload:
                key = payload["request_id"]
                header = request.headers.get("Idempotency-Key")
                if not valid_deploy_request_id(key) or (header is not None and header != key):
                    return JSONResponse(
                        {"success": False, "message": "发布请求标识无效"}, status_code=400
                    )
                owner = _request_owner(request)
                if not owner:
                    return JSONResponse(
                        {"success": False, "message": "无法确认发布账号"}, status_code=403
                    )
                job = await start_deploy_push(options, request_id=key, owner=owner)
            else:
                job = await start_deploy_push(options)
            return {"success": True, "data": job.to_dict()}
        except self._errors.recoverable() as exc:
            self._errors.logger.warning("admin deploy push failed to start: %s", exc)
            return JSONResponse(
                {"success": False, "message": "部署任务暂时无法启动，请核对当前发布状态"},
                status_code=409,
            )

    async def admin_deploy_job(self, request: Request, job_id: str):
        """查询管理端更新包推送任务。"""
        gate = self._gate(request)
        if gate is not None:
            return gate
        normalized_job_id = "".join(ch for ch in str(job_id or "") if ch.isalnum() or ch in "-_")[
            :128
        ]
        if not normalized_job_id or normalized_job_id != job_id:
            return JSONResponse({"success": False, "message": "job_id 无效"}, status_code=400)
        from app.domain.app_pure.admin_deploy_push import get_deploy_job

        if len(normalized_job_id) == 32:
            job = get_deploy_job(normalized_job_id, owner=_request_owner(request))
        else:
            job = get_deploy_job(normalized_job_id)
        if job is None:
            return JSONResponse({"success": False, "message": "推送任务不存在"}, status_code=404)
        return {"success": True, "data": job.to_dict()}
