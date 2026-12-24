"""Public dataset application API and dependency composition root."""

from __future__ import annotations

import multiprocessing
import threading
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any, cast

from app.application.dataset_rag.access_policy import (
    DATASET_ADMIN_PERMISSION as DATASET_ADMIN_PERMISSION,
)
from app.application.dataset_rag.access_policy import (
    DATASET_READ_PERMISSION as DATASET_READ_PERMISSION,
)
from app.application.dataset_rag.access_policy import (
    DATASET_WRITE_PERMISSION as DATASET_WRITE_PERMISSION,
)
from app.application.dataset_rag.access_policy import (
    _coerce_access_context as _coerce_access_context,
)
from app.application.dataset_rag.access_policy import (
    _dataset_permission_denied as _dataset_permission_denied,
)
from app.application.dataset_rag.access_policy import (
    _ensure_dataset_permission as _ensure_dataset_permission,
)
from app.application.dataset_rag.access_policy import (
    _ensure_tenant_allowed as _ensure_tenant_allowed,
)
from app.application.dataset_rag.access_policy import (
    _has_dataset_permission as _has_dataset_permission,
)
from app.application.dataset_rag.access_policy import (
    _resolve_tenant_for_access as _resolve_tenant_for_access,
)
from app.application.dataset_rag.answers import DatasetAnswers
from app.application.dataset_rag.answers import (
    _resolve_max_context_chars as _resolve_max_context_chars,
)
from app.application.dataset_rag.api_keys import DatasetApiKeyStore
from app.application.dataset_rag.dataset_transfer import DatasetTransfer
from app.application.dataset_rag.document_acl import document_visible_to
from app.application.dataset_rag.document_lifecycle import (
    _DATASET_DOWNLOAD_ERRORS as _DATASET_DOWNLOAD_ERRORS,
)
from app.application.dataset_rag.document_lifecycle import DocumentLifecycle
from app.application.dataset_rag.document_parser import DocumentParser
from app.application.dataset_rag.feedback import DatasetFeedbackStore
from app.application.dataset_rag.knowledge_graph import (
    _GRAPH_TOPIC_METADATA_KEYS as _GRAPH_TOPIC_METADATA_KEYS,
)
from app.application.dataset_rag.knowledge_graph import (
    _GRAPH_TOPIC_STOPWORDS as _GRAPH_TOPIC_STOPWORDS,
)
from app.application.dataset_rag.knowledge_graph import (
    _build_knowledge_graph_payload as _build_knowledge_graph_payload,
)
from app.application.dataset_rag.knowledge_graph import _clean_graph_label as _clean_graph_label
from app.application.dataset_rag.knowledge_graph import (
    _extract_graph_topics as _extract_graph_topics,
)
from app.application.dataset_rag.knowledge_graph import _graph_chunk_node_id as _graph_chunk_node_id
from app.application.dataset_rag.knowledge_graph import _graph_excerpt as _graph_excerpt
from app.application.dataset_rag.knowledge_graph import (
    _graph_knowledge_label as _graph_knowledge_label,
)
from app.application.dataset_rag.knowledge_graph import _graph_source_label as _graph_source_label
from app.application.dataset_rag.knowledge_graph import (
    _graph_topic_candidates as _graph_topic_candidates,
)
from app.application.dataset_rag.knowledge_graph import (
    _public_graph_metadata as _public_graph_metadata,
)
from app.application.dataset_rag.knowledge_graph import _select_graph_chunks as _select_graph_chunks
from app.application.dataset_rag.models import DatasetAccessContext as DatasetAccessContext
from app.application.dataset_rag.models import DatasetDocument as DatasetDocument
from app.application.dataset_rag.models import DatasetRebuildJob as DatasetRebuildJob
from app.application.dataset_rag.models import _chunk_to_dict as _chunk_to_dict
from app.application.dataset_rag.models import _citation_to_dict as _citation_to_dict
from app.application.dataset_rag.models import _clean_key as _clean_key
from app.application.dataset_rag.models import _DatasetState as _DatasetState
from app.application.dataset_rag.models import _dict_to_retrieved_chunk as _dict_to_retrieved_chunk
from app.application.dataset_rag.models import _document_from_dict as _document_from_dict
from app.application.dataset_rag.models import _rebuild_job_from_dict as _rebuild_job_from_dict
from app.application.dataset_rag.models import _source_synced_at as _source_synced_at
from app.application.dataset_rag.models import _stable_document_id as _stable_document_id
from app.application.dataset_rag.models import _utc_now_iso as _utc_now_iso
from app.application.dataset_rag.public_access import DatasetPublicAccess
from app.application.dataset_rag.quality_review import DatasetQualityReview
from app.application.dataset_rag.query_gaps import DatasetQueryGapStore
from app.application.dataset_rag.rebuild_coordinator import (
    REBUILD_TERMINAL_STATUSES as REBUILD_TERMINAL_STATUSES,
)
from app.application.dataset_rag.rebuild_coordinator import (
    _empty_rebuild_queue_summary as _empty_rebuild_queue_summary,
)
from app.application.dataset_rag.rebuild_coordinator import (
    read_rebuild_job,
)
from app.application.dataset_rag.repository import DatasetRepository
from app.application.dataset_rag.retrieval import DatasetRetrieval
from app.application.dataset_rag.retrieval_policy import (
    _deterministic_answer as _deterministic_answer,
)
from app.application.dataset_rag.retrieval_policy import _filter_chunks as _filter_chunks
from app.application.dataset_rag.retrieval_policy import _metadata_matches as _metadata_matches
from app.application.dataset_rag.retrieval_policy import _rerank_chunks as _rerank_chunks
from app.application.dataset_rag.retrieval_policy import (
    _tokenize_for_rerank as _tokenize_for_rerank,
)
from app.application.dataset_rag.retrieval_policy import (
    evidence_grounding as evidence_grounding,
)
from app.application.dataset_rag.retrieval_policy import (
    resolve_min_relevance as resolve_min_relevance,
)
from app.application.dataset_rag.source_refresh import DatasetSourceRefresh
from app.application.dataset_rag.status import DatasetStatus
from app.application.dataset_rag.storage_runtime import (
    DatasetStorageRuntime,
    _default_storage_path,
    _resolve_max_concurrent_rebuild_jobs,
    build_vector_backend,
)
from app.application.dataset_rag.vector_index import VectorIndexService
from app.application.dataset_rag.vector_index import _embedding_metadata as _embedding_metadata
from app.application.dataset_rag.vector_index import (
    _semantic_embedding_available as _semantic_embedding_available,
)
from app.infrastructure.rag import (
    HybridRetriever,
    RetrievedChunk,
    SemanticChunker,
    get_default_embedder,
)
from app.infrastructure.rag.citation_tracker import CitationTracker
from app.infrastructure.rag.dataset_vector_index import (
    DatasetVectorIndexBackend,
    DatasetVectorPgIndex,
    DatasetVectorSQLiteIndex,
)
from app.utils.path_io.path_utils import get_app_data_dir, get_upload_dir


