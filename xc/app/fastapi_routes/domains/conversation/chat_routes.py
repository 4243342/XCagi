"""
XCAGI 前端兼容 API — AI 聊天路由（统一对话 / 流式 / 批量）。
宿主保留 /api/ai/*；3d 门面见 /api/mod/xcagi-planner-bridge/chat*。
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
import uuid
from contextlib import aclosing
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from app.application import chat_stream_replay
from app.application.agent_task_context import observed_chat_run
from app.application.ai_chat.compat.entry import (
    _prepare_compat_chat_body,
    execute_compat_chat,
    execute_compat_chat_batch,
)
from app.application.ai_chat.compat.entry import _prepared_chat_stream as compat_chat_stream_async
from app.application.ai_chat.compat.helpers import (
    XcagiCompatChatBatchBody,
    XcagiCompatChatBody,
)
from app.domain.ai.tier import assert_p2_elevated_claim_or_raise, resolve_ai_tier
from app.fastapi_routes._route_helpers import require_execution_host
from app.infrastructure.auth.agent_principal import AgentPrincipal
from app.infrastructure.auth.agent_stream import StreamAuthorizer, require_stream_authorizer
from app.infrastructure.auth.dependencies import get_logged_in_user
from app.utils.operational_errors import RECOVERABLE_ERRORS

router = APIRouter(tags=["xcagi-compat"])
logger = logging.getLogger(__name__)
# Keep detached producers alive independently of the HTTP response iterator.
_replay_producers: set[asyncio.Task[None]] = set()


@router.get("/conversation/model-status", deprecated=False)
def conversation_model_status(request: Request, _user=Depends(get_logged_in_user)):
    """Read only this local session's server-resolved route; never run a model probe."""
    import httpx

    from app.application.modstore_conversation_app import create_modstore_openai_client_from_request
    from app.infrastructure.modstore_transport import MarketModelError

    headers = {"Cache-Control": "no-store"}
    client = create_modstore_openai_client_from_request(request)
    if not client.adapter.auth_token:
        raise HTTPException(
            status_code=401,
            detail="当前会话未绑定模型服务授权，请重新登录市场账号或联系管理员。",
            headers=headers,
        )
    try:
        metadata = client.adapter.resolve_default_route_metadata()
    except RECOVERABLE_ERRORS as exc:
        status = (
            exc.status_code
            if isinstance(exc, MarketModelError)
            else 504
            if isinstance(exc, httpx.TimeoutException)
            else 503
            if isinstance(exc, httpx.ConnectError)
            else 502
        )
        detail: str | dict[str, str] = str(MarketModelError({"status": status}))
        if getattr(exc, "code", None) in {"INVALID_CHAT_PREFERENCE", "NO_BYOK_CHAT_MODEL"}:
            detail = {
                "code": str(getattr(exc, "code", "INVALID_CHAT_PREFERENCE")),
                "message": "已保存的模型不支持聊天，请选择聊天模型或恢复跟随平台。",
                "recovery": "choose_chat_model_or_follow_platform",
            }
            raise HTTPException(status_code=400, detail=detail, headers=headers) from None
        if status in {502, 503, 504}:
            # 状态接口是“报告状态”，不是“探测上游”。市场超时/5xx 时返回
            # degraded 快照，避免前端把“上游暂时不可达”误判为本地接口故障。
            return JSONResponse(
                {
                    "ok": True,
                    "degraded": True,
                    "provider": "",
                    "model": "",
                    "route_source": "unavailable",
                    "key_source": "unavailable",
                    "reason": detail,
                },
                headers=headers,
            )
        raise HTTPException(status_code=status, detail=detail, headers=headers) from None
    return JSONResponse({"ok": True, **metadata}, headers=headers)


class ConversationImageBody(BaseModel):
    prompt: str = Field(min_length=1, max_length=4000)
    client_request_id: str = Field(pattern=r"^[A-Za-z0-9_.:-]{8,128}$")


@router.post("/conversation/image")
async def conversation_image(
    request: Request, body: ConversationImageBody, _user=Depends(get_logged_in_user)
):
    from app.application.modstore_conversation_app import create_modstore_openai_client_from_request

    adapter = create_modstore_openai_client_from_request(request).adapter
    if not adapter.auth_token:
        raise HTTPException(401, "当前会话未绑定市场模型服务授权")
    try:
        return await adapter.generate_image(body.model_dump())
    finally:
        await adapter.close()


