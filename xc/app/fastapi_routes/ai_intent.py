"""Intent / chat-unified / ai_test 路由。

Phase 2A 从 :mod:`app.fastapi_routes.archive_gap_batch1` 与
:mod:`app.fastapi_routes.archive_gap_batch2` 拆分而出,URL 保持不变:

- ``GET /api/ai/test``
- ``POST /api/ai/chat-unified`` / ``POST /api/ai/chat-unified/batch``
- ``POST /api/ai/intent/test``
- ``GET /api/intent/health``
- ``POST /api/intent-packages`` / ``PUT /api/intent-packages/{package_id}``
- ``POST /api/intent/predict`` / ``POST /api/intent/predict_batch``

归属理由: 这些是 AI 意图识别与统一聊天入口的面向前端契约,属于
"AI 对话域"的基础能力,与批量路由簿无关。
"""

from __future__ import annotations

import logging
import os
import time
import uuid
from typing import Any

from fastapi import APIRouter, Body, Request
from fastapi.responses import JSONResponse

from app.fastapi_routes._route_helpers import require_execution_host
from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)

router = APIRouter(tags=["ai-intent"])


_INTENT_PACKAGES_STATE: dict[str, bool] = {
    "base": True,
    "industry": True,
    "product": True,
    "quantity": True,
    "customer": True,
}


def _authenticated_chat_body(request: Request, body: dict[str, Any]) -> dict[str, Any]:
    require_execution_host(request)
    from app.application.ai_chat.compat.helpers import (
        _runtime_context_with_authenticated_actor,
    )

    raw = body.get("context")
    context = _runtime_context_with_authenticated_actor(
        request, raw if isinstance(raw, dict) else {}
    )
    return {**body, "context": context, "user_id": context.get("user_id", body.get("user_id"))}


