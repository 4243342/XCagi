"""Sync queue application, reconciliation actions, and resumable event delivery."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator, Callable

from anyio import Event, move_on_after
from fastapi import Body, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from app.application.admin_control.protocols import AdminGate, ErrorPolicy, SyncStore
from app.http.resumable_sse import ResumableEventStream


class Synchronization:
    def __init__(
        self,
        *,
        errors: ErrorPolicy,
        gate: AdminGate,
        store: Callable[[], SyncStore],
        poll_interval: Callable[[], float],
        remote_host: Callable[[], str],
        remote_port: Callable[[], int],
        stream: Callable[[Request, int], AsyncIterator[str]],
    ) -> None:
        self._errors = errors
        self._gate = gate
        self._store = store
        self._poll_interval = poll_interval
        self._remote_host = remote_host
        self._remote_port = remote_port
        self._stream = stream

    def _stream_subscriber(self, request: Request) -> tuple[int, int | None, bool]:
        from app.infrastructure.auth.client_shell_session import client_shell_from_request
        from app.infrastructure.auth.dependencies import get_logged_in_user

        user = get_logged_in_user(request)
        uid, tenant = user.id, user.tenant_id
        if (
            type(uid) is not int
            or uid <= 0
            or (tenant is not None and (type(tenant) is not int or tenant <= 0))
        ):
            raise HTTPException(403, "账号身份尚未绑定")
        view = request.query_params.get("view")
        status_only = view == "status" or (
            view is None and client_shell_from_request(request) == "admin"
        )
        if status_only:
            denied = self._gate(request)
            if denied is not None:
                raise HTTPException(denied.status_code, "需要管理员会话")
        return uid, tenant, status_only

    def _queue_status(self, db: SyncStore) -> dict:
        from app.application.xcmax_sync_app import read_sync_meta
        from app.fastapi_routes.xcmax_sync_peer_auth import SYNC_SECRET_ENV

        info = db.get_status()
        host = self._remote_host()
        info["peer_configured"] = bool(host and os.environ.get(SYNC_SECRET_ENV, "").strip())
        if info["peer_configured"]:
            peer = read_sync_meta("peer_pull")
            if isinstance(peer, dict) and peer.get("host") == host and peer.get("port") == self._remote_port():
                info.update(last_pull_at=peer.get("at"), last_pull_ok=peer.get("ok"))
        return info

    def _stream_page(self, subscriber: tuple[int, int | None, bool], cursor: int):
        from app.domain.shared_services.xcmax_sync_service import mobile_im_events

        uid, tenant, status_only = subscriber
        db = self._store()
        if status_only:
            status = self._queue_status(db)
            fields = (
                "healthy", "peer_configured", "last_pull_at", "last_pull_ok",
                "local_cursor",
                "remote_cursor",
                "outbox_count",
                "outbox_failed_count",
                "inbox_pending_count",
                "last_sync_at",
                "last_received_at",
                "conflict_count",
            )
            return {
                "type": "heartbeat",
                "cursor": cursor,
                "status": {key: status[key] for key in fields if key in status},
            }
        rows, cursor = mobile_im_events(db, uid, tenant, since=cursor)
        if rows:
            return {"cursor": cursor, "changes": rows}
        return {"type": "heartbeat", "cursor": cursor}

    async def _sync_sse_generator(self, request: Request, since_cursor: int):
        """Resume a verified subscription and recheck the same session on every poll."""
        subscriber = request.state.sync_subscriber
        shutdown = getattr(request.state, "sync_shutdown", None) or Event()
        cursor = since_cursor
        yield f"data: {json.dumps({'type': 'connected', 'cursor': cursor})}\n\n"
        while not shutdown.is_set() and not await request.is_disconnected():
            try:
                if self._stream_subscriber(request) != subscriber:
                    return
                frame = await asyncio.to_thread(self._stream_page, subscriber, cursor)
                cursor = frame["cursor"]
            except HTTPException:
                return
            except self._errors.recoverable() as exc:
                self._errors.logger.warning("sync stream read failed: %s", exc)
                frame = {"type": "error", "message": "同步数据暂时不可用"}
            yield f"data: {json.dumps(frame, ensure_ascii=False, default=str)}\n\n"
            with move_on_after(self._poll_interval()):
                await shutdown.wait()

    async def sync_status(self):
        """获取双向同步健康状态。"""
        try:
            info = await asyncio.to_thread(lambda: self._queue_status(self._store()))
            return {"success": True, "data": info}
        except self._errors.recoverable() as exc:
            self._errors.logger.debug("sync_status db read failed: %s", exc)
            return {
                "success": True,
                "data": {
                    "healthy": False,
                    "local_cursor": None,
                    "remote_cursor": None,
                    "outbox_count": None,
                    "outbox_failed_count": None,
                    "inbox_pending_count": None,
                    "last_sync_at": None,
                    "last_received_at": None,
                    "conflict_count": None,
                    "note": "未能读取同步数据库，队列状态待核实。",
                },
            }

    async def sync_push(self):
        """触发本地 outbox 向服务器推送。"""
        try:
            from app.application.xcmax_sync_app import push_outbox

            result = await asyncio.to_thread(
                push_outbox, remote_host=self._remote_host(), remote_port=self._remote_port()
            )
            if (
                not isinstance(result, dict)
                or any(
                    type(result.get(key)) is not int or result[key] < 0
                    for key in ("sent", "failed", "total_pending")
                )
                or result["sent"] + result["failed"] > result["total_pending"]
            ):
                return JSONResponse({"success": False, "message": "同步推送回执无效"}, status_code=502)
            if result["failed"] or result["sent"] != result["total_pending"]:
                return {"success": False, "message": "本批同步推送未完成", "data": result}
            return {"success": True, "data": result}
        except self._errors.recoverable() as exc:
            self._errors.logger.warning("sync_push failed: %s", exc)
            return JSONResponse({"success": False, "message": "同步推送失败"}, status_code=500)

    async def sync_changes(
        self, since_cursor: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=1000)
    ):
        """获取变更日志（支持断线补拉）。"""
        try:
            db = self._store()
            rows = db.get_changes(since_cursor=since_cursor, limit=limit)
            return {"success": True, "data": rows, "count": len(rows)}
        except self._errors.recoverable() as exc:
            self._errors.logger.warning("sync_changes read failed: %s", exc)
            return JSONResponse(
                {"success": False, "message": "同步变更暂时无法读取"}, status_code=503
            )

    async def sync_receive(self, body: dict | list = Body(default=None)):
        """接收远端推来的变更，写入 inbox，立即尝试应用，并记录审计日志。

        须携带 ``X-XCMAX-Sync-Token``（与 ``XCMAX_SYNC_SHARED_SECRET`` 一致）。"""
        from app.db.xcmax_sync import DeliveryConflict, InvalidDeliveryId, InvalidDeliveryPayload

        if body is None:
            return JSONResponse({"success": False, "message": "missing body"}, status_code=400)
        try:
            db = self._store()
            items = body if isinstance(body, list) else [body]
            written = db.enqueue_inbox(items)
            try:
                from app.application.xcmax_sync_app import apply_inbox

                result = apply_inbox(limit=len(items) + 50)
            except self._errors.recoverable() as ae:
                self._errors.logger.warning("sync inbox apply failed: %s", ae)
                result = {"applied": 0, "error": "同步变更应用失败，请核对收件箱状态"}
            try:
                from app.mod_sdk.audit import write_audit_event

                write_audit_event(
                    actor=None,
                    action="xcmax.sync.receive",
                    payload={"received": written, "apply": result},
                )
            except self._errors.recoverable():
                pass
            receipt = {"success": True, "received": written, "apply_result": result}
            delivery_ids = [item["delivery_id"] for item in items if "delivery_id" in item]
            if delivery_ids:
                receipt["delivery_ids"] = delivery_ids
            return receipt
        except DeliveryConflict as exc:
            return JSONResponse({"success": False, "message": str(exc)}, status_code=409)
        except (InvalidDeliveryId, InvalidDeliveryPayload) as exc:
            return JSONResponse({"success": False, "message": str(exc)}, status_code=400)
        except self._errors.recoverable() as exc:
            self._errors.logger.warning("sync_receive failed: %s", exc)
            return JSONResponse({"success": False, "message": "同步接收失败"}, status_code=500)

    async def sync_pull(self):
        """主动从远端拉取增量变更并应用到本地。"""
        try:
            from app.application.xcmax_sync_app import apply_inbox, pull_from_remote

            pull_result = await asyncio.to_thread(
                pull_from_remote, remote_host=self._remote_host(), remote_port=self._remote_port()
            )
            if "error" in pull_result:
                # Keep previously staged inbox entries for a later authorized retry.
                # Do not expose peer or database exception details to the client.
                return JSONResponse(
                    {"success": False, "message": "远端同步拉取未确认，请稍后核对并重试"},
                    status_code=502,
                )
        except self._errors.recoverable() as exc:
            self._errors.logger.warning("sync_pull failed: %s", exc)
            return JSONResponse({"success": False, "message": "同步拉取失败"}, status_code=500)

        try:
            apply_result = await asyncio.to_thread(apply_inbox)
        except self._errors.recoverable() as exc:
            self._errors.logger.warning("sync_pull inbox apply failed: %s", exc)
            apply_result = None
        data = {"pull": pull_result, "apply": apply_result}
        if apply_result is None or apply_result.get("errors") != 0:
            # The pull checkpoint is already committed; only local application is incomplete.
            return {"success": False, "message": "远端拉取已确认，本地收件应用未完成", "data": data}
        return {"success": True, "data": data}

    async def list_conflicts(self, request: Request, limit: int = Query(50, ge=1, le=500)):
        """列出 inbox 中待处理的冲突条目。"""
        denial = self._gate(request)
        if denial is not None:
            return denial
        try:
            data = self._store().list_conflicts(limit=limit)
            return {"success": True, "data": data, "count": len(data)}
        except self._errors.recoverable() as exc:
            self._errors.logger.warning("sync conflicts read failed: %s", exc)
            return JSONResponse(
                {"success": False, "message": "同步冲突暂时无法读取"}, status_code=503
            )

    async def resolve_conflict(self, request: Request, inbox_id: int, body: dict):
        """手动解决指定冲突（action: 'apply' | 'skip'）。"""
        denial = self._gate(request)
        if denial is not None:
            return denial
        action = body.get("action")
        if action not in ("apply", "skip"):
            return JSONResponse({"success": False, "message": "请选择处理动作"}, status_code=422)
        try:
            db = self._store()
            row = db.get_conflict(inbox_id)
            if row is None:
                return JSONResponse(
                    {"success": False, "message": "未找到待处理冲突"}, status_code=404
                )
            if action == "apply":
                from app.domain.shared_services.xcmax_sync_service import confirmed_local_receipt

                if not confirmed_local_receipt(db, row):
                    return JSONResponse(
                        {"success": False, "message": "缺少原业务回执，已保留冲突"}, status_code=409
                    )
            if not db.resolve_conflict(inbox_id, applied=action == "apply"):
                return JSONResponse(
                    {"success": False, "message": "冲突状态已变更"}, status_code=409
                )
            return {"success": True, "inbox_id": inbox_id, "action": action}
        except self._errors.recoverable() as exc:
            self._errors.logger.warning("sync conflict resolution failed: %s", exc)
            return JSONResponse(
                {"success": False, "message": "同步冲突处理失败，请核对原记录状态"}, status_code=500
            )

    async def sync_stream(self, request: Request, since_cursor: int = Query(0, ge=0)):
        try:
            request.state.sync_subscriber = self._stream_subscriber(request)
        except self._errors.recoverable() as exc:
            raise HTTPException(503, "同步服务暂不可用") from exc
        request.state.sync_shutdown = Event()
        return ResumableEventStream(self._stream(request, since_cursor), request.state.sync_shutdown)
