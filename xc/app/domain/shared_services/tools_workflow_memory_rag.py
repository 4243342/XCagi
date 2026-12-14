"""知识库域工作流路由：dataset_rag / memory_v2。"""

from __future__ import annotations

import logging
from typing import Any

from app.domain.dataset_rag.metadata_condition import with_query_tags

logger = logging.getLogger(__name__)


def _positive_float(value: Any) -> float | None:
    """正数参数（如 max_age_hours）；缺省/非法/非正数都表示不启用。"""
    if value in (None, ""):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _retrieval_mode(value: Any) -> str:
    """检索模式；非法值回落到默认 hybrid 而不是报错。"""
    cleaned = str(value or "hybrid").strip().lower()
    return cleaned if cleaned in {"hybrid", "vector", "keyword"} else "hybrid"


def _weight(value: Any, default: float = 1.0) -> float:
    """RRF 通道权重：0–10，缺省/非法回落默认 1.0。"""
    if value in (None, ""):
        return default
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if 0.0 <= number <= 10.0 else default


def _registered_router_dataset_rag(
    action: str, params: dict, runtime_context: dict, profile: str, user_message: str
) -> dict:
    dataset_id = str(params.get("dataset_id") or "").strip()
    if not dataset_id and action != "multi_query":
        return {"success": False, "message": f"dataset_rag.{action} 缺少 dataset_id 参数"}
    from app.application.dataset_rag_app_service import (
        DATASET_READ_PERMISSION,
        DATASET_WRITE_PERMISSION,
        DatasetAccessContext,
        get_agent_dataset_access_context,
        get_dataset_rag_app_service,
        read_document_ingest_denial,
    )

    def as_bool(value: Any, *, default: bool = False) -> bool:
        if value is None:
            return default
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            cleaned = value.strip().lower()
            if not cleaned:
                return default
            if cleaned in {"1", "true", "yes", "on"}:
                return True
            if cleaned in {"0", "false", "no", "off"}:
                return False
        return bool(value)

    def as_int(value: Any, default: int) -> int:
        if value in (None, ""):
            return default
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    def as_float(value: Any, default: float) -> float:
        if value in (None, ""):
            return default
        try:
            number = float(value)
        except (TypeError, ValueError):
            return default
        return max(0.0, min(number, 1.0))

    def as_dict(value: Any) -> dict[str, Any]:
        return dict(value) if isinstance(value, dict) else {}

    bound_access = get_agent_dataset_access_context(runtime_context)
    # An omitted tenant means the authenticated task's tenant. In particular,
    # a dataset-admin grant must not turn an owned import into a global default.
    params = {**params, "tenant_id": str(params.get("tenant_id") or bound_access.tenant_id)}
    if action == "ingest_document":
        denial = read_document_ingest_denial(
            dataset_id=dataset_id,
            document_id=str(params.get("document_id") or ""),
            tenant_id=params["tenant_id"],
            access_context=bound_access,
        )
        if denial is not None:
            return {**denial, "dataset_id": dataset_id}
    service = get_dataset_rag_app_service()

    def access_context(_required_permission: str) -> DatasetAccessContext:
        return bound_access

    def refresh_access() -> DatasetAccessContext | None:
        from app.infrastructure.auth.agent_mod_scope import AgentModAuthorizationError

        try:
            return get_agent_dataset_access_context(runtime_context)
        except AgentModAuthorizationError:
            return None

    def finalize(result: dict[str, Any], **defaults: Any) -> dict[str, Any]:
        result.setdefault("success", bool(result.get("success", False)))
        for key, value in defaults.items():
            result.setdefault(key, value)
        return result

    if action == "ingest_document":
        result = service.ingest_document(
            dataset_id=dataset_id,
            source=str(params.get("source") or ""),
            text=str(params.get("text") or ""),
            file_path=str(params.get("file_path") or ""),
            document_id=str(params.get("document_id") or ""),
            chunk_strategy=str(params.get("chunk_strategy") or "semantic"),
            chunk_size=as_int(params.get("chunk_size"), 500),
            chunk_overlap=as_int(params.get("chunk_overlap"), 50),
            metadata=as_dict(params.get("metadata")),
            tenant_id=str(params.get("tenant_id") or ""),
            version=params.get("version") or "",
            version_label=str(params.get("version_label") or ""),
            allow_duplicate=as_bool(params.get("allow_duplicate"), default=False),
            access_context=access_context(DATASET_WRITE_PERMISSION),
        )
        return finalize(result, dataset_id=dataset_id)
    if action == "query":
        query = str(params.get("query") or params.get("question") or user_message or "").strip()
        if not query:
            return {"success": False, "message": "dataset_rag.query 缺少 query 参数"}
        top_k = as_int(params.get("top_k"), 5)
        tenant_id = str(params.get("tenant_id") or "")
        version = params.get("version") or ""
        metadata_filter = with_query_tags(
            as_dict(params.get("metadata_filter")), params.get("tags")
        )
        rerank = as_bool(params.get("rerank"), default=False)
        read_context = access_context(DATASET_READ_PERMISSION)
        include_answer = as_bool(params.get("include_answer"), default=True)
        raw_history = params.get("history")
        history = raw_history if isinstance(raw_history, list) else []
        min_relevance = as_float(params.get("min_relevance"), 0.0)
        mmr_lambda = as_float(params.get("mmr_lambda"), 0.0)
        retrieval_mode = _retrieval_mode(params.get("retrieval_mode"))
        vector_weight = _weight(params.get("vector_weight"))
        keyword_weight = _weight(params.get("keyword_weight"))
        expand_section = as_bool(params.get("expand_section"), default=False)
        if include_answer:
            result = service.answer(
                dataset_id=dataset_id,
                query=query,
                top_k=top_k,
                tenant_id=tenant_id,
                version=version,
                metadata_filter=metadata_filter,
                rerank=rerank,
                rerank_score_threshold=params.get("rerank_score_threshold"),
                access_context=read_context,
                history=history,
                min_relevance=min_relevance,
                max_context_chars=as_int(params.get("max_context_chars"), 0),
                mmr_lambda=mmr_lambda,
                retrieval_mode=retrieval_mode,
                vector_weight=vector_weight,
                keyword_weight=keyword_weight,
                expand_section=expand_section,
            )
        else:
            result = service.query(
                dataset_id=dataset_id,
                query=query,
                top_k=top_k,
                tenant_id=tenant_id,
                version=version,
                metadata_filter=metadata_filter,
                rerank=rerank,
                rerank_score_threshold=params.get("rerank_score_threshold"),
                access_context=read_context,
                context_window=as_int(params.get("context_window"), 0),
                history=history,
                min_relevance=min_relevance,
                mmr_lambda=mmr_lambda,
                retrieval_mode=retrieval_mode,
                vector_weight=vector_weight,
                keyword_weight=keyword_weight,
                expand_section=expand_section,
            )
        return finalize(
            result, dataset_id=dataset_id, query=query, chunks=[], citations=[], answer=""
        )
    if action == "multi_query":
        raw_ids = params.get("dataset_ids")
        dataset_ids = [str(value) for value in raw_ids] if isinstance(raw_ids, list) else []
        dataset_ids = [value for value in dataset_ids if value.strip()]
        query = str(params.get("query") or params.get("question") or user_message or "").strip()
        if not query:
            return {"success": False, "message": "dataset_rag.multi_query 缺少 query 参数"}
        if not dataset_ids:
            return {"success": False, "message": "dataset_rag.multi_query 缺少 dataset_ids 参数"}
        raw_history = params.get("history")
        history = raw_history if isinstance(raw_history, list) else []
        metadata_filter = with_query_tags(
            as_dict(params.get("metadata_filter")), params.get("tags")
        )
        shared: dict[str, Any] = {
            "dataset_ids": dataset_ids,
            "query": query,
            "top_k": as_int(params.get("top_k"), 5),
            "tenant_id": str(params.get("tenant_id") or ""),
            "version": params.get("version") or "",
            "metadata_filter": metadata_filter,
            "rerank": as_bool(params.get("rerank"), default=False),
            "rerank_score_threshold": params.get("rerank_score_threshold"),
            "access_context": access_context(DATASET_READ_PERMISSION),
            "history": history,
            "min_relevance": as_float(params.get("min_relevance"), 0.0),
            "mmr_lambda": as_float(params.get("mmr_lambda"), 0.0),
            "retrieval_mode": _retrieval_mode(params.get("retrieval_mode")),
            "vector_weight": _weight(params.get("vector_weight")),
            "keyword_weight": _weight(params.get("keyword_weight")),
            "expand_section": as_bool(params.get("expand_section"), default=False),
        }
        if as_bool(params.get("include_answer"), default=True):
            result = service.multi_answer(
                **shared, max_context_chars=as_int(params.get("max_context_chars"), 0)
            )
        else:
            result = service.multi_query(
                **shared, context_window=as_int(params.get("context_window"), 0)
            )
        return finalize(
            result, dataset_ids=dataset_ids, query=query, chunks=[], citations=[], answer=""
        )
    if action == "refresh_document":
        document_id = str(params.get("document_id") or "").strip()
        if not document_id:
            return {
                "success": False,
                "message": "dataset_rag.refresh_document 缺少 document_id 参数",
            }
        result = service.refresh_document(
            dataset_id=dataset_id,
            document_id=document_id,
            tenant_id=str(params.get("tenant_id") or ""),
            access_context=access_context(DATASET_WRITE_PERMISSION),
            refresh_access=refresh_access,
        )
        return finalize(result, dataset_id=dataset_id, document_id=document_id)
    if action == "refresh_documents":
        result = service.refresh_documents(
            dataset_id=dataset_id,
            tenant_id=str(params.get("tenant_id") or ""),
            access_context=access_context(DATASET_WRITE_PERMISSION),
            limit=as_int(params.get("limit"), 50),
            max_age_hours=_positive_float(params.get("max_age_hours")),
            refresh_access=refresh_access,
        )
        return finalize(result, dataset_id=dataset_id, documents=[])
    if action == "diff_versions":
        source = str(params.get("source") or "").strip()
        from_version = params.get("from_version") or ""
        if not source:
            return {"success": False, "message": "dataset_rag.diff_versions 缺少 source 参数"}
        if not from_version:
            return {"success": False, "message": "dataset_rag.diff_versions 缺少 from_version 参数"}
        result = service.diff_versions(
            dataset_id=dataset_id,
            source=source,
            tenant_id=str(params.get("tenant_id") or ""),
            from_version=from_version,
            to_version=params.get("to_version") or "latest",
            access_context=access_context(DATASET_READ_PERMISSION),
        )
        return finalize(result, dataset_id=dataset_id, source=source)
    if action == "rollback_version":
        source = str(params.get("source") or "").strip()
        target_version = params.get("target_version") or ""
        if not source:
            return {"success": False, "message": "dataset_rag.rollback_version 缺少 source 参数"}
        if not target_version:
            return {
                "success": False,
                "message": "dataset_rag.rollback_version 缺少 target_version 参数",
            }
        result = service.rollback_document_version(
            dataset_id=dataset_id,
            source=source,
            tenant_id=str(params.get("tenant_id") or ""),
            target_version=target_version,
            metadata=as_dict(params.get("metadata")),
            access_context=access_context(DATASET_WRITE_PERMISSION),
        )
        return finalize(result, dataset_id=dataset_id, source=source)
    if action == "rebuild_index":
        result = service.start_rebuild_index(
            dataset_id=dataset_id,
            tenant_id=str(params.get("tenant_id") or ""),
            metadata_filter=as_dict(params.get("metadata_filter")),
            background=as_bool(params.get("background"), default=True),
            max_attempts=as_int(params.get("max_attempts"), 1),
            access_context=access_context(DATASET_WRITE_PERMISSION),
        )
        return finalize(result, dataset_id=dataset_id)
    if action == "cancel_rebuild":
        job_id = str(params.get("job_id") or "").strip()
        if not job_id:
            return {"success": False, "message": "dataset_rag.cancel_rebuild 缺少 job_id 参数"}
        result = service.cancel_rebuild_job(
            dataset_id, job_id, access_context=access_context(DATASET_WRITE_PERMISSION)
        )
        return finalize(result, dataset_id=dataset_id, job_id=job_id)
    if action == "clear_dataset":
        write_context = access_context(DATASET_WRITE_PERMISSION)
        if dataset_id == "persy-knowledge":
            from app.application.persy_memory_app_service import (
                get_persy_memory_app_service,
            )

            result = get_persy_memory_app_service().clear_memories(access_context=write_context)
        else:
            result = service.clear_dataset(
                dataset_id,
                tenant_id=str(params.get("tenant_id") or ""),
                access_context=write_context,
            )
        return finalize(result, dataset_id=dataset_id)
    if action == "update_document_acl":
        document_id = str(params.get("document_id") or "").strip()
        if not document_id:
            return {
                "success": False,
                "message": "dataset_rag.update_document_acl 缺少 document_id 参数",
            }
        result = service.update_document_acl(
            dataset_id,
            document_id,
            acl=as_dict(params.get("acl")),
            access_context=access_context(DATASET_WRITE_PERMISSION),
        )
        return finalize(result, dataset_id=dataset_id, document_id=document_id)
    if action == "delete_document":
        document_id = str(params.get("document_id") or "").strip()
        if not document_id:
            return {
                "success": False,
                "message": "dataset_rag.delete_document 缺少 document_id 参数",
            }
        result = service.delete_document(
            dataset_id, document_id, access_context=access_context(DATASET_WRITE_PERMISSION)
        )
        return finalize(result, dataset_id=dataset_id, document_id=document_id)
    return {"success": False, "message": f"未注册的 dataset_rag 动作: {action}"}