def get_agent_dataset_access_context(runtime_context: dict[str, Any]) -> DatasetAccessContext:
    """Bind an agent's dataset request to the existing live authorization adapter."""
    from app.infrastructure.auth.agent_mod_scope import agent_dataset_access_context

    return cast("DatasetAccessContext", agent_dataset_access_context(runtime_context))


def refresh_agent_dataset_access_context(
    runtime_context: dict[str, Any],
) -> DatasetAccessContext | None:
    """Return no write authority when the original actor grant has been revoked."""
    from app.infrastructure.auth.agent_mod_scope import AgentModAuthorizationError

    try:
        return get_agent_dataset_access_context(runtime_context)
    except AgentModAuthorizationError:
        return None


def _build_dataset_vector_index_backend(
    *, backend_name: str | None, storage_path: Path, vector_index_path: str | Path | None
) -> DatasetVectorIndexBackend | None:
    return build_vector_backend(
        backend_name=backend_name,
        storage_path=storage_path,
        vector_index_path=vector_index_path,
        sqlite_index=DatasetVectorSQLiteIndex,
        pg_index=DatasetVectorPgIndex,
    )


class DatasetRagApplicationService(DatasetStorageRuntime):
    """Compose dataset persistence, document lifecycle, retrieval, and rebuild workers."""

    def __init__(
        self,
        *,
        embedder: Callable[[str], list[float]] | None = None,
        allowed_roots: list[Path] | None = None,
        storage_path: str | Path | None = None,
        max_concurrent_rebuild_jobs: int | None = None,
        rebuild_workers_enabled: bool = True,
        rebuild_queue_only: bool = False,
        vector_index_backend: DatasetVectorIndexBackend | None = None,
        vector_index_backend_name: str | None = None,
        vector_index_path: str | Path | None = None,
    ) -> None:
        chosen_embedder = embedder if embedder is not None else get_default_embedder()
        chosen_path = Path(storage_path).resolve() if storage_path else _default_storage_path()
        backend = (
            vector_index_backend
            if vector_index_backend is not None
            else _build_dataset_vector_index_backend(
                backend_name=vector_index_backend_name,
                storage_path=chosen_path,
                vector_index_path=vector_index_path,
            )
        )
        parser = DocumentParser(
            chunker=SemanticChunker(embedder=chosen_embedder),
            allowed_roots=allowed_roots,
            default_roots=lambda: [
                Path(get_upload_dir()).resolve(),
                Path(get_app_data_dir()).resolve(),
                Path.cwd().resolve(),
            ],
        )
        super().__init__(
            storage_path=chosen_path,
            parser=parser,
            vector=VectorIndexService(backend=backend, embedder=chosen_embedder),
            queue_only=rebuild_queue_only,
            max_concurrent_jobs=_resolve_max_concurrent_rebuild_jobs(max_concurrent_rebuild_jobs),
            workers_enabled=bool(rebuild_workers_enabled),
        )
        self._feedback = DatasetFeedbackStore(chosen_path.with_name("dataset_feedback.json"))
        self._query_gaps = DatasetQueryGapStore(chosen_path.with_name("dataset_query_gaps.json"))
        self._api_keys = DatasetApiKeyStore(chosen_path.with_name("dataset_api_keys.json"))
        self._documents = DocumentLifecycle(
            repository=self._repository,
            parser=self._parser,
            vector=self._vector,
            renumber=lambda state: self._renumber_chunks(state),
        )
        self._status = DatasetStatus(repository=self._repository, rebuild=self._rebuild)
        self._retrieval = DatasetRetrieval(
            repository=self._repository,
            vector=self._vector,
            retriever_factory=lambda **kwargs: HybridRetriever(**kwargs),
            nonsemantic_default_embedder=(embedder is None and not _semantic_embedding_available()),
        )
        self._sources = DatasetSourceRefresh(
            self._repository,
            self._documents,
            lambda *args, **options: self.refresh_document(*args, **options),
        )
        self._quality = DatasetQualityReview(self._repository, self._feedback, self._query_gaps)
        self._transfer = DatasetTransfer(self._repository, self._prepare_loaded_state)
        self._public_access = DatasetPublicAccess(
            self._api_keys, lambda **options: self.query(**options)
        )
        self._answers = DatasetAnswers(
            self._vector,
            lambda **options: self.query(**options),
            lambda **options: self.multi_query(**options),
            self._record_query_gap,
            self._retrieval.recheck_anchors,
            sheet_evidence=self._compute_sheet_evidence,
        )
        self._sheet_grid_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        with self._repository.lock:
            pass
        if self._rebuild.workers_enabled:
            self._schedule_rebuild_jobs()

    def ingest_document(
        self,
        *,
        dataset_id: str,
        source: str = "",
        text: str = "",
        file_path: str = "",
        document_id: str = "",
        chunk_strategy: str = "semantic",
        chunk_size: int = 500,
        chunk_overlap: int = 50,
        metadata: dict[str, Any] | None = None,
        tenant_id: str = "",
        version: int | str | None = None,
        version_label: str = "",
        idempotency_key: str = "",
        expected_source_version: int | None = None,
        allow_duplicate: bool = False,
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self._documents.ingest_document(
            dataset_id=dataset_id,
            source=source,
            text=text,
            file_path=file_path,
            document_id=document_id,
            chunk_strategy=chunk_strategy,
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
            metadata=metadata,
            tenant_id=tenant_id,
            version=version,
            version_label=version_label,
            idempotency_key=idempotency_key,
            expected_source_version=expected_source_version,
            allow_duplicate=allow_duplicate,
            access_context=access_context,
        )

    def delete_document(
        self,
        dataset_id: str,
        document_id: str,
        *,
        expected_version: int | None = None,
        expected_metadata: dict[str, Any] | None = None,
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self._documents.delete_document(
            dataset_id,
            document_id,
            expected_version=expected_version,
            expected_metadata=expected_metadata,
            access_context=access_context,
        )

    def update_document_acl(
        self,
        dataset_id: str,
        document_id: str,
        *,
        acl: dict[str, Any] | None = None,
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self._documents.update_document_acl(
            dataset_id,
            document_id,
            acl=acl,
            access_context=access_context,
        )

    def refresh_document(
        self,
        dataset_id: str,
        document_id: str,
        *,
        tenant_id: str = "",
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
        automatic: bool = False,
        refresh_access: Callable[[], DatasetAccessContext | None] | None = None,
    ) -> dict[str, Any]:
        return self._sources.refresh_document(
            dataset_id,
            document_id,
            tenant_id=tenant_id,
            access_context=access_context,
            automatic=automatic,
            refresh_access=refresh_access,
        )

    def _mark_source_synced(
        self,
        dataset_id: str,
        document_id: str,
        synced_at: str,
        *,
        expected: dict,
        guard: Callable[[], None] | None = None,
    ) -> bool:
        return self._sources._mark_source_synced(
            dataset_id, document_id, synced_at, expected=expected, guard=guard
        )

    def refresh_documents(
        self,
        dataset_id: str,
        *,
        tenant_id: str = "",
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
        limit: int = 50,
        max_age_hours: float | None = None,
        refresh_access: Callable[[], DatasetAccessContext | None] | None = None,
    ) -> dict[str, Any]:
        return self._sources.refresh_documents(
            dataset_id,
            tenant_id=tenant_id,
            access_context=access_context,
            limit=limit,
            max_age_hours=max_age_hours,
            refresh_access=refresh_access,
        )

    def refresh_all_due_sources(
        self,
        *,
        max_age_hours: float = 24.0,
        limit_per_dataset: int = 50,
        total_limit: int = 50,
        stopped: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        """后台定时任务入口：刷新所有知识库中超过新鲜度阈值的来源。"""
        from app.application.dataset_rag.source_authority import refresh_authorized_sources

        return refresh_authorized_sources(
            self,
            max_age_hours=max_age_hours,
            limit_per_dataset=limit_per_dataset,
            total_limit=total_limit,
            stopped=stopped,
        )

    def clear_dataset(
        self,
        dataset_id: str,
        *,
        tenant_id: str = "",
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Remove visible documents and refuse success while scoped content remains."""
        denied = _ensure_dataset_permission(
            _coerce_access_context(access_context),
            DATASET_WRITE_PERMISSION,
            dataset_id=_clean_key(dataset_id, default="default"),
        )
        if denied is not None:
            return denied
        access = _coerce_access_context(access_context)
        list_context = access_context
        if access is not None and DATASET_READ_PERMISSION not in access.permissions:
            # 列举待删文档需要读权限，真正的删除仍由 delete_document 校验写权限。
            list_context = DatasetAccessContext(
                actor_id=access.actor_id,
                tenant_id=access.tenant_id,
                permissions=frozenset(set(access.permissions) | {DATASET_READ_PERMISSION}),
                is_admin=access.is_admin,
                mod_id=access.mod_id,
            )
        status = self._status.status(
            dataset_id,
            tenant_id=tenant_id,
            access_context=list_context,
            for_cleanup=True,
            include_documents=True,
        )
        if not status.get("success"):
            return status
        deleted_documents = 0
        deleted_chunks = 0
        for document in status.get("documents") or []:
            document_id = str((document or {}).get("document_id") or "").strip()
            if not document_id:
                continue
            result = self.delete_document(dataset_id, document_id, access_context=access_context)
            if not result.get("success"):
                return result
            deleted_documents += 1
            deleted_chunks += int(result.get("deleted_chunks") or 0)
        # Old workbook imports can own chunks without a document manifest.
        # An explicit tenant binding and the current chunk ACL authorize only
        # these standalone records; a referenced live document owns its chunks.
        orphan_tenant = tenant_id or (access.tenant_id if access else "")
        vector_synced = True
        with self._repository.lock:
            state = self._repository.datasets.get(_clean_key(dataset_id, default="default"))
            if state is not None:
                kept = []
                for chunk in state.chunks:
                    metadata = chunk.metadata or {}
                    if (
                        orphan_tenant
                        and metadata.get("tenant_id") == orphan_tenant
                        and metadata.get("document_id") not in state.documents
                        and document_visible_to(metadata, access)
                    ):
                        continue
                    kept.append(chunk)
                removed = len(state.chunks) - len(kept)
                if removed or state.index.get("vector_backend_sync_status") == "failed":
                    state.chunks = kept
                    self._renumber_chunks(state)
                    self._sync_vector_index_locked(state)
                    self._refresh_index_metadata(state)
                    self._persist_locked()
                    deleted_chunks += removed
                vector_synced = state.index.get("vector_backend_sync_status") != "failed"
        remaining = self._status.status(
            dataset_id,
            tenant_id=tenant_id,
            access_context=list_context,
            for_cleanup=True,
            include_documents=False,
        )
        receipt = {
            "dataset_id": dataset_id,
            "deleted_documents": deleted_documents,
            "deleted_chunks": deleted_chunks,
        }
        if not remaining.get("success"):
            return {**remaining, **receipt}
        remaining_documents = remaining.get("document_count")
        remaining_chunks = remaining.get("chunk_count")
        if remaining_documents != 0 or remaining_chunks != 0 or not vector_synced:
            return {
                **receipt,
                "success": False,
                "error_code": "dataset_clear_incomplete",
                "message": "dataset clear incomplete: content or index requires reconciliation",
                "remaining_documents": remaining_documents,
                "remaining_chunks": remaining_chunks,
            }
        return {**receipt, "success": True}

    def diff_versions(
        self,
        *,
        dataset_id: str,
        source: str,
        from_version: str | int,
        to_version: str | int = "latest",
        tenant_id: str = "",
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self._documents.diff_versions(
            dataset_id=dataset_id,
            source=source,
            from_version=from_version,
            to_version=to_version,
            tenant_id=tenant_id,
            access_context=access_context,
        )

    def rollback_document_version(
        self,
        *,
        dataset_id: str,
        source: str,
        target_version: str | int,
        tenant_id: str = "",
        metadata: dict[str, Any] | None = None,
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self._documents.rollback_document_version(
            dataset_id=dataset_id,
            source=source,
            target_version=target_version,
            tenant_id=tenant_id,
            metadata=metadata,
            access_context=access_context,
        )

    def start_rebuild_index(
        self,
        *,
        dataset_id: str,
        tenant_id: str = "",
        metadata_filter: dict[str, Any] | None = None,
        background: bool = True,
        max_attempts: int = 1,
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self._rebuild.start_rebuild_index(
            dataset_id=dataset_id,
            tenant_id=tenant_id,
            metadata_filter=metadata_filter,
            background=background,
            max_attempts=max_attempts,
            access_context=access_context,
        )

    def cancel_rebuild_job(
        self,
        dataset_id: str,
        job_id: str,
        *,
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self._rebuild.cancel_rebuild_job(dataset_id, job_id, access_context=access_context)

    def drain_rebuild_queue(self, *, max_jobs: int | None = None) -> dict[str, Any]:
        return self._rebuild.drain_rebuild_queue(max_jobs=max_jobs)

    def get_rebuild_job(
        self,
        dataset_id: str,
        job_id: str,
        *,
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self._rebuild.get_rebuild_job(dataset_id, job_id, access_context=access_context)

    def status(
        self,
        dataset_id: str = "",
        *,
        tenant_id: str = "",
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
        include_documents: bool = True,
    ) -> dict[str, Any]:
        return self._status.status(
            dataset_id,
            tenant_id=tenant_id,
            access_context=access_context,
            include_documents=include_documents,
        )

    def _status_for_state(
        self,
        dataset_id: str,
        state: _DatasetState | None,
        *,
        tenant_id_filter: str = "",
        include_documents: bool = True,
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self._status._status_for_state(
            dataset_id,
            state,
            tenant_id_filter=tenant_id_filter,
            include_documents=include_documents,
            access_context=access_context,
        )

    def recall_revision(self) -> tuple[int, int, int, int] | None:
        """Fence queued evidence with the existing committed-store generation."""
        return self._repository.lock.revision_now()

    def query(
        self,
        *,
        dataset_id: str,
        query: str,
        top_k: int = 5,
        tenant_id: str = "",
        version: str | int = "",
        metadata_filter: dict[str, Any] | None = None,
        rerank: bool = False,
        rerank_score_threshold: float | None = None,
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
        include_sheet_context: bool = False,
        context_window: int = 0,
        history: list[dict[str, Any]] | None = None,
        min_relevance: float | None = None,
        mmr_lambda: float | None = None,
        retrieval_mode: str = "hybrid",
        vector_weight: float = 1.0,
        keyword_weight: float = 1.0,
        expand_section: bool = False,
        _gap_original_query: str | None = None,
        _pool_candidates: bool = False,
    ) -> dict[str, Any]:
        original_query = query
        rewritten = ""
        if history:
            from app.infrastructure.llm.query_rewrite import rewrite_query

            rewritten = rewrite_query(query, history)
            if rewritten:
                query = rewritten
        result = self._retrieval.query(
            dataset_id=dataset_id,
            query=query,
            top_k=top_k,
            tenant_id=tenant_id,
            version=version,
            metadata_filter=metadata_filter,
            rerank=rerank,
            rerank_score_threshold=rerank_score_threshold,
            access_context=access_context,
            include_sheet_context=include_sheet_context,
            _pool_candidates=_pool_candidates,
            context_window=context_window,
            min_relevance=min_relevance,
            mmr_lambda=mmr_lambda,
            retrieval_mode=retrieval_mode,
            vector_weight=vector_weight,
            keyword_weight=keyword_weight,
            expand_section=expand_section,
        )
        if rewritten:
            result["original_query"] = original_query
            result["query_rewritten"] = True
            result["query"] = query
        gap_query = _gap_original_query if _gap_original_query is not None else original_query
        if result.get("success") and not result.get("chunks") and gap_query:
            self._record_query_gap(
                dataset_id,
                gap_query,
                str(result.get("tenant_id") or tenant_id),
            )
        return result

    def set_chunk_enabled(
        self,
        dataset_id: str,
        document_id: str,
        key: str,
        *,
        version: int,
        enabled: bool,
        access_context: DatasetAccessContext | dict[str, Any] | None,
    ) -> dict[str, Any]:
        return self._documents.set_chunk_enabled(
            dataset_id,
            document_id,
            key,
            version=version,
            enabled=enabled,
            access_context=access_context,
        )

    def document_directory(
        self,
        dataset_id: str,
        *,
        tenant_id: str = "",
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
        offset: int = 0,
        limit: int = 50,
        query: str = "",
        tag: str = "",
    ) -> dict[str, Any]:
        return self._status.document_directory(
            dataset_id,
            tenant_id=tenant_id,
            access_context=access_context,
            offset=offset,
            limit=limit,
            query=query,
            tag=tag,
        )

    def document_chunks(
        self,
        dataset_id: str,
        document_id: str,
        *,
        tenant_id: str = "",
        offset: int = 0,
        limit: int = 50,
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self._retrieval.document_chunks(
            dataset_id,
            document_id,
            tenant_id=tenant_id,
            offset=offset,
            limit=limit,
            access_context=access_context,
        )

    def knowledge_graph(
        self,
        dataset_id: str,
        *,
        tenant_id: str = "",
        limit: int = 120,
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self._retrieval.knowledge_graph(
            dataset_id, tenant_id=tenant_id, limit=limit, access_context=access_context
        )

    def record_feedback(
        self,
        *,
        dataset_id: str,
        rating: str,
        query: str = "",
        answer: str = "",
        comment: str = "",
        citations: list[dict[str, Any]] | None = None,
        tenant_id: str = "",
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self._quality.record_feedback(
            dataset_id=dataset_id,
            rating=rating,
            query=query,
            answer=answer,
            comment=comment,
            citations=citations,
            tenant_id=tenant_id,
            access_context=access_context,
        )

    def feedback_summary(
        self,
        dataset_id: str,
        *,
        tenant_id: str = "",
        limit: int = 20,
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self._quality.feedback_summary(
            dataset_id, tenant_id=tenant_id, limit=limit, access_context=access_context
        )

    def query_gaps(
        self,
        dataset_id: str,
        *,
        tenant_id: str = "",
        limit: int = 20,
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self._quality.query_gaps(
            dataset_id, tenant_id=tenant_id, limit=limit, access_context=access_context
        )

    def clear_query_gaps(
        self,
        dataset_id: str,
        *,
        tenant_id: str = "",
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self._quality.clear_query_gaps(
            dataset_id, tenant_id=tenant_id, access_context=access_context
        )

    def _record_query_gap(self, dataset_id: str, query: str, tenant_id: str) -> None:
        return self._quality._record_query_gap(dataset_id, query, tenant_id)

    def synonyms(
        self,
        dataset_id: str,
        *,
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self._retrieval.synonyms(dataset_id, access_context=access_context)

    def set_synonyms(
        self,
        dataset_id: str,
        synonyms: Any,
        *,
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self._retrieval.set_synonyms(dataset_id, synonyms, access_context=access_context)

    def qa_pairs(
        self,
        dataset_id: str,
        *,
        tenant_id: str = "",
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self._retrieval.qa_pairs(
            dataset_id, tenant_id=tenant_id, access_context=access_context
        )

    def set_qa_pairs(
        self,
        dataset_id: str,
        payload: Any,
        *,
        tenant_id: str = "",
        replace: bool = True,
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self._retrieval.set_qa_pairs(
            dataset_id,
            payload,
            tenant_id=tenant_id,
            replace=replace,
            access_context=access_context,
        )

    def delete_qa_pairs(
        self,
        dataset_id: str,
        *,
        tenant_id: str = "",
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self._retrieval.delete_qa_pairs(
            dataset_id, tenant_id=tenant_id, access_context=access_context
        )

    def export_dataset(
        self,
        dataset_id: str,
        *,
        tenant_id: str = "",
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self._transfer.export_dataset(
            dataset_id, tenant_id=tenant_id, access_context=access_context
        )

    def import_dataset(
        self,
        dataset_id: str,
        payload: Any,
        *,
        overwrite: bool = False,
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self._transfer.import_dataset(
            dataset_id, payload, overwrite=overwrite, access_context=access_context
        )

    def create_api_key(
        self,
        dataset_id: str,
        *,
        label: str = "",
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self._public_access.create_api_key(
            dataset_id, label=label, access_context=access_context
        )

    def list_api_keys(
        self,
        dataset_id: str,
        *,
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self._public_access.list_api_keys(dataset_id, access_context=access_context)

    def revoke_api_key(
        self,
        dataset_id: str,
        token_id: str,
        *,
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self._public_access.revoke_api_key(
            dataset_id, token_id, access_context=access_context
        )

    def public_query(
        self,
        *,
        api_key: str,
        query: str,
        top_k: int = 5,
        metadata_filter: dict[str, Any] | None = None,
        retrieval_mode: str = "hybrid",
        mmr_lambda: float = 0.0,
        expand_section: bool = False,
    ) -> dict[str, Any]:
        return self._public_access.public_query(
            api_key=api_key,
            query=query,
            top_k=top_k,
            metadata_filter=metadata_filter,
            retrieval_mode=retrieval_mode,
            mmr_lambda=mmr_lambda,
            expand_section=expand_section,
        )

    def _compute_sheet_evidence(
        self,
        *,
        dataset_id: str,
        query: str,
        tenant_id: str,
        version: str | int,
        metadata_filter: dict[str, Any] | None,
        access_context: DatasetAccessContext | dict[str, Any] | None,
        chunks: list[dict[str, Any]],
    ) -> tuple[str, list[dict[str, Any]]]:
        """在已授权可见的工作簿网格上执行 AI 规划 + 程序精确计算，返回证据文本与计算明细。"""
        import json as _json
        import logging as _logging

        from app.application.dataset_rag import sheet_calc
        from app.application.dataset_rag.access_policy import _coerce_access_context
        from app.application.dataset_rag.document_acl import (
            document_object_visible,
            document_read_filter,
        )
        from app.application.dataset_rag.retrieval_policy import _filter_chunks

        logger = _logging.getLogger(__name__)
        dataset_key = _clean_key(dataset_id, default="default")
        context = _coerce_access_context(access_context)
        raw_tenant = str(tenant_id or (context.tenant_id if context else "") or "").strip()
        tenant_key = _clean_key(raw_tenant, default="") if raw_tenant else ""
        read_filter = document_read_filter(dataset_key, access_context)

        with self._repository.lock:
            state = self._repository.datasets.get(dataset_key)
            if state is None:
                return "", []
            by_doc: dict[str, list[Any]] = {}
            for chunk in state.chunks:
                did = (chunk.metadata or {}).get("document_id") if isinstance(chunk.metadata, dict) else None
                if did:
                    by_doc.setdefault(str(did), []).append(chunk)

            eligible: list[tuple[Any, str, int, dict[str, Any]]] = []
            for doc in state.documents.values():
                rel_grid = str((doc.metadata or {}).get("grid_file") or "").strip()
                if not rel_grid:
                    continue
                d_chunks = by_doc.get(doc.document_id) or []
                if not _filter_chunks(
                    d_chunks,
                    tenant_id=tenant_key,
                    version=str(version or ""),
                    metadata_filter=metadata_filter or {},
                ):
                    continue
                if not document_object_visible(doc, d_chunks, access_context):
                    continue
                if not read_filter(doc.metadata or {}):
                    continue
                eligible.append((doc, doc.source, int(doc.version or 1), doc.metadata or {}))

        # 同一来源只取最高可见版本，避免旧版工作簿重复干扰
        latest_by_source: dict[str, tuple[Any, str, int, dict[str, Any]]] = {}
        for item in eligible:
            prev = latest_by_source.get(item[1])
            if prev is None or item[2] > prev[2]:
                latest_by_source[item[1]] = item
        pool = list(latest_by_source.values())
        if not pool:
            return "", []

        retrieved_order: list[str] = []
        for row in chunks or []:
            did = str(((row.get("metadata") or {}).get("document_id")) or "")
            if did and did not in retrieved_order:
                retrieved_order.append(did)
        pool_by_id = {p[0].document_id: p for p in pool}
        terms = sheet_calc._query_terms(query)

        def name_score(p: tuple[Any, str, int, dict[str, Any]]) -> int:
            text = str(p[1]) + " " + " ".join(str(x) for x in (p[3].get("sheet_names") or []))
            return sum(min(len(t), 5) for t in terms if t and t in text)

        ordered: list[tuple[Any, str, int, dict[str, Any]]] = []
        for did in retrieved_order[:4]:
            if did in pool_by_id:
                ordered.append(pool_by_id[did])
        for p in sorted(pool, key=name_score, reverse=True):
            if len(ordered) >= 6:
                break
            if name_score(p) > 0 and all(p[0].document_id != o[0].document_id for o in ordered):
                ordered.append(p)

        base_dir = self._repository.storage_path.parent.resolve()
        grids: list[dict[str, Any]] = []
        for doc, source_label, _ver, meta in ordered[:6]:
            rel_grid = str(meta.get("grid_file") or "").strip()
            try:
                path = (base_dir / rel_grid).resolve()
                if not path.is_relative_to(base_dir) or not path.is_file():
                    continue
                mtime = path.stat().st_mtime
                cached = self._sheet_grid_cache.get(str(path))
                if cached and cached[0] == mtime:
                    payload = cached[1]
                else:
                    payload = _json.loads(path.read_text(encoding="utf-8"))
                    if len(self._sheet_grid_cache) > 48:
                        self._sheet_grid_cache.clear()
                    self._sheet_grid_cache[str(path)] = (mtime, payload)
            except (OSError, ValueError) as exc:
                logger.debug("skip unreadable sheet grid %s: %s", rel_grid, exc)
                continue
            sheets = payload.get("sheets") if isinstance(payload, dict) else None
            if isinstance(sheets, list) and sheets:
                grids.append({"document_id": doc.document_id, "source": source_label, "sheets": sheets})
        if not grids:
            return "", []
        return sheet_calc.compute_sheet_evidence(query, grids)

    def answer(
        self,
        *,
        dataset_id: str,
        query: str,
        top_k: int = 5,
        llm_call: Callable[[str, str], str] | None = None,
        tenant_id: str = "",
        version: str | int = "",
        metadata_filter: dict[str, Any] | None = None,
        rerank: bool = False,
        rerank_score_threshold: float | None = None,
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
        history: list[dict[str, Any]] | None = None,
        min_relevance: float | None = None,
        max_context_chars: int | None = None,
        mmr_lambda: float | None = None,
        retrieval_mode: str = "hybrid",
        vector_weight: float = 1.0,
        keyword_weight: float = 1.0,
        expand_section: bool = False,
    ) -> dict[str, Any]:
        return self._answers.answer(
            dataset_id=dataset_id,
            query=query,
            top_k=top_k,
            llm_call=llm_call,
            tenant_id=tenant_id,
            version=version,
            metadata_filter=metadata_filter,
            rerank=rerank,
            rerank_score_threshold=rerank_score_threshold,
            access_context=access_context,
            history=history,
            min_relevance=min_relevance,
            max_context_chars=max_context_chars,
            mmr_lambda=mmr_lambda,
            retrieval_mode=retrieval_mode,
            vector_weight=vector_weight,
            keyword_weight=keyword_weight,
            expand_section=expand_section,
        )

    def multi_query(
        self,
        *,
        dataset_ids: list[str],
        query: str,
        top_k: int = 5,
        tenant_id: str = "",
        version: str | int = "",
        metadata_filter: dict[str, Any] | None = None,
        rerank: bool = False,
        rerank_score_threshold: float | None = None,
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
        context_window: int = 0,
        history: list[dict[str, Any]] | None = None,
        min_relevance: float | None = None,
        mmr_lambda: float | None = None,
        retrieval_mode: str = "hybrid",
        vector_weight: float = 1.0,
        keyword_weight: float = 1.0,
        expand_section: bool = False,
        _answer_gap_scopes: list[tuple[str, str]] | None = None,
        _gap_original_query: str | None = None,
    ) -> dict[str, Any]:
        return self._answers.multi_query(
            dataset_ids=dataset_ids,
            query=query,
            top_k=top_k,
            tenant_id=tenant_id,
            version=version,
            metadata_filter=metadata_filter,
            rerank=rerank,
            rerank_score_threshold=rerank_score_threshold,
            access_context=access_context,
            context_window=context_window,
            history=history,
            min_relevance=min_relevance,
            mmr_lambda=mmr_lambda,
            retrieval_mode=retrieval_mode,
            vector_weight=vector_weight,
            keyword_weight=keyword_weight,
            expand_section=expand_section,
            _answer_gap_scopes=_answer_gap_scopes,
            _gap_original_query=_gap_original_query,
        )

    def _pool_retrieve(
        self,
        pooled: list[dict[str, Any]],
        query: str,
        top_k: int,
        *,
        rerank: bool,
        mmr_lambda: float | None = None,
        retrieval_mode: str = "hybrid",
        vector_weight: float = 1.0,
        keyword_weight: float = 1.0,
    ) -> list[dict[str, Any]] | None:
        return self._answers._pool_retrieve(
            pooled,
            query,
            top_k,
            rerank=rerank,
            mmr_lambda=mmr_lambda,
            retrieval_mode=retrieval_mode,
            vector_weight=vector_weight,
            keyword_weight=keyword_weight,
        )

    def multi_answer(
        self,
        *,
        dataset_ids: list[str],
        query: str,
        top_k: int = 5,
        llm_call: Callable[[str, str], str] | None = None,
        tenant_id: str = "",
        version: str | int = "",
        metadata_filter: dict[str, Any] | None = None,
        rerank: bool = False,
        rerank_score_threshold: float | None = None,
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
        history: list[dict[str, Any]] | None = None,
        min_relevance: float | None = None,
        max_context_chars: int | None = None,
        mmr_lambda: float | None = None,
        retrieval_mode: str = "hybrid",
        vector_weight: float = 1.0,
        keyword_weight: float = 1.0,
        expand_section: bool = False,
    ) -> dict[str, Any]:
        return self._answers.multi_answer(
            dataset_ids=dataset_ids,
            query=query,
            top_k=top_k,
            llm_call=llm_call,
            tenant_id=tenant_id,
            version=version,
            metadata_filter=metadata_filter,
            rerank=rerank,
            rerank_score_threshold=rerank_score_threshold,
            access_context=access_context,
            history=history,
            min_relevance=min_relevance,
            max_context_chars=max_context_chars,
            mmr_lambda=mmr_lambda,
            retrieval_mode=retrieval_mode,
            vector_weight=vector_weight,
            keyword_weight=keyword_weight,
            expand_section=expand_section,
        )

    def _prepare_answer_prompt(
        self,
        result: dict[str, Any],
        *,
        max_context_chars: int | None = None,
    ) -> tuple[str, CitationTracker, list[RetrievedChunk]] | None:
        return self._answers._prepare_answer_prompt(result, max_context_chars=max_context_chars)

    async def stream_answer(
        self,
        *,
        dataset_id: str,
        query: str,
        top_k: int = 5,
        tenant_id: str = "",
        version: str | int = "",
        metadata_filter: dict[str, Any] | None = None,
        rerank: bool = False,
        rerank_score_threshold: float | None = None,
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
        history: list[dict[str, Any]] | None = None,
        min_relevance: float | None = None,
        max_context_chars: int | None = None,
        mmr_lambda: float | None = None,
        retrieval_mode: str = "hybrid",
        vector_weight: float = 1.0,
        keyword_weight: float = 1.0,
        expand_section: bool = False,
        llm_stream: Callable[[str, str], Any] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        async for event in self._answers.stream_answer(
            dataset_id=dataset_id,
            query=query,
            top_k=top_k,
            tenant_id=tenant_id,
            version=version,
            metadata_filter=metadata_filter,
            rerank=rerank,
            rerank_score_threshold=rerank_score_threshold,
            access_context=access_context,
            history=history,
            min_relevance=min_relevance,
            max_context_chars=max_context_chars,
            mmr_lambda=mmr_lambda,
            retrieval_mode=retrieval_mode,
            vector_weight=vector_weight,
            keyword_weight=keyword_weight,
            expand_section=expand_section,
            llm_stream=llm_stream,
        ):
            yield event

    def _synthesize_answer(
        self,
        result: dict[str, Any],
        *,
        llm_call: Callable[[str, str], str] | None = None,
        max_context_chars: int | None = None,
    ) -> dict[str, Any]:
        return self._answers._synthesize_answer(
            result, llm_call=llm_call, max_context_chars=max_context_chars
        )


_dataset_rag_app_service: DatasetRagApplicationService | None = None
_dataset_rag_lock = threading.Lock()


def read_dataset_rebuild_job(
    dataset_id: str,
    job_id: str,
    *,
    access_context: DatasetAccessContext | dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Keep the first status GET independent of write-side service initialization."""
    service = _dataset_rag_app_service
    if service is not None:
        return service.get_rebuild_job(dataset_id, job_id, access_context=access_context)
    return read_rebuild_job(
        DatasetRepository(_default_storage_path(), prepare_loaded_state=lambda state: None),
        dataset_id,
        job_id,
        max_concurrent_jobs=_resolve_max_concurrent_rebuild_jobs(None),
        access_context=access_context,
    )


def read_document_ingest_denial(
    *,
    dataset_id: str,
    document_id: str,
    tenant_id: str,
    access_context: DatasetAccessContext | dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Reject inaccessible explicit targets before starting the writer service."""
    from app.application.dataset_rag.document_acl import read_document_replacement_denial
    from app.application.dataset_rag.document_lifecycle import agent_ingest_read_repository
    from app.application.dataset_rag.repository import DatasetSnapshotError

    dataset_key = _clean_key(dataset_id, default="default")
    tenant_key, denied = _resolve_tenant_for_access(
        access_context,
        tenant_id,
        required_permission=DATASET_WRITE_PERMISSION,
        default_without_context="default",
        dataset_id=dataset_key,
    )
    if denied is not None:
        return denied
    try:
        conflict = read_document_replacement_denial(
            agent_ingest_read_repository(),
            dataset_key,
            document_id.strip(),
            tenant_key,
            access_context,
        )
    except (DatasetSnapshotError, TypeError, ValueError, OverflowError):
        return {"success": False, "error_code": "dataset_ingest_failed"}
    return {"success": False, "error_code": conflict} if conflict else None


def get_dataset_rag_app_service() -> DatasetRagApplicationService:
    global _dataset_rag_app_service
    if _dataset_rag_app_service is None:
        with _dataset_rag_lock:
            if _dataset_rag_app_service is None:
                _dataset_rag_app_service = DatasetRagApplicationService(
                    rebuild_workers_enabled=multiprocessing.parent_process() is None
                )
    return _dataset_rag_app_service


def reset_dataset_rag_app_service_for_tests() -> None:
    from app.domain.app_pure.dataset_rag_queue import stop_host_workers

    global _dataset_rag_app_service
    if not stop_host_workers():
        raise RuntimeError("dataset host work is still running; retain its storage")
    with _dataset_rag_lock:
        _dataset_rag_app_service = None