def _public_unified_chat_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Keep provider/tool exception details behind the public chat boundary."""
    from app.domain.task_lifecycle.results import execution_result_outcome_unknown

    data = payload.get("data")
    details = data.get("data") if isinstance(data, dict) else None
    details = details if isinstance(details, dict) else {}
    raw_execution = payload.get("execution")
    if not isinstance(raw_execution, dict):
        raw_execution = details.get("execution")
    execution: dict[str, Any] = {}
    if isinstance(raw_execution, dict):
        if type(raw_execution.get("committed")) is bool:
            execution["committed"] = raw_execution["committed"]
        for key, allowed in (
            ("effect", {"none", "write", "partial", "unknown"}),
            ("outcome", {"not_executed", "succeeded", "partial", "unknown"}),
        ):
            value = raw_execution.get(key)
            if isinstance(value, str) and value in allowed:
                execution[key] = value
    identity = {
        key: str(value)[:128]
        for key in (
            "run_id",
            "agent_run_id",
            "task_id",
            "request_id",
            "approval_request_id",
            "plan_id",
        )
        if isinstance(value := payload.get(key) or details.get(key), (str, int)) and value
    }
    run_id = identity.get("agent_run_id") or identity.get("run_id")
    if run_id:
        identity.update(run_id=run_id, agent_run_id=run_id)
    receipt = (
        {"execution": execution, "data": {"data": {**identity, "execution": execution}}}
        if execution
        else {}
    )
    # Waiting for confirmation is a successful control reply; only failed replies
    # use the workflow execution receipt to decide whether writes need reconciliation.
    if execution_result_outcome_unknown(payload) or (
        not payload.get("success")
        and (execution_result_outcome_unknown(execution) or execution.get("committed") is True)
    ):
        message = "业务结果暂时无法核实，请核对原任务和业务数据，勿重复提交。"
        return {
            "success": False,
            "message": message,
            "response": message,
            "execution_state": "unknown",
            "requires_reconciliation": True,
            "retryable": False,
            **identity,
            **receipt,
            "_http_status": 409,
        }
    if payload.get("runtime") == "xiaox" and payload.get("execution_state") == "queued" and run_id:
        from app.application.agent_runtime.chat import runtime_chat_payload

        context = payload.get("runtime_context_update")
        conversation = context.get("conversation_id") if isinstance(context, dict) else None
        accepted = runtime_chat_payload(
            {
                "run_id": run_id,
                "execution_state": "queued",
                "output": "任务已受理，正在等待后台执行。",
            },
            conversation_id=conversation if isinstance(conversation, str) else "",
        )
        return {**accepted, **identity, "_http_status": 202}
    if bool(payload.get("success")):
        return payload
    raw_status = payload.get("_http_status", 500)
    try:
        status = max(400, min(int(raw_status), 599))
    except (TypeError, ValueError):
        status = 500
    not_executed = (
        execution.get("outcome") == "not_executed" and execution.get("committed") is False
    )
    message = (
        "本轮未执行任何写入，请核对原任务后重试。"
        if not_executed
        else "AI 服务暂时不可用，请稍后重试"
    )
    return {
        "success": False,
        "message": message,
        **({"response": message, "execution_state": "not_executed"} if not_executed else {}),
        **identity,
        **receipt,
        "error_code": str(payload.get("error_code") or "ai_service_unavailable")[:64],
        "_http_status": status,
    }


def _attach_unified_chat_run(
    payload: dict[str, Any],
    *,
    message: str,
    request: Request,
    body: dict[str, Any],
    channel: str,
) -> dict[str, Any]:
    from app.application.agent_orchestrator.chat_trace import attach_chat_trace_run

    raw_context = body.get("context")
    runtime_context: dict[str, Any] = raw_context if isinstance(raw_context, dict) else {}
    runtime_context = {
        **runtime_context,
        "route": "/api/ai/chat-unified",
        "channel": channel,
        "client_host": request.client.host if request.client else "",
        "mode": body.get("mode"),
    }
    return attach_chat_trace_run(
        payload,
        message=message,
        runtime_context=runtime_context,
        user_id=body.get("user_id"),
        source=(body.get("source") or "").strip().lower(),
        channel=channel,
        intent="chat_unified_alias",
    )


def _trace_intent_test_run(
    payload: dict[str, Any],
    *,
    message: str,
    actor_context: dict[str, Any],
) -> dict[str, Any]:
    if not isinstance(payload, dict) or payload.get("run_id") or payload.get("agent_run_id"):
        return payload
    try:
        from app.application.agent_orchestrator.chat_trace import create_chat_trace_run

        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        if not isinstance(data, dict):
            data = {}
        run = create_chat_trace_run(
            {
                **payload,
                "response": str(
                    data.get("primary_intent") or data.get("tool_key") or "intent recognized"
                ),
            },
            message=message,
            runtime_context={
                **{
                    k: actor_context[k]
                    for k in ("user_id", "tenant_id", "mod_id")
                    if k in actor_context
                },
                "route": "/api/ai/intent/test",
                "source": "ai_intent_route",
                "primary_intent": str(data.get("primary_intent") or ""),
                "tool_key": str(data.get("tool_key") or ""),
            },
            user_id=str(actor_context.get("user_id") or "ai-intent-route"),
            source="ai_intent_route",
            channel="intent_test_route",
            intent="intent_recognition",
        )
    except RECOVERABLE_ERRORS:
        logger.exception("failed to attach AgentRun trace to intent test route")
        return payload
    traced = dict(payload)
    traced["run_id"] = run.run_id
    traced["agent_run_id"] = run.run_id
    return traced


@router.get("/api/ai/test")
def ai_test():
    return {"success": True, "message": "AI 聊天服务运行正常", "timestamp": time.time()}


def _dispatch_unified_alias(
    request: Request, body: dict[str, Any], message: str, *, batch: bool = False
) -> tuple[dict[str, Any], int]:
    """One compatibility projection for both single and batch host chat requests."""
    from app.domain.app_pure.ai_chat_helpers import unified_chat_single_payload

    payload = _public_unified_chat_payload(
        unified_chat_single_payload(
            message,
            str(body.get("user_id") or ""),
            request.client.host if request.client else "",
            (body.get("source") or "").strip().lower(),
            body.get("mode"),
            body.get("context") or {},
            request=request,
        )
    )
    status = int(payload.pop("_http_status", 200))
    if batch and status >= 400:
        payload["_http_status"] = status
    return _attach_unified_chat_run(
        payload,
        message=message,
        request=request,
        body=body,
        channel="chat_unified_batch_alias" if batch else "chat_unified_alias",
    ), status


@router.post("/api/ai/chat-unified", deprecated=True)
def ai_chat_unified_alias(request: Request, body: dict = Body(default_factory=dict)):
    body = _authenticated_chat_body(request, body or {})
    message = (body.get("message", "") or "").strip()
    if not message:
        return JSONResponse({"success": False, "message": "消息内容不能为空"}, status_code=400)
    payload, status = _dispatch_unified_alias(request, body, message)
    return JSONResponse(payload, status_code=status)


@router.post("/api/ai/chat-unified/batch", deprecated=True)
def ai_chat_unified_batch_alias(request: Request, body: dict = Body(default_factory=dict)):
    body = _authenticated_chat_body(request, body or {})
    from app.domain.app_pure.ai_chat_helpers import normalize_batch_messages_payload

    messages = normalize_batch_messages_payload(body)
    if not messages:
        return JSONResponse({"success": False, "message": "messages 不能为空"}, status_code=400)
    if len(messages) > 20:
        return JSONResponse({"success": False, "message": "单次批量最多 20 条"}, status_code=400)
    results: list = []
    shared_context = body.get("context") or {}
    shared_context = shared_context if isinstance(shared_context, dict) else {}
    request_turn = str(shared_context.get("turn_id") or f"batch_{uuid.uuid4().hex}")[:140]
    request_task = str(shared_context.get("task_id") or f"batch_{uuid.uuid4().hex}")[:140]
    for index, msg in enumerate(messages, start=1):
        trace_body = {
            **body,
            "context": {
                **shared_context,
                "turn_id": f"{request_turn}:{index}",
                "task_id": f"{request_task}:{index}",
            },
        }
        payload, _status = _dispatch_unified_alias(request, trace_body, msg, batch=True)
        results.append(payload)
    ok = all(bool(r.get("success")) for r in results if isinstance(r, dict))
    return {"success": ok, "results": results, "count": len(results), "batch": True}


@router.post("/api/ai/intent/test")
def ai_intent_test(request: Request, body: dict = Body(default_factory=dict)):
    from app.application.ai_chat.compat.helpers import (
        _runtime_context_with_authenticated_actor,
    )
    from app.domain.app_pure.ai_chat_helpers import recognize_intents

    message = body.get("message", "")
    if not message:
        return JSONResponse({"success": False, "message": "消息内容不能为空"}, status_code=400)
    actor_context = _runtime_context_with_authenticated_actor(request, None)
    try:
        payload = {"success": True, "data": recognize_intents(message)}
        return _trace_intent_test_run(payload, message=message, actor_context=actor_context)
    except RECOVERABLE_ERRORS:
        return JSONResponse(
            {"success": False, "message": "意图识别失败，请稍后重试"}, status_code=500
        )


@router.get("/api/intent/health")
def intent_health():
    try:
        return {"status": "ok", "model_available": _bert_intent_classifier().is_available()}
    except RECOVERABLE_ERRORS as e:
        logger.error("intent health: %s", e)
        return JSONResponse(
            {"status": "error", "model_available": False, "error": "健康检查失败"},
            status_code=500,
        )


@router.post("/api/intent-packages")
def intent_packages_post(body: dict = Body(default_factory=dict)):
    data = body or {}
    package_states = data.get("packages", {})
    for pkg_id, state in package_states.items():
        if pkg_id in _INTENT_PACKAGES_STATE:
            _INTENT_PACKAGES_STATE[pkg_id] = bool(state)
    return {
        "success": True,
        "message": "意图包配置已更新",
        "data": {"packages": _INTENT_PACKAGES_STATE},
    }


@router.put("/api/intent-packages/{package_id}")
def intent_packages_put(package_id: str, body: dict = Body(default_factory=dict)):
    if package_id not in _INTENT_PACKAGES_STATE:
        return JSONResponse(
            {"success": False, "error": f"未知的意图包: {package_id}"}, status_code=404
        )
    data = body or {}
    enabled = data.get("enabled")
    if enabled is not None:
        _INTENT_PACKAGES_STATE[package_id] = bool(enabled)
    return {
        "success": True,
        "data": {"package_id": package_id, "enabled": _INTENT_PACKAGES_STATE[package_id]},
    }


def _bert_intent_classifier():
    from app.application.facades.intent_facade import BertIntentClassifier

    model_path = os.environ.get("INTENT_MODEL_PATH")
    if model_path:
        return BertIntentClassifier(model_path=model_path)
    return BertIntentClassifier()


@router.post("/api/intent/predict")
def intent_predict(body: dict = Body(default_factory=dict)):
    data = body or {}
    text = data.get("text", "")
    if not text:
        return JSONResponse({"error": "text is required"}, status_code=400)
    try:
        classifier = _bert_intent_classifier()
        return classifier.predict(text, return_probs=True)
    except RECOVERABLE_ERRORS as e:
        logger.error("intent predict: %s", e)
        return JSONResponse({"error": "意图预测失败"}, status_code=500)


@router.post("/api/intent/predict_batch")
def intent_predict_batch(body: dict = Body(default_factory=dict)):
    data = body or {}
    texts = data.get("texts", [])
    if not texts:
        return JSONResponse({"error": "texts is required"}, status_code=400)
    try:
        classifier = _bert_intent_classifier()
        results = classifier.predict_batch(texts, return_probs=True)
        return {"results": results}
    except RECOVERABLE_ERRORS as e:
        logger.error("intent predict_batch: %s", e)
        return JSONResponse({"error": "批量意图预测失败"}, status_code=500)