@router.put("/conversation/model-preference", deprecated=False)
def conversation_follow_platform(
    request: Request, body: dict = Body(...), _user=Depends(get_logged_in_user)
):
    from app.application.modstore_conversation_app import create_modstore_openai_client_from_request
    from app.infrastructure.modstore_transport import MarketModelError

    if body != {"mode": "platform"}:
        raise HTTPException(status_code=400, detail="仅支持明确恢复跟随平台默认模型。")
    client = create_modstore_openai_client_from_request(request)
    if not client.adapter.auth_token:
        raise HTTPException(
            status_code=401, detail="当前会话未绑定模型服务授权，请重新登录市场账号。"
        )
    try:
        client.adapter.follow_platform_default()
    except RECOVERABLE_ERRORS as exc:
        status = exc.status_code if isinstance(exc, MarketModelError) else 502
        raise HTTPException(
            status_code=status, detail=str(MarketModelError({"status": status}))
        ) from None
    return {"ok": True}


def _sse_response(events) -> StreamingResponse:
    return StreamingResponse(
        events,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


def _sse_payloads(chunk: bytes) -> list[dict]:
    """从后端产出的 SSE 字节块中取出 data 事件（其它内容不进回放缓冲）。"""
    if not isinstance(chunk, (bytes, bytearray)) or not bytes(chunk).startswith(b"data"):
        return []
    payloads: list[dict] = []
    for event in bytes(chunk).split(b"\n\n"):
        for line in event.splitlines():
            if not line.startswith(b"data: "):
                continue
            try:
                item = json.loads(line[6:])
            except (ValueError, UnicodeError):
                continue
            if isinstance(item, dict):
                payloads.append(item)
    return payloads


def _replay_line(row: dict) -> bytes:
    payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
    seq = str(row.get("seq") or 0).encode()
    return b"id: " + seq + b"\ndata: " + json.dumps(payload, ensure_ascii=False).encode() + b"\n\n"


def _replay_error_line(code: str, message: str, *, unknown: bool = False) -> bytes:
    payload: dict[str, Any] = {"type": "error", "code": code, "message": message}
    if unknown:
        payload.update(execution_outcome="unknown", requires_reconciliation=True)
    return b"data: " + json.dumps(payload, ensure_ascii=False).encode() + b"\n\n"


async def _follow_replay(
    turn_id: str,
    after: str | int = 0,
    *,
    owner: str,
    tenant: str,
    authorize: StreamAuthorizer,
    idle_timeout: float = 600.0,
):
    """从回放缓冲跟随一个 turn，直到它落终态；客户端断开只会停止本协程。"""
    cursor = after
    started = time.monotonic()
    deadline = started + idle_timeout
    idle_ticks = 0
    saw_terminal = False
    revoked = _replay_error_line("STREAM_ACCESS_REVOKED", "会话或授权已变化，已停止接收回复。")
    while True:
        if not await authorize():
            yield revoked
            return
        try:
            rows = await run_in_threadpool(
                chat_stream_replay.events_after, turn_id, cursor, owner=owner, tenant=tenant
            )
            for row in rows:
                if not await authorize():
                    yield revoked
                    return
                seq = row.get("seq")
                if seq and seq != cursor:
                    cursor = seq
                    deadline = time.monotonic() + idle_timeout
                event_type = (row.get("payload") or {}).get("type")
                if event_type != "stream_scope":
                    saw_terminal |= event_type in {"done", "error", "requires_token"}
                    yield _replay_line(row)
            finish = await run_in_threadpool(
                chat_stream_replay.finish_status, turn_id, owner=owner, tenant=tenant
            )
            if finish:
                for row in await run_in_threadpool(
                    chat_stream_replay.events_after, turn_id, cursor, owner=owner, tenant=tenant
                ):
                    if not await authorize():
                        yield revoked
                        return
                    cursor = row.get("seq") or cursor
                    event_type = (row.get("payload") or {}).get("type")
                    if event_type != "stream_scope":
                        saw_terminal |= event_type in {"done", "error", "requires_token"}
                        yield _replay_line(row)
                if finish in {"incomplete", "aborted"} and not saw_terminal:
                    yield _replay_error_line(
                        "STREAM_INTERRUPTED",
                        "本轮回复未取得终态，请核对原任务，勿重复提交。",
                        unknown=True,
                    )
                return
            # 租约消失且无终态：生产端已失联，明确落中断事件而不是空等到超时。
            if (
                time.monotonic() - started > chat_stream_replay.LEASE_TTL_SECONDS + 5
                and not await run_in_threadpool(
                    chat_stream_replay.lease_alive, turn_id, owner=owner, tenant=tenant
                )
            ):
                yield _replay_error_line(
                    "STREAM_INTERRUPTED",
                    "对话流已中断，执行结果待核对，请勿重复提交。",
                    unknown=True,
                )
                return
        except chat_stream_replay.ReplayBackendUnavailable:
            yield _replay_error_line("REPLAY_UNAVAILABLE", "断线续传服务暂不可用，请稍后重试。")
            return
        if time.monotonic() > deadline:
            if not saw_terminal:
                yield _replay_error_line(
                    "STREAM_INTERRUPTED",
                    "等待对话进度超时，执行结果待核对，请查看原任务，勿重复提交。",
                    unknown=True,
                )
            return
        idle_ticks += 1
        if idle_ticks % 150 == 0:
            yield b": ping\n\n"
        await asyncio.sleep(0.1)


async def _follow_scoped_replay(
    request: Request,
    principal: AgentPrincipal,
    turn_id: str,
    after: str | int = 0,
    *,
    expected_scope: dict[str, Any] | None = None,
):
    """Bind delivery to the original cached producer and SQL conversation revision."""
    from app.application.task_conversation_store import task_conversation_store

    authorize = require_stream_authorizer(request, principal)
    owner, tenant = principal.user_id, str(principal.tenant_id or "")
    revoked = _replay_error_line(
        "STREAM_ACCESS_REVOKED", "无法确认原会话访问权限，已停止接收回复。"
    )
    deadline = time.monotonic() + chat_stream_replay.LEASE_TTL_SECONDS + 5
    try:
        while True:
            if not await authorize():
                yield revoked
                return
            rows = await run_in_threadpool(
                chat_stream_replay.events_after, turn_id, owner=owner, tenant=tenant, limit=1
            )
            if rows:
                break
            if (
                time.monotonic() >= deadline
                or await run_in_threadpool(
                    chat_stream_replay.finish_status, turn_id, owner=owner, tenant=tenant
                )
                or not await run_in_threadpool(
                    chat_stream_replay.lease_alive, turn_id, owner=owner, tenant=tenant
                )
            ):
                raise chat_stream_replay.ReplayBackendUnavailable("原流缺少范围证据")
            await asyncio.sleep(0.1)
        marker = rows[0]
        payload = marker["payload"]
        scope = payload.get("scope")
        if (
            payload.get("type") != "stream_scope"
            or not isinstance(payload.get("stream_id"), str)
            or not payload["stream_id"]
            or not isinstance(scope, dict)
            or set(scope) != {"owner", "tenant", "mod", "session", "revision"}
            or any(
                not isinstance(scope[field], str) for field in ("owner", "tenant", "mod", "session")
            )
            or not scope["session"]
            or type(scope["revision"]) is not int
            or scope["revision"] < 0
        ):
            raise chat_stream_replay.ReplayBackendUnavailable("原流缺少范围证据")
    except chat_stream_replay.ReplayBackendUnavailable:
        yield _replay_error_line(
            "REPLAY_SCOPE_UNAVAILABLE", "原流范围证据已失效，请核对原任务回执。"
        )
        return
    if (
        scope["owner"] != owner
        or scope["tenant"] != tenant
        or scope["mod"] != str((principal.mod_authorization or {}).get("mod_id") or "")
        or expected_scope is not None
        and scope != expected_scope
    ):
        yield revoked
        return
    # Freeze primitives: mutable local cache entries cannot replace the captured proof.
    scope, stream_id = dict(scope), payload["stream_id"]

    def same_revision():
        snapshot = task_conversation_store.memory_snapshot(session_id=scope["session"], user_id=int(owner))
        return snapshot is not None and snapshot["revision"] == scope["revision"]

    def original_at_source():
        if not same_revision():
            return False
        current = chat_stream_replay.events_after(turn_id, owner=owner, tenant=tenant, limit=1)
        return bool(current) and current[0]["payload"] == {
            "type": "stream_scope", "scope": scope, "stream_id": stream_id,
        }

    async def authorized_original() -> bool:
        guard = chat_stream_replay.generation_guard(turn_id, owner=owner, tenant=tenant)
        if not await authorize():
            return False
        try:
            # Observe the same unique Redis marker on both sides of fresh grant and
            # revision checks. The last source check also runs after its SQL read.
            if not await run_in_threadpool(original_at_source) or guard.is_set():
                return False
            if not await authorize() or not await run_in_threadpool(original_at_source):
                return False
            # Same-process replacement between a worker's reply and coroutine
            # continuation invalidates the captured proof before any content is yielded.
            return not guard.is_set()
        except chat_stream_replay.ReplayBackendUnavailable:
            return False
        except RECOVERABLE_ERRORS:
            return False

    cursor = marker["seq"] if str(after or "0") in {"0", "0-0"} else after
    async for chunk in _follow_replay(
        turn_id,
        cursor,
        owner=owner,
        tenant=tenant,
        authorize=authorized_original,
    ):
        yield chunk


async def _stream_live(request: Request, body: XcagiCompatChatBody, *, ai_tier: str):
    """匿名请求直连上游事件流：不写回放，也就没有可被他人读取的续传入口。"""
    from app.middleware.chat_stream_limit import release_chat_stream_slot

    try:
        async for chunk in compat_chat_stream_async(request, body, ai_tier=ai_tier):
            yield chunk
    finally:
        release_chat_stream_slot()


async def _replay_write(operation, *args, on_cancel=None, skip_before_start=False, **kwargs):
    """Order fenced writes and drain started I/O before cancellation releases their owner."""
    stopped = threading.Event()

    def execute():
        if skip_before_start and stopped.is_set():
            return None
        return operation(*args, **kwargs)

    worker = asyncio.create_task(run_in_threadpool(execute))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        stopped.set()
        # A second cancellation must not detach an original Redis mutation.
        while not worker.done():
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not worker.cancelled() and worker.exception() is None and on_cancel is not None:
            await _replay_write(on_cancel, worker.result())
        raise


async def _renew_replay_lease(runner: Any, producer: asyncio.Task[Any]) -> None:
    """The producer owns this heartbeat and awaits it on every exit path."""
    try:
        while not producer.done():
            await asyncio.sleep(max(1.0, chat_stream_replay.LEASE_TTL_SECONDS / 3))
            if producer.done():
                break
            renewed = await _replay_write(runner.reacquire, skip_before_start=True)
            if not renewed:
                raise chat_stream_replay.ReplayBackendUnavailable("生产权租约已失效")
    except (chat_stream_replay.ReplayBackendUnavailable, *RECOVERABLE_ERRORS):
        producer.cancel()


async def _produce_replay(
    request: Request,
    body: XcagiCompatChatBody,
    *,
    ai_tier: str,
    turn_id: str,
    owner: str,
    tenant: str,
    runner: Any = None,
) -> None:
    """后台消费真实事件流并写入回放缓冲；与 HTTP 连接生命周期无关。"""
    from app.middleware.chat_stream_limit import release_chat_stream_slot
    from app.utils.operational_errors import BOUNDARY_ERRORS

    producer = asyncio.current_task()
    heartbeat = (
        asyncio.create_task(_renew_replay_lease(runner, producer))
        if runner is not None and producer is not None
        else None
    )
    # A closed iterator is not evidence of a completed reply. Only a recorded
    # terminal event can move this observation out of the incomplete state.
    status = "incomplete"
    terminal_recorded = False
    failure_code = "CHAT_STREAM_PRODUCER_FAILED"
    # Only the authenticated producer installs this shared receipt; the gateway
    # publishes a run_id after durable admission, never from client input.
    receipt = {"turn_id": turn_id}
    receipt_token = observed_chat_run.set(receipt)
    try:
        async with aclosing(compat_chat_stream_async(request, body, ai_tier=ai_tier)) as stream:
            async for chunk in stream:
                for payload in _sse_payloads(chunk):
                    await _replay_write(
                        chat_stream_replay.append, turn_id, payload, owner=owner, tenant=tenant, runner=runner,
                        skip_before_start=True
                    )
                    event_type = payload.get("type")
                    if event_type in {"done", "error", "requires_token"}:
                        terminal_recorded = True
                        status = "error" if event_type == "error" else "done"
        if not terminal_recorded:
            failure_code = "CHAT_STREAM_TERMINAL_MISSING"
            raise RuntimeError("chat producer ended without a terminal SSE event")
    except chat_stream_replay.ReplayBackendUnavailable:
        # Preserve an already recorded terminal. Otherwise the follower must
        # report an incomplete observation instead of an empty successful EOF.
        logger.warning("chat stream replay backend unavailable turn=%r", turn_id, exc_info=True)
    except asyncio.CancelledError:
        if not terminal_recorded:
            status = "aborted"
        raise
    except BOUNDARY_ERRORS as exc:
        # Detached task boundary: exceptions cannot reach the original HTTP
        # error middleware after the response has been opened.
        logger.exception(
            "chat stream producer failed turn=%r run=%r code=%s",
            turn_id,
            receipt.get("run_id"),
            failure_code,
        )
        if not terminal_recorded:
            from app.application.agent_runtime.runtime_error_surface import (
                chat_database_exception_message,
            )

            message = (
                "本轮事件流未返回终态，执行结果待核对，请勿重复提交。"
                if failure_code == "CHAT_STREAM_TERMINAL_MISSING"
                else chat_database_exception_message(exc) + " 请核对原任务，勿重复提交。"
            )
            failure: dict[str, Any] = {
                "type": "error",
                "code": failure_code,
                "status_code": 500,
                "turn_id": turn_id,
                "message": message,
                "execution_outcome": "unknown",
                "requires_reconciliation": True,
            }
            if receipt.get("run_id"):
                failure["run_id"] = receipt["run_id"]
            try:
                await _replay_write(
                    chat_stream_replay.append,
                    turn_id,
                    failure,
                    skip_before_start=True,
                    owner=owner,
                    tenant=tenant,
                    runner=runner,
                )
                status = "error"
            except chat_stream_replay.ReplayBackendUnavailable:
                logger.warning("chat stream failure receipt unavailable turn=%r", turn_id)
    finally:
        try:
            if heartbeat is not None:
                heartbeat.cancel()
                try:
                    await heartbeat
                except asyncio.CancelledError:
                    pass
        finally:
            def finish():
                try:
                    chat_stream_replay.mark_finished(
                        turn_id, status, owner=owner, tenant=tenant, runner=runner
                    )
                finally:
                    release_chat_stream_slot()
            try:
                await _replay_write(finish)
            except chat_stream_replay.ReplayBackendUnavailable:
                logger.warning("chat stream terminal state rejected after lease loss")
            finally:
                observed_chat_run.reset(receipt_token)


def _replay_unavailable_response() -> JSONResponse:
    return JSONResponse(
        status_code=503,
        content={
            "success": False,
            "code": "REPLAY_UNAVAILABLE",
            "message": "断线续传服务暂不可用，请稍后重试",
        },
    )


@router.post("/ai/unified_chat/stream", deprecated=True)
@router.post("/ai/chat/stream")
async def ai_unified_chat_stream(request: Request, body: XcagiCompatChatBody):
    from app.infrastructure.auth.agent_principal import require_agent_principal
    from app.middleware.chat_stream_limit import acquire_chat_stream_slot, release_chat_stream_slot

    # Session resolution and conversation revision fencing can both wait on SQL.
    await run_in_threadpool(require_execution_host, request)
    body = await run_in_threadpool(_prepare_compat_chat_body, request, body)
    context = body.context or {}
    turn_id = str(context.get("turn_id") or "")
    owner = str(context.get("local_user_id") or context.get("user_id") or "")
    tenant = str(context.get("tenant_id") or "")
    assert_p2_elevated_claim_or_raise(request)
    tier = resolve_ai_tier(request)

    # 匿名请求没有可校验归属：不写回放、不开续传，直接一次性流式返回。
    if not owner:
        if not acquire_chat_stream_slot():
            return JSONResponse(
                status_code=429,
                content={
                    "success": False,
                    "code": "CHAT_STREAM_LIMIT",
                    "message": "流式对话并发已满，请稍后重试",
                },
            )
        return _sse_response(_stream_live(request, body, ai_tier=tier))

    principal = await run_in_threadpool(require_agent_principal, request, x_user_id=None)
    if principal.user_id != owner or str(principal.tenant_id or "") != tenant:
        raise HTTPException(status_code=403, detail="会话身份已变化，请重新读取原任务。")
    scope = {
        "owner": owner,
        "tenant": tenant,
        "mod": str((principal.mod_authorization or {}).get("mod_id") or ""),
        "session": str(context.get("conversation_id") or context.get("session_id") or ""),
        "revision": context.get("_conversation_revision"),
    }
    if not scope["session"] or type(scope["revision"]) is not int or scope["revision"] < 0:
        raise HTTPException(status_code=409, detail="原会话版本不可用，请核对原任务回执。")
    def release_admitted(reservation):
        if reservation is not None and reservation[0] == "produce":
            try:
                chat_stream_replay.release_runner(turn_id, owner=owner, tenant=tenant, runner=reservation[1])
            finally:
                release_chat_stream_slot()

    def reserve():
        claimed, runner = chat_stream_replay.claim_runner_with_token(turn_id, owner=owner, tenant=tenant)
        if not claimed:
            return "follow", None
        if not acquire_chat_stream_slot():
            chat_stream_replay.release_runner(turn_id, owner=owner, tenant=tenant, runner=runner)
            return "busy", None
        reservation = ("produce", runner)
        try:
            chat_stream_replay.append(
                turn_id, {"type": "stream_scope", "scope": scope, "stream_id": uuid.uuid4().hex},
                owner=owner, tenant=tenant, runner=runner,
            )
        except BaseException:
            release_admitted(reservation)
            raise
        return reservation

    try:
        status, runner = await _replay_write(reserve, on_cancel=release_admitted, skip_before_start=True)
    except chat_stream_replay.ReplayBackendUnavailable:
        return _replay_unavailable_response()
    if status == "follow":
        return _sse_response(_follow_scoped_replay(request, principal, turn_id, expected_scope=scope))
    if status == "busy":
        return JSONResponse(
            status_code=429,
            content={"success": False, "code": "CHAT_STREAM_LIMIT", "message": "流式对话并发已满，请稍后重试"},
        )
    producer = asyncio.create_task(
        _produce_replay(
            request,
            body,
            ai_tier=tier,
            turn_id=turn_id,
            owner=owner,
            tenant=tenant,
            runner=runner,
        )
    )
    _replay_producers.add(producer)
    producer.add_done_callback(_replay_producers.discard)
    return _sse_response(_follow_scoped_replay(request, principal, turn_id, expected_scope=scope))


@router.get("/ai/chat/stream/resume")
async def ai_chat_stream_resume(
    request: Request,
    turn_id: str = Query(..., min_length=1),
    after: str = Query("0"),
):
    """断线后按 ``turn_id`` + 游标继续读取；仅限已登录且流属于当前主体。"""
    from app.infrastructure.auth.agent_principal import require_agent_principal

    principal = await run_in_threadpool(require_agent_principal, request, x_user_id=None)
    owner = str(principal.user_id)
    tenant = str(principal.tenant_id or "")
    try:
        has_replay = await run_in_threadpool(
            chat_stream_replay.has_replay, turn_id, owner=owner, tenant=tenant
        )
        status = await run_in_threadpool(
            chat_stream_replay.finish_status, turn_id, owner=owner, tenant=tenant
        )
    except chat_stream_replay.ReplayBackendUnavailable:
        raise HTTPException(status_code=503, detail="断线续传服务暂不可用，请稍后重试。") from None
    if not has_replay and not status:
        raise HTTPException(status_code=404, detail="没有可续传的流")
    return _sse_response(_follow_scoped_replay(request, principal, turn_id, after))


@router.post("/ai/chat")
@router.post("/ai/unified_chat", deprecated=True)
@router.post("/chat/send", deprecated=True)
@router.post("/planner/chat", deprecated=True)
async def ai_chat_unified_compat(request: Request, body: XcagiCompatChatBody) -> dict:
    require_execution_host(request)
    return await execute_compat_chat(request, body)


@router.post("/ai/chat/batch")
@router.post("/ai/unified_chat/batch", deprecated=True)
async def ai_chat_batch_compat(request: Request, body: XcagiCompatChatBatchBody) -> dict:
    require_execution_host(request)
    return await execute_compat_chat_batch(request, body)


@router.get("/ai/context")
def ai_context_get(user_id: str = Query(default="default")) -> dict:
    _ = user_id
    return {"success": True, "data": {}}


@router.post("/ai/context/clear")
def ai_context_clear(body: dict = Body(default_factory=dict)) -> dict:
    _ = body
    return {"success": True}


@router.get("/ai/config")
def ai_config_get() -> dict:
    return {"success": True, "data": {}}


@router.post("/tts/synthesize")
def tts_synthesize_stub(body: dict = Body(default_factory=dict)) -> dict:
    _ = body.get("text") or body.get("message")
    return {"success": False, "message": "TTS 未在 FHD 兼容层启用", "data": {}}