def _registered_router_memory_v2(
    action: str, params: dict, runtime_context: dict, profile: str, user_message: str
) -> dict:
    from app.application.agent_task_context import authorized_personal_memory_id
    from app.domain.shared_services.user_memory_service import get_user_memory_service

    service = get_user_memory_service()
    user_id = authorized_personal_memory_id(runtime_context)
    if not user_id:
        return {
            "success": False,
            "error_code": "memory_scope_denied",
            "message": "需要有效的用户记忆作用域",
        }
    owner = str(runtime_context.get("local_user_id") or runtime_context.get("actor_id") or "")
    if any(str(params.get(key) or owner) != owner for key in ("user_id", "userId")):
        return {
            "success": False,
            "error_code": "memory_scope_denied",
            "message": "只能访问当前账户的记忆",
        }

    def as_float(value: Any, default: float) -> tuple[float, str]:
        if value in (None, ""):
            return (default, "")
        try:
            return (float(value), "")
        except (TypeError, ValueError):
            return (default, "confidence 必须是数字")

    if action == "propose_candidate":
        memory_type = str(params.get("memory_type") or params.get("type") or "preference").strip()
        key = str(params.get("key") or "").strip()
        if not key:
            return {"success": False, "message": "memory_v2.propose_candidate 缺少 key 参数"}
        if "value" not in params:
            return {"success": False, "message": "memory_v2.propose_candidate 缺少 value 参数"}
        confidence, error = as_float(params.get("confidence"), 0.5)
        if error:
            return {"success": False, "message": error}
        try:
            return service.propose_memory_candidate(
                user_id,
                memory_type,
                key,
                params.get("value"),
                source=str(params.get("source") or "memory_v2_api"),
                confidence=confidence,
                evidence=(
                    params.get("evidence") if isinstance(params.get("evidence"), list) else None
                ),
            )
        except ValueError as exc:
            return {"success": False, "message": str(exc)}
    memory_id = str(params.get("memory_id") or params.get("id") or "").strip()
    if not memory_id:
        return {"success": False, "message": f"memory_v2.{action} 缺少 memory_id 参数"}
    if action == "confirm":
        correction = (
            params.get("correction") if isinstance(params.get("correction"), dict) else None
        )
        return service.confirm_memory_candidate(user_id, memory_id, correction=correction)
    if action == "reject":
        return service.reject_memory_candidate(
            user_id, memory_id, reason=str(params.get("reason") or "")
        )
    if action == "correct":
        return service.correct_memory(
            user_id,
            memory_id,
            value=params.get("value") if "value" in params else None,
            key=str(params.get("key")) if "key" in params else None,
            reason=str(params.get("reason") or ""),
        )
    if action == "delete":
        return service.delete_memory(user_id, memory_id, reason=str(params.get("reason") or ""))
    return {"success": False, "message": f"未注册的 memory_v2 动作: {action}"}
