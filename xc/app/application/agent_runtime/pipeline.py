"""统一 Agent Runtime 主链路四接缝实现。

接缝与调用方：
- ``recall_knowledge_context``：保留给已有调用方的受权数据集召回接口
- ``meter_llm_call`` / ``completion_usage``：保留的单次认知调用、
  其它此前绕过计费的 LLM 调用点（计费不受开关限制，始终生效）
- ``record_run_outcome``：原会话回执与受治理的 MemoryV2 终态候选分别记录

约定：
- 编排器默认启用终态回写；``XCAGI_AGENT_RUNTIME_HOOKS`` 可显式关闭，采集还需满足任务与全局设置。
- 会话、待审候选和已确认记忆分别返回处理状态。回写失败不改变原业务结果。
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any

from app.utils.deployment import env_flag
from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)

_SHORT_TERM_MAX_CHARS = 4000
_EPHEMERAL_MEMORY_TOOL_CALLS = frozenset(
    {
        ("desktop_automation", "computer_status"),
        ("desktop_automation", "computer_observe"),
    }
)


def agent_runtime_hooks_enabled() -> bool:
    """终态任务回执的记忆写回开关。

    未配置时启用；显式配置仅接受 ``1/true/yes/on``。
    显式关闭、空字符串或其它值保持关闭；任务采集授权仍需另行检查。
    计费计量不经过本开关，始终生效。
    """
    return env_flag("XCAGI_AGENT_RUNTIME_HOOKS", default=True)


def memory_capture_enabled(context: dict[str, Any]) -> bool:
    return context.get("memory_capture_enabled") is not False and (
        (os.environ.get("XCAGI_MEMORY_CAPTURE") or "1").strip().lower()
        not in {"0", "false", "off", "no"}
    )


def recall_knowledge_context(
    *,
    query: str,
    dataset_id: str = "",
    top_k: int = 5,
    runtime_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """知识库 RAG 召回（dataset 向量索引），返回 RetrievalCall 兼容 dict。

    ``dataset_id`` 为空时跳过（当前无全局知识索引，dataset 由 runtime_context 指定）。
    指定数据集时，使用原运行上下文绑定的登录会话及当前数据集权限。
    返回字段与 ``AgentRun.retrieval_calls`` 条目对齐：
    ``{query, retriever, source, top_k, chunks, citations, status, error}``。
    """
    base: dict[str, Any] = {
        "query": str(query or ""),
        "retriever": "dataset_rag",
        "source": str(dataset_id or ""),
        "top_k": max(1, int(top_k)),
        "chunks": [],
        "citations": [],
        "status": "completed",
        "error": "",
    }
    if not str(dataset_id or "").strip():
        base["status"] = "skipped"
        return base
    try:
        from app.application.dataset_rag_app_service import (
            get_agent_dataset_access_context,
            get_dataset_rag_app_service,
        )

        access = get_agent_dataset_access_context(runtime_context or {})
        res = get_dataset_rag_app_service().query(
            dataset_id=str(dataset_id).strip(),
            query=str(query or "").strip(),
            top_k=base["top_k"],
            tenant_id=access.tenant_id,
            access_context=access,
        )
    except RECOVERABLE_ERRORS:
        logger.debug("knowledge recall skipped (dataset=%s)", dataset_id, exc_info=True)
        base["status"] = "failed"
        base["error"] = "knowledge recall unavailable"
        return base
    if not isinstance(res, dict):
        base["status"] = "failed"
        base["error"] = "knowledge recall returned invalid payload"
        return base
    raw_chunks = res.get("chunks")
    raw_citations = res.get("citations")
    chunks = raw_chunks if isinstance(raw_chunks, list) else []
    citations = raw_citations if isinstance(raw_citations, list) else []
    if res.get("success") is not True:
        base["status"] = "failed"
        base["error"] = str(res.get("message") or "knowledge recall failed")[:500]
        return base
    base["chunks"] = [c for c in chunks if isinstance(c, dict)]
    base["citations"] = [c for c in citations if isinstance(c, dict)]
    return base


def completion_usage(completion: Any) -> dict[str, int]:
    """从 OpenAI 兼容 completion 对象/ dict 提取 token 用量。

    缺失字段一律按 0 处理；同时兼容 ``dict``（httpx JSON）与对象属性两种形态。
    """
    usage = getattr(completion, "usage", None)
    if usage is None and isinstance(completion, dict):
        usage = completion.get("usage")

    def _num(holder: Any, key: str) -> int:
        value = getattr(holder, key, None)
        if value is None and isinstance(holder, dict):
            value = holder.get(key)
        try:
            return max(0, int(value or 0))
        except (TypeError, ValueError):
            return 0

    if usage is None:
        return {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    prompt = _num(usage, "prompt_tokens")
    completion_tokens = _num(usage, "completion_tokens")
    total = _num(usage, "total_tokens") or (prompt + completion_tokens)
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion_tokens,
        "total_tokens": total,
    }


def meter_llm_call(
    *,
    source: str,
    model: str,
    usage: dict[str, int] | None = None,
    run_id: str = "",
    user_id: str = "",
    provider: str = "",
    provider_id: str = "",
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """统一 LLM 计量入口：写 model_usage 账本（best-effort，失败返回 None）。

    计费是主链路的硬性接缝，不经过 ``agent_runtime_hooks_enabled`` 开关。
    """
    tokens = usage or {}
    try:
        from app.infrastructure.billing.model_usage import record_model_usage

        return record_model_usage(
            run_id=str(run_id or ""),
            user_id=str(user_id or ""),
            provider_id=str(provider_id or ""),
            provider=str(provider or ""),
            model=str(model or ""),
            prompt_tokens=int(tokens.get("prompt_tokens") or 0),
            completion_tokens=int(tokens.get("completion_tokens") or 0),
            total_tokens=int(tokens.get("total_tokens") or 0),
            source=str(source or ""),
            metadata=dict(metadata or {}),
        )
    except RECOVERABLE_ERRORS:
        logger.debug("meter_llm_call failed (source=%s)", source, exc_info=True)
        return None


def _terminal_candidate(
    owner: str, metadata: dict[str, Any], feedback_id: str, tool_calls: tuple[tuple[str, str], ...]
) -> dict[str, Any]:
    from app.application.agent_orchestrator.tool_spec import build_tool_specs_v2
    from app.domain.shared_services.user_memory_service import get_user_memory_service
    from app.domain.task_lifecycle.adapters import AGENT_TERMINAL_STATES
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest as canonical_hash

    key = f"agent_run:{feedback_id}"
    authority = get_user_memory_service()
    # As in enterprise outcome observation, replay must respect the original
    # review even if the host tool registry or the owner's corrected key changes.
    with authority._store.transaction():
        for record in authority.list_memories(owner):
            revisions = [row.get("previous") or {} for row in record.get("history") or []]
            originals = [row for row in revisions if row.get("key") == key]
            if record.get("key") != key and not originals:
                continue
            if record.get("source") != "workflow_observation":
                return {"success": False, "error_code": "memory_source_conflict"}
            if record.get("status") == "deleted" or any(
                row.get("fingerprint") != record.get("fingerprint") for row in originals
            ):
                return {"success": True, "created": False}
            return {"success": True, "created": False, "candidate": record}

        calls = [pair for pair in dict.fromkeys(tool_calls) if pair not in _EPHEMERAL_MEMORY_TOOL_CALLS]
        if tool_calls and not calls:
            return {
                "success": True,
                "created": False,
                "skipped": True,
                "reason": "observation_only_run",
            }
        tools = {tool for tool, _ in calls}
        # One native tool can use its exact registry slice. MCP still refreshes providers.
        single_tool = next(iter(tools)) if len(tools) == 1 else None
        catalogue = build_tool_specs_v2(tool_id=single_tool) if tools else {}
        actions = [f"{tool}.{action}" for tool, action in calls if (tool, action) in catalogue]
        status = metadata.get("status")
        verification = metadata.get("verification_status")
        evidence_sha256 = str(metadata.get("evidence_sha256") or "")
        # Model output, task text, ERP fields and errors belong to their original
        # authority. Only the host action names and receipt references are recallable.
        return authority.propose_memory_candidate(
            owner,
            "episodic",
            key,
            {
                "actions": actions,
                "status": status if status in AGENT_TERMINAL_STATES else "unknown",
                "verification_status": verification
                if verification in {"verified", "failed", "inconclusive", "pending", "not_required"}
                else "not_verified",
            },
            source="workflow_observation",
            evidence=[
                {
                    "source": "run_ledger",
                    "feedback_id": feedback_id,
                    "run_sha256": canonical_hash(metadata["run_id"]),
                    "task_sha256": canonical_hash(
                        [
                            metadata.get("root_run_id"),
                            metadata.get("task_id"),
                            metadata.get("turn_id"),
                        ]
                    ),
                    **(
                        {"evidence_sha256": evidence_sha256}
                        if re.fullmatch(r"[0-9a-f]{64}", evidence_sha256)
                        else {}
                    ),
                }
            ],
        )


def record_run_outcome(
    *,
    user_id: str,
    task: str,
    summary: str,
    success: bool,
    session_id: str,
    metadata: dict[str, Any],
    context: dict[str, Any],
    tool_calls: tuple[tuple[str, str], ...] = (),
) -> dict[str, Any]:
    """Record the transcript and submit an observed candidate for MemoryV2 review."""
    from sqlalchemy.exc import TimeoutError as SQLAlchemyTimeoutError

    from app.application.agent_task_context import scoped_conversation_user_id
    from app.application.ai_chat.conversation_history import (
        _storage_safe,
        authorized_memory_context,
    )
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest as canonical_hash

    receipt: dict[str, Any] = {
        "memory_status": "skipped",
        "remembered": False,
        "conversation_status": "skipped",
    }
    if not memory_capture_enabled(context):
        return {**receipt, "reason": "memory_capture_disabled"}
    run_id = str(metadata.get("run_id") or "")
    feedback_id = str(metadata.get("feedback_id") or "")
    if not run_id or not feedback_id or not (task or summary):
        return {**receipt, "reason": "terminal_receipt_missing"}
    if not re.fullmatch(r"[0-9a-f]{64}", feedback_id):
        feedback_id = canonical_hash(feedback_id)
    conversation_id = context.get("conversation_id") or context.get("session_id")
    context = {**context, "conversation_id": conversation_id or run_id}
    conversation_owner = scoped_conversation_user_id(user_id, context)
    if (
        user_id not in {str(context.get("user_id") or ""), conversation_owner}
        or (session_id and session_id != conversation_id)
        or (context.get("session_id") and context["session_id"] != session_id)
    ):
        return {**receipt, "reason": "memory_owner_unavailable"}
    try:
        authorized = authorized_memory_context(
            conversation_owner, context, write=True, raise_on_unavailable=True
        )
    except (SQLAlchemyTimeoutError, *RECOVERABLE_ERRORS):
        return {**receipt, "memory_status": "unavailable", "reason": "memory_authority_unavailable"}
    if authorized is None:
        return {**receipt, "reason": "memory_owner_unavailable"}

    # Child runs share their parent's conversation context; only root turns append to user chat.
    if session_id and not context.get("parent_run_id"):
        from sqlalchemy.exc import SQLAlchemyError

        from app.domain.shared_services.conversation_service import (
            ConversationRevisionError,
            ConversationService,
        )

        try:
            # Legacy receipts without a bound revision can only append to an
            # untouched transcript. An explicit invalid revision may never disable the fence.
            revision = context.get("_conversation_revision", 0)
            if type(revision) is not int or revision < 0:
                raise ConversationRevisionError(
                    "terminal receipt has an invalid conversation revision"
                )
            serialized = json_dumps_safe(_storage_safe({"kind": "agent_run", **metadata}))
            messages = [
                {
                    "role": role,
                    "content": _storage_safe(str(content))[:_SHORT_TERM_MAX_CHARS],
                    "metadata": serialized,
                    "idempotency_key": f"agent-feedback:{feedback_id}:{suffix}",
                }
                for role, content, suffix in (
                    ("user", task, "task"),
                    ("assistant", summary, "result"),
                )
                if content
            ]
            ConversationService().save_turn(
                session_id=session_id,
                user_id=str(context["user_id"]),
                expected_revision=revision,
                messages=messages,
            )
            receipt["conversation_status"] = "written"
        except (PermissionError, ConversationRevisionError):
            return {
                **receipt,
                "conversation_status": "denied",
                "reason": "conversation_binding_denied",
            }
        except (SQLAlchemyError, *RECOVERABLE_ERRORS):
            logger.debug("Terminal conversation receipt unavailable", exc_info=True)
            # Until save_turn checks the original revision, this turn may have been withdrawn.
            return {
                **receipt,
                "conversation_status": "unavailable",
                "memory_status": "unavailable",
                "reason": "conversation_write_unconfirmed",
            }

    # Only the frozen enterprise observation can describe business success.
    # Preserve authorized transcripts and failed-attempt feedback separately.
    if success and context.get("enterprise_cognition"):
        return {**receipt, "reason": "enterprise_outcome_required"}

    try:
        if (
            authorized_memory_context(
                conversation_owner, context, write=True, raise_on_unavailable=True
            )
            != authorized
        ):
            return {**receipt, "reason": "memory_owner_unavailable"}
        result = _terminal_candidate(authorized[0], metadata, feedback_id, tool_calls)
        if not result.get("success"):
            return {
                **receipt,
                "memory_status": "unavailable",
                "reason": result.get("error_code") or "memory_write_unconfirmed",
            }
        if result.get("skipped"):
            return {**receipt, "reason": result.get("reason") or "terminal_memory_skipped"}
        record = result.get("candidate") or {}
        if not record and result.get("created") is False:
            return {**receipt, "memory_status": "withdrawn"}
        status = record.get("status")
        if status in {"pending", "active", "rejected"} and record.get("memory_id"):
            return {
                **receipt,
                "memory_status": status,
                "memory_id": record["memory_id"],
                "remembered": status == "active",
            }
    except (SQLAlchemyTimeoutError, *RECOVERABLE_ERRORS):
        logger.debug("Terminal memory candidate unavailable", exc_info=True)
    return {**receipt, "memory_status": "unavailable", "reason": "memory_write_unconfirmed"}


def remember_run_outcome(
    *,
    user_id: str,
    task: str,
    summary: str,
    success: bool = True,
    session_id: str = "",
    metadata: dict[str, Any] | None = None,
    context: dict[str, Any] | None = None,
) -> bool:
    """Compatibility API returning whether either authorized write was acknowledged."""
    receipt = record_run_outcome(
        user_id=user_id,
        task=task,
        summary=summary,
        success=success,
        session_id=session_id,
        metadata=metadata or {},
        context=context or {},
    )
    return receipt["conversation_status"] == "written" or receipt["memory_status"] in {
        "pending",
        "active",
    }


def json_dumps_safe(payload: dict[str, Any]) -> str:
    try:
        import json

        return json.dumps(payload, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        return "{}"


__all__ = [
    "agent_runtime_hooks_enabled",
    "completion_usage",
    "json_dumps_safe",
    "memory_capture_enabled",
    "meter_llm_call",
    "recall_knowledge_context",
    "record_run_outcome",
    "remember_run_outcome",
]
