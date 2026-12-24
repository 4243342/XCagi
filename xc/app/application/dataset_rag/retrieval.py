"""Dataset evidence retrieval and knowledge graph query service."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import replace
from typing import Any, Protocol

from app.application.dataset_rag.access_policy import (
    DATASET_ADMIN_PERMISSION,
    DATASET_READ_PERMISSION,
    DATASET_WRITE_PERMISSION,
    _coerce_access_context,
    _ensure_dataset_permission,
    _ensure_tenant_allowed,
    _resolve_tenant_for_access,
)
from app.application.dataset_rag.chunk_context import (
    _attach_document_contexts,
    _named_sheet_context,
    expanded_context,
    section_context,
)
from app.application.dataset_rag.chunk_context import _table_context as _table_context
from app.application.dataset_rag.document_acl import (
    document_acl,
    document_read_filter,
    document_visible_to,
    filter_chunks_by_acl,
)
from app.application.dataset_rag.knowledge_graph import _build_knowledge_graph_payload
from app.application.dataset_rag.models import (
    DatasetAccessContext,
    DatasetDocument,
    _chunk_to_dict,
    _clean_key,
    _DatasetState,
    _dict_to_retrieved_chunk,
    chunk_key,
    enabled_chunks,
)
from app.application.dataset_rag.qa_pairs import (
    MAX_QA_PAIRS,
    normalize_qa_pairs,
    qa_chunks,
    scoped_qa_pairs,
)
from app.application.dataset_rag.repository import DatasetRepository
from app.application.dataset_rag.retrieval_policy import (
    RerankFloor,
    _filter_chunks,
    _rerank_chunks,
    _semantic_rerank_chunks,
    evidence_grounding,
    highlight_spans,
    mmr_rerank,
    rerank_failure,
    resolve_min_relevance,
    resolve_mmr_lambda,
    valid_rerank_score,
)
from app.application.dataset_rag.vector_index import VectorIndexService
from app.domain.app_pure.dataset_synonyms import expand_query, normalize_synonyms
from app.domain.dataset_rag.metadata_condition import CONDITION, compile_condition
from app.infrastructure.rag import HybridRetriever, RetrievedChunk
from app.infrastructure.rag.hybrid_retriever import BM25IndexCache, _non_negative
from app.utils.operational_errors import RECOVERABLE_ERRORS


class EvidenceRetriever(Protocol):
    def index(self, chunks: list[RetrievedChunk]) -> None: ...

    def retrieve(self, query: str) -> list[RetrievedChunk]: ...


class RetrieverFactory(Protocol):
    def __call__(
        self,
        *,
        embedder: Callable[[str], list[float]] | None,
        top_k: int,
        top_k_vector: int = HybridRetriever.DEFAULT_TOP_K_VECTOR,
        top_k_bm25: int = HybridRetriever.DEFAULT_TOP_K_BM25,
        mode: str = "hybrid",
        vector_weight: float = 1.0,
        keyword_weight: float = 1.0,
        vector_candidates: list[RetrievedChunk] | None = None,
    ) -> EvidenceRetriever: ...


def _hit_identity(chunk: RetrievedChunk) -> tuple[Any, ...]:
    meta = chunk.metadata or {}
    # Legacy chunks without a stable document/QA ID need source provenance.
    # The outer source field can be replaced by the hybrid ranking channel.
    legacy_source = (
        (str(meta.get("source") or ""), chunk.source_url or "")
        if not (meta.get("document_id") or meta.get("qa_id"))
        else None
    )
    return (
        meta.get("tenant_id"),
        meta.get("document_id"),
        meta.get("qa_id"),
        meta.get("document_version"),
        legacy_source,
        chunk.char_start,
        chunk.char_end,
        chunk.text,
    )


def _current_hits(
    hits: list[RetrievedChunk], current: list[RetrievedChunk], *, dense: bool = False
) -> list[RetrievedChunk]:
    """Indexes supply ranking only; content and eligibility come from current state."""

    allowed = {_hit_identity(chunk): chunk for chunk in current}
    result = []
    for hit in hits:
        chunk = allowed.get(_hit_identity(hit))
        if chunk is None:
            continue
        if dense and (hit.metadata or {}).get("_embedding_fingerprint") != (
            chunk.metadata or {}
        ).get("_embedding_fingerprint"):
            continue
        result.append(replace(chunk, score=hit.score, metadata=dict(chunk.metadata or {})))
    return result


def _auto_rerank_available() -> bool:
    """hash/disabled embedding 时，若本地精排依赖可用则自动精排。"""
    try:
        from app.infrastructure.llm.embedding_service import get_default_embedding_service
        from app.infrastructure.rag.reranker import auto_rerank_allowed, get_default_reranker

        if not auto_rerank_allowed():
            return False
        service = get_default_embedding_service()
        if service is not None and service.is_semantic():
            return False
        return get_default_reranker(auto=True) is not None
    except RECOVERABLE_ERRORS:
        return False


def _anchors_only(rows: list[dict[str, Any]]) -> None:
    # Persisted source metadata is not authority for query-time derived context.
    for row in rows:
        for name in ("context", "context_mode", "sheet_context", "table_context"):
            row["metadata"].pop(name, None)


def _attach_query_contexts(
    rows: list[dict[str, Any]],
    top: list[RetrievedChunk],
    scope_chunks: list[RetrievedChunk],
    *,
    query_text: str | None,
    anchors_only: bool,
    context_window: int,
    expand_section: bool,
) -> None:
    """Project context only from the current authorized retrieval snapshot."""
    if query_text is not None:
        for row in rows:
            spans = highlight_spans(str(row.get("text") or ""), query_text)
            if spans:
                row.setdefault("metadata", {})["highlights"] = spans
    _anchors_only(rows)
    if anchors_only:
        return
    _attach_document_contexts(rows, scope_chunks)
    if expand_section:
        for row, chunk in zip(rows, top, strict=True):
            expanded = section_context(chunk, scope_chunks)
            if expanded != chunk.text:
                row.setdefault("metadata", {})["context"] = expanded
                row["metadata"]["context_mode"] = "section"
    elif context_window > 0:
        for row, chunk in zip(rows, top, strict=True):
            expanded = expanded_context(chunk, scope_chunks)
            if expanded != chunk.text:
                row.setdefault("metadata", {})["context"] = expanded
                row["metadata"]["context_mode"] = "window"


class DatasetRetrieval:
    """Read tenant-filtered evidence and derive citations or a bounded knowledge graph."""

    def __init__(
        self,
        *,
        repository: DatasetRepository,
        vector: VectorIndexService,
        retriever_factory: RetrieverFactory,
        nonsemantic_default_embedder: bool = False,
    ) -> None:
        self._repository = repository
        self._vector = vector
        self._retriever_factory = retriever_factory
        self._nonsemantic_default_embedder = nonsemantic_default_embedder
        self._keyword_cache = BM25IndexCache()

    def _current_scope(
        self,
        dataset_key: str,
        tenant_key: str,
        version: str | int,
        metadata_filter: dict[str, Any] | None,
        access_context: DatasetAccessContext | dict[str, Any] | None,
    ) -> tuple[list[RetrievedChunk], list[RetrievedChunk]]:
        """Rebuild authorization under the repository lock after ranking."""
        current_state = self._repository.datasets.get(dataset_key)
        scope_chunks = filter_chunks_by_acl(
            _filter_chunks(
                enabled_chunks(current_state) if current_state else [],
                tenant_id=tenant_key,
                version=version,
                metadata_filter=metadata_filter or {},
            ),
            access_context,
            dataset_id=dataset_key,
        )
        scope_chunks = [
            replace(chunk, metadata=dict(chunk.metadata or {})) for chunk in scope_chunks
        ]
        current_qa = (
            []
            if metadata_filter or current_state is None
            else qa_chunks(scoped_qa_pairs(current_state.index, tenant_key), tenant_id=tenant_key)
        )
        return scope_chunks, current_qa

    def recheck_anchors(
        self,
        rows: list[dict[str, Any]],
        *,
        tenants: dict[str, str],
        version: str | int,
        metadata_filter: dict[str, Any] | None,
        access_context: DatasetAccessContext | dict[str, Any] | None,
        query_text: str | None = None,
        anchors_only: bool = True,
        context_window: int = 0,
        expand_section: bool = False,
    ) -> list[dict[str, Any]]:
        """Revalidate pooled anchors after model inference, retaining their global order."""
        current = {}
        scopes = {}
        with self._repository.lock:
            for key in dict.fromkeys(row["dataset_id"] for row in rows):
                if key not in tenants:
                    continue
                docs, qa = self._current_scope(
                    _clean_key(key, default="default"),
                    tenants[key],
                    version,
                    metadata_filter,
                    access_context,
                )
                scopes[key] = docs
                current[key] = {_hit_identity(c): c for c in [*docs, *qa]}
        checked = []
        grouped = {}
        for row in rows:
            key = row["dataset_id"]
            hit = _dict_to_retrieved_chunk(row)
            anchor = current.get(key, {}).get(_hit_identity(hit))
            if anchor is not None:
                fresh = _chunk_to_dict(replace(anchor, score=hit.score), public=True)
                fresh["dataset_id"] = key
                checked.append(fresh)
                grouped.setdefault(key, []).append((fresh, anchor))
        for key, pairs in grouped.items():
            _attach_query_contexts(
                [row for row, _ in pairs],
                [anchor for _, anchor in pairs],
                scopes[key],
                query_text=query_text,
                anchors_only=anchors_only,
                context_window=context_window,
                expand_section=expand_section,
            )
        return checked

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
        _pool_candidates: bool = False,
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
        include_sheet_context: bool = False,
        context_window: int = 0,
        min_relevance: float | None = None,
        mmr_lambda: float | None = None,
        retrieval_mode: str = "hybrid",
        vector_weight: float = 1.0,
        keyword_weight: float = 1.0,
        expand_section: bool = False,
    ) -> dict[str, Any]:
        dataset_key = _clean_key(dataset_id, default="default")
        tenant_key, denied = _resolve_tenant_for_access(
            access_context,
            tenant_id,
            required_permission=DATASET_READ_PERMISSION,
            default_without_context="",
            dataset_id=dataset_key,
        )
        if denied is not None:
            denied.update({"chunks": [], "citations": [], "answer": ""})
            return denied
        try:
            compile_condition(metadata_filter or {})
        except ValueError as exc:
            return {"success": False, "message": str(exc), "dataset_id": dataset_key, "chunks": []}
        if rerank_score_threshold is not None and not valid_rerank_score(rerank_score_threshold):
            return rerank_failure(dataset_id=dataset_key, invalid=True)
        floor = RerankFloor(rerank_score_threshold) if rerank_score_threshold is not None else None
        query_text = query.strip()
        if not query_text:
            return {
                "success": False,
                "dataset_id": dataset_key,
                "message": "query is required",
                "chunks": [],
            }
        with self._repository.lock:
            state = self._repository.datasets.get(dataset_key)
            chunks = enabled_chunks(state) if state is not None else []
            documents_in_state = list(state.documents.values()) if state is not None else []
            index_snapshot = dict(state.index or {}) if state is not None else {}
        qa_pairs = [] if metadata_filter else scoped_qa_pairs(index_snapshot, tenant_key)
        scope_chunks = _filter_chunks(
            chunks, tenant_id=tenant_key, version=version, metadata_filter=metadata_filter or {}
        )
        scope_chunks = filter_chunks_by_acl(scope_chunks, access_context, dataset_id=dataset_key)
        # 术语表（可选）：把用户口语词展开为语料里的写法，只影响召回通道，
        # 引用与证据覆盖率仍按原问题计算。
        retrieval_query = expand_query(query_text, index_snapshot.get("synonyms"))
        mode = str(retrieval_mode or "hybrid").strip().lower()
        mode = mode if mode in {"hybrid", "vector", "keyword"} else "hybrid"
        vector_enabled = mode == "vector" or (
            mode == "hybrid"
            and _non_negative(vector_weight, HybridRetriever.DEFAULT_VECTOR_WEIGHT) > 0
        )
        # 向量库只能先取候选再按 ACL 过滤；有受限文档时扩大候选池，避免
        # 受限结果占满名额导致本来可见的文档被挤出。
        context = _coerce_access_context(access_context)
        can_bypass_acl = context is None or context.is_admin
        if context is not None and DATASET_ADMIN_PERMISSION in context.permissions:
            can_bypass_acl = True
        candidate_k = max(50, max(1, min(int(top_k), 50)) * 4)
        if not can_bypass_acl and any(document_acl(doc.metadata) for doc in documents_in_state):
            candidate_k = min(500, candidate_k * 8)
        # pgvector's metadata pushdown and post-LIMIT filtering are not equivalent
        # to the authoritative predicate (including scalar matches on list values).
        # Reuse bounded ranking over the already authorized corpus in those cases.
        backend_name = self._vector._vector_index_backend_name()
        local_condition = bool(metadata_filter) and (
            backend_name == "pgvector"
            or (
                CONDITION in (metadata_filter or {})
                and backend_name not in {"sqlite_vector", "none"}
            )
        )
        if local_condition and len(scope_chunks) > 10000 and vector_enabled:
            return {
                "success": False,
                "dataset_id": dataset_key,
                "chunks": [],
                "message": "metadata condition exceeds local vector fallback limit of 10000 chunks",
            }
        vector_candidates = None
        # FAQ vectors are not persisted; rank their joint corpus in memory.
        # Keyword recall always uses the complete scoped corpus, independently
        # of the dense backend's top-k, availability, or embedding model.
        if (
            vector_enabled
            and not local_condition
            and not qa_pairs
            and index_snapshot.get("vector_backend_sync_status") == "synced"
        ):
            vector_candidates = self._vector._query_vector_index_candidates(
                dataset_id=dataset_key,
                query=retrieval_query,
                top_k=candidate_k,
                tenant_id=tenant_key,
                version=version,
                metadata_filter=metadata_filter or {},
            )
        candidate_window_full = (
            vector_candidates is not None and len(vector_candidates) >= candidate_k
        )
        used_vector_backend = vector_candidates is not None
        if vector_candidates is not None:
            vector_candidates = _current_hits(vector_candidates, scope_chunks, dense=True)
            query_backend = self._vector._vector_index_backend_name()
        else:
            query_backend = "bm25s" if mode == "keyword" else "in_memory_hybrid"
        public_index: dict[str, Any] = {"query_backend": query_backend}
        chunks = scope_chunks
        if qa_pairs:
            chunks = [*chunks, *qa_chunks(qa_pairs, tenant_id=tenant_key)]
        if not chunks:
            return {
                "success": True,
                "dataset_id": dataset_key,
                "query": query_text,
                "chunks": [],
                "citations": [],
                "answer": "",
                "grounding": 0.0,
                "answer_grounded": False,
                "tenant_id": tenant_key,
                "version": str(version or ""),
                "vector_backend_used": used_vector_backend,
                "index": public_index,
            }
        final_k = max(1, min(int(top_k), 50))
        try:
            auto_rerank = False if rerank or _pool_candidates else _auto_rerank_available()
        except (RuntimeError, TypeError, OverflowError):
            if floor is None:
                raise
            return rerank_failure(dataset_id=dataset_key)
        effective_rerank = rerank or auto_rerank or floor is not None
        # Strict multi-dataset queries diversify once, after global score filtering.
        # Passing zero alone would still enable the deployment's MMR default.
        lambda_value = 0.0 if _pool_candidates else resolve_mmr_lambda(mmr_lambda)
        # 精排与 MMR 都需要更大的候选池，否则没有可选空间
        retrieve_k = max(final_k * 4, 20) if effective_rerank else final_k
        if lambda_value > 0:
            retrieve_k = max(retrieve_k, final_k * 3, 20)
        # A saturated backend window may lose its best hits to current ACL/source
        # checks. Reuse local ranking over the already authorized corpus instead
        # of mistaking an incomplete candidate window for an empty knowledge base.
        if (
            candidate_window_full
            and vector_candidates is not None
            and len(vector_candidates)
            < min(len(scope_chunks), max(HybridRetriever.DEFAULT_TOP_K_VECTOR, retrieve_k))
        ):
            if len(scope_chunks) > 10000:
                return {
                    "success": False,
                    "dataset_id": dataset_key,
                    "chunks": [],
                    "message": "authorized vector fallback exceeds 10000 chunks",
                }
            vector_candidates = None
            used_vector_backend = False
            public_index["query_backend"] = "in_memory_hybrid"
        factory_kwargs: dict[str, Any] = {"embedder": self._vector.embedder, "top_k": retrieve_k}
        # A bigger fusion pool cannot recover hits already clipped by either lane.
        # This also applies to per-dataset pools queried by multi_query.
        if retrieve_k > HybridRetriever.DEFAULT_TOP_K_VECTOR:
            factory_kwargs["top_k_vector"] = retrieve_k
        if retrieve_k > HybridRetriever.DEFAULT_TOP_K_BM25:
            factory_kwargs["top_k_bm25"] = retrieve_k
        if vector_candidates is not None:
            factory_kwargs["vector_candidates"] = vector_candidates
        if mode != "hybrid":
            factory_kwargs["mode"] = mode
        if float(vector_weight) != 1.0:
            factory_kwargs["vector_weight"] = float(vector_weight)
        if float(keyword_weight) != 1.0:
            factory_kwargs["keyword_weight"] = float(keyword_weight)
        if self._nonsemantic_default_embedder and mode == "hybrid":
            # 默认嵌入器为 64 维哈希降级向量而非语义向量时，RRF 融合中向量通道权重降至 0.05 作微调，
            # 避免哈希词袋 rank 加成挤掉 BM25 精确命中；向量候选仍正常检索并参与融合。
            base_vw = float(factory_kwargs.get("vector_weight", vector_weight))
            factory_kwargs["vector_weight"] = base_vw * 0.05
        retriever = self._retriever_factory(**factory_kwargs)
        if isinstance(retriever, HybridRetriever) and mode != "vector":
            # Only ranking statistics are reusable. Re-evaluate eligibility on
            # every request and keep the authoritative post-ranking read below.
            try:
                encoded_filter = json.dumps(metadata_filter or {}, sort_keys=True).encode()
            except (TypeError, ValueError):
                # Internal callers may use non-JSON predicates.
                retriever.index(chunks)
            else:
                actor = (
                    None
                    if context is None
                    else (
                        context.actor_id,
                        context.mod_id,
                        context.tenant_id,
                        context.is_admin,
                        context.permissions,
                    )
                )
                retriever.index(
                    chunks,
                    keyword_cache=self._keyword_cache,
                    scope=(
                        dataset_key,
                        tenant_key,
                        str(version),
                        actor,
                        hashlib.sha256(encoded_filter).digest(),
                    ),
                )
        else:
            retriever.index(chunks)
        top = retriever.retrieve(retrieval_query)
        if effective_rerank:
            ranked = _semantic_rerank_chunks(
                query_text, top, top_k=retrieve_k, auto=auto_rerank, floor=floor
            )
            if ranked is None and floor is not None:
                return rerank_failure(dataset_id=dataset_key)
            top = (
                ranked if ranked is not None else _rerank_chunks(query_text, top, top_k=retrieve_k)
            )
        if lambda_value > 0:
            top = mmr_rerank(
                query_text,
                top,
                lambda_=lambda_value,
                top_k=final_k,
                embedder=self._vector.embedder,
            )
        else:
            top = top[:final_k]
        # Re-read after ranking: a concurrent revoke/delete must also invalidate
        # keywords, FAQ, expanded context, and a previously captured vector hit.
        with self._repository.lock:
            scope_chunks, current_qa = self._current_scope(
                dataset_key, tenant_key, version, metadata_filter, access_context
            )
            top = _current_hits(top, [*scope_chunks, *current_qa])
        if isinstance(retriever, HybridRetriever) and retriever.vector_retrieval_incomplete:
            public_index["vector_retrieval_incomplete"] = True
            if not top:
                return {
                    "success": False,
                    "dataset_id": dataset_key,
                    "chunks": [],
                    "message": "向量检索暂不可用，无法确认知识库无命中",
                    "error_code": "vector_retrieval_unavailable",
                    "index": public_index,
                }
        rows = [_chunk_to_dict(c, public=True) for c in top]
        _attach_query_contexts(
            rows,
            top,
            scope_chunks,
            query_text=query_text,
            anchors_only=floor is not None,
            context_window=context_window,
            expand_section=expand_section,
        )
        result = {
            "success": True,
            "dataset_id": dataset_key,
            "query": query_text,
            "chunks": rows,
            "tenant_id": tenant_key,
            "version": str(version or ""),
            "metadata_filter": metadata_filter or {},
            "rerank": bool(rerank or floor is not None),
            **(floor.report if floor else {}),
            "vector_backend_used": used_vector_backend,
            "index": public_index,
        }
        grounding = evidence_grounding(query_text, top)
        threshold = resolve_min_relevance(min_relevance)
        result["grounding"] = round(grounding, 4)
        result["min_relevance"] = round(threshold, 4)
        result["answer_grounded"] = bool(top) and grounding >= threshold
        if include_sheet_context:
            result["sheet_contexts"] = (
                [] if floor else _named_sheet_context(query_text, top, scope_chunks)
            )
        return result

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
        """Return one document's chunks (ACL filtered) for preview and hit testing."""
        dataset_key = _clean_key(dataset_id, default="default")
        doc_key = (document_id or "").strip()
        tenant_key, denied = _resolve_tenant_for_access(
            access_context,
            tenant_id,
            required_permission=DATASET_READ_PERMISSION,
            default_without_context="",
            dataset_id=dataset_key,
        )
        if denied is not None:
            denied.update({"document": None, "chunks": [], "total": 0})
            return denied
        visible = document_read_filter(dataset_key, access_context)
        with self._repository.lock:
            state = self._repository.datasets.get(dataset_key)
            document = state.documents.get(doc_key) if state is not None else None
            if (
                state is None
                or document is None
                or (tenant_key and document.tenant_id != tenant_key)
                or not visible(document.metadata)
            ):
                return {
                    "success": False,
                    "dataset_id": dataset_key,
                    "document_id": doc_key,
                    "message": "document not found",
                    "error_code": "dataset_document_not_found",
                    "document": None,
                    "chunks": [],
                    "total": 0,
                }
            if state.chunks_by_document is None:
                state.group_chunks()
            # Take a self-consistent preview at this lock acquisition. Later
            # renumbering, ACL updates and rebuilds can mutate the live objects.
            document = replace(document, metadata=dict(document.metadata or {}))
            chunks = [
                replace(chunk, metadata=dict(chunk.metadata or {}))
                for chunk in state.chunks_by_document.get(doc_key, ())
                if visible(chunk.metadata)
            ]
        can_manage = (
            (context := _coerce_access_context(access_context)) is not None
            and bool(context.actor_id)
            and not context.mod_id
            and _ensure_dataset_permission(
                context, DATASET_WRITE_PERMISSION, dataset_id=dataset_key
            )
            is None
        )
        selected = sorted(
            chunks,
            key=lambda item: (item.char_start, item.chunk_index),
        )
        start = max(0, int(offset))
        size = max(1, min(int(limit), 200))
        preview = []
        for chunk in selected[start : start + size]:
            key = chunk_key(chunk)
            preview.append(
                {
                    **_chunk_to_dict(chunk, public=True),
                    "chunk_key": key,
                    "enabled": key not in document.disabled_chunk_keys,
                    "document_version": document.version,
                }
            )
        return {
            "success": True,
            "dataset_id": dataset_key,
            "document": document.to_dict(),
            "chunks": preview,
            "can_manage_chunks": can_manage,
            "total": len(selected),
            "offset": start,
            "limit": size,
        }

    def synonyms(
        self,
        dataset_id: str,
        *,
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Return the dataset synonym groups used for query expansion."""
        dataset_key = _clean_key(dataset_id, default="default")
        context = _coerce_access_context(access_context)
        denied = _ensure_dataset_permission(
            context, DATASET_READ_PERMISSION, dataset_id=dataset_key
        )
        if denied is not None:
            return denied
        with self._repository.lock:
            state = self._repository.datasets.get(dataset_key)
            groups = normalize_synonyms((state.index or {}).get("synonyms")) if state else {}
        return {
            "success": True,
            "dataset_id": dataset_key,
            "synonyms": groups,
            "count": len(groups),
        }

    def set_synonyms(
        self,
        dataset_id: str,
        synonyms: Any,
        *,
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Replace the dataset synonym groups (empty mapping clears them)."""
        dataset_key = _clean_key(dataset_id, default="default")
        context = _coerce_access_context(access_context)
        tenant_key, denied = _resolve_tenant_for_access(
            context,
            "",
            required_permission=DATASET_WRITE_PERMISSION,
            default_without_context="",
            dataset_id=dataset_key,
        )
        if denied is not None:
            return denied
        try:
            cleaned = normalize_synonyms(synonyms)
        except ValueError as exc:
            return {"success": False, "dataset_id": dataset_key, "message": str(exc)}
        with self._repository.lock:
            state = self._repository.datasets.get(dataset_key)
            shared_denied = _ensure_tenant_allowed(
                context, "", dataset_id=dataset_key, operation="shared synonyms edit"
            )
            if (
                state is not None
                and shared_denied is not None
                and (
                    any(
                        doc.tenant_id != tenant_key
                        or not document_visible_to(doc.metadata, context)
                        for doc in state.documents.values()
                    )
                    or any(
                        (chunk.metadata or {}).get("tenant_id") != tenant_key
                        or not document_visible_to(chunk.metadata, context)
                        for chunk in state.chunks
                    )
                    or any(
                        pair.get("tenant_id") != tenant_key
                        for pair in state.index.get("qa_pairs", [])
                    )
                )
            ):
                return shared_denied
            if state is None:
                state = self._repository.datasets.setdefault(
                    dataset_key, _DatasetState(dataset_key)
                )
            state.index["synonyms"] = cleaned
            self._repository._persist_locked()
        return {
            "success": True,
            "dataset_id": dataset_key,
            "synonyms": cleaned,
            "count": len(cleaned),
        }

    def qa_pairs(
        self,
        dataset_id: str,
        *,
        tenant_id: str = "",
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """按租户读取问答对（问题参与召回，答案作为引用证据）。"""
        dataset_key = _clean_key(dataset_id, default="default")
        context = _coerce_access_context(access_context)
        tenant_key, denied = _resolve_tenant_for_access(
            context,
            tenant_id,
            required_permission=DATASET_READ_PERMISSION,
            default_without_context="",
            dataset_id=dataset_key,
        )
        if denied is not None:
            denied.update({"pairs": [], "total": 0})
            return denied
        with self._repository.lock:
            state = self._repository.datasets.get(dataset_key)
            rows = scoped_qa_pairs(state.index if state is not None else None, tenant_key)
        return {
            "success": True,
            "dataset_id": dataset_key,
            "pairs": rows,
            "total": len(rows),
        }

    def set_qa_pairs(
        self,
        dataset_id: str,
        payload: Any,
        *,
        tenant_id: str = "",
        replace: bool = True,
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """写入问答对；默认整租户替换，``replace=False`` 时按问题+答案追加去重。"""
        dataset_key = _clean_key(dataset_id, default="default")
        context = _coerce_access_context(access_context)
        tenant_key, denied = _resolve_tenant_for_access(
            context,
            tenant_id,
            required_permission=DATASET_WRITE_PERMISSION,
            default_without_context="",
            dataset_id=dataset_key,
        )
        if denied is not None:
            return denied
        try:
            normalized = normalize_qa_pairs(payload, strict=True)
        except ValueError as exc:
            return {"success": False, "dataset_id": dataset_key, "message": str(exc)}
        incoming = [{**pair, "tenant_id": tenant_key} for pair in normalized]
        with self._repository.lock:
            state = self._repository.datasets.setdefault(dataset_key, _DatasetState(dataset_key))
            existing = state.index.get("qa_pairs")
            rows = (
                [row for row in existing if isinstance(row, dict)]
                if isinstance(existing, list)
                else []
            )
            others = [row for row in rows if str(row.get("tenant_id") or "") != tenant_key]
            kept = (
                []
                if replace
                else [row for row in rows if str(row.get("tenant_id") or "") == tenant_key]
            )
            merged: list[dict[str, Any]] = []
            seen: set[str] = set()
            for row in [*kept, *incoming]:
                key = str(row.get("qa_id") or "")
                if key and key in seen:
                    continue
                if key:
                    seen.add(key)
                merged.append(row)
            if len(others) + len(merged) > MAX_QA_PAIRS:
                return {
                    "success": False,
                    "dataset_id": dataset_key,
                    "message": "QA exceeds dataset limit",
                }
            state.index["qa_pairs"] = [*others, *merged]
            self._repository._persist_locked()
        scoped = [row for row in merged if str(row.get("tenant_id") or "") == tenant_key]
        return {
            "success": True,
            "dataset_id": dataset_key,
            "pairs": scoped,
            "count": len(incoming),
            "total": len(scoped),
        }

    def delete_qa_pairs(
        self,
        dataset_id: str,
        *,
        tenant_id: str = "",
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """清空当前租户的问答对，其它租户不受影响。"""
        dataset_key = _clean_key(dataset_id, default="default")
        context = _coerce_access_context(access_context)
        tenant_key, denied = _resolve_tenant_for_access(
            context,
            tenant_id,
            required_permission=DATASET_WRITE_PERMISSION,
            default_without_context="",
            dataset_id=dataset_key,
        )
        if denied is not None:
            return denied
        removed = 0
        with self._repository.lock:
            state = self._repository.datasets.get(dataset_key)
            existing = state.index.get("qa_pairs") if state is not None else None
            if state is not None and isinstance(existing, list):
                keep = [
                    row
                    for row in existing
                    if isinstance(row, dict) and str(row.get("tenant_id") or "") != tenant_key
                ]
                removed = len(existing) - len(keep)
                state.index["qa_pairs"] = keep
                if removed:
                    self._repository._persist_locked()
        return {"success": True, "dataset_id": dataset_key, "removed": removed}

    def knowledge_graph(
        self,
        dataset_id: str,
        *,
        tenant_id: str = "",
        limit: int = 120,
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Build a bounded, explainable graph from persisted documents and chunks."""
        dataset_key = _clean_key(dataset_id, default="default")
        tenant_key, denied = _resolve_tenant_for_access(
            access_context,
            tenant_id,
            required_permission=DATASET_READ_PERMISSION,
            default_without_context="",
            dataset_id=dataset_key,
        )
        if denied is not None:
            denied.update({"nodes": [], "edges": [], "stats": {}})
            return denied
        visible = document_read_filter(dataset_key, access_context)
        with self._repository.lock:
            state = self._repository.datasets.get(dataset_key)
            if state is None:
                documents: list[DatasetDocument] = []
                chunks: list[RetrievedChunk] = []
            else:
                documents = [
                    doc
                    for doc in state.documents.values()
                    if (not tenant_key or doc.tenant_id == tenant_key) and visible(doc.metadata)
                ]
                chunks = filter_chunks_by_acl(
                    _filter_chunks(
                        enabled_chunks(state), tenant_id=tenant_key, version="", metadata_filter={}
                    ),
                    access_context,
                    dataset_id=dataset_key,
                )
        return _build_knowledge_graph_payload(
            dataset_id=dataset_key,
            tenant_id=tenant_key,
            documents=documents,
            chunks=chunks,
            limit=max(20, min(int(limit), 240)),
        )
