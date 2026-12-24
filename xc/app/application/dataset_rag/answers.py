"""Answer synthesis, streaming and retrieval across datasets."""

from __future__ import annotations

import os
import re
from collections.abc import AsyncIterator, Callable
from typing import Any

from starlette.concurrency import run_in_threadpool

from app.application.dataset_rag.models import (
    DatasetAccessContext,
    _chunk_to_dict,
    _citation_to_dict,
    _dict_to_retrieved_chunk,
)
from app.application.dataset_rag.retrieval_policy import (
    RerankFloor,
    _deterministic_answer,
    evidence_grounding,
    rerank_failure,
    resolve_min_relevance,
    valid_rerank_score,
)
from app.application.dataset_rag.vector_index import VectorIndexService
from app.infrastructure.rag import HybridRetriever, RetrievedChunk
from app.infrastructure.rag.citation_tracker import CitationTracker
from app.utils.operational_errors import RECOVERABLE_ERRORS

_DEFAULT_MAX_CONTEXT_CHARS = 16000
_MIN_CONTEXT_CHARS = 500
_MAX_CONTEXT_CHARS = 200_000


def _resolve_max_context_chars(requested: int | None) -> int:
    def _clamp(value: int) -> int:
        return max(_MIN_CONTEXT_CHARS, min(value, _MAX_CONTEXT_CHARS))

    try:
        if requested is not None and int(requested) > 0:
            return _clamp(int(requested))
    except (TypeError, ValueError):
        pass
    raw = os.environ.get("XCAGI_KB_MAX_CONTEXT_CHARS", "").strip()
    if not raw.isdigit():
        return _DEFAULT_MAX_CONTEXT_CHARS
    return _clamp(int(raw))


def _no_answer_message(result: dict[str, Any]) -> str:
    if (result.get("index") or {}).get("vector_retrieval_incomplete"):
        return "向量检索暂不可用，当前证据不足，暂无法确认是否存在相关知识。"
    return "知识库中没有找到与该问题足够相关的内容，请补充资料或换个问法。"


def _cited_answer(
    tracker: CitationTracker, raw: str, result: dict[str, Any], *, used_fallback: bool
) -> dict[str, Any]:
    if used_fallback:
        # The quoted question and excerpt can contain literal bracketed numbers.
        prefix = raw.removesuffix("[1]")
        raw = tracker.CITE_PATTERN.sub("", prefix) + "[1]"
    answer, citations, occurrences = tracker.attach_with_occurrences(raw)
    sources = []
    for citation in citations:
        source = _citation_to_dict(citation)
        # Multi-query sets dataset_id on each pooled row from its authorized query.
        dataset = (
            result["chunks"][citation.index - 1].get("dataset_id")
            if result.get("dataset_ids")
            else result.get("dataset_id")
        )
        if dataset:
            source["dataset_id"] = dataset
        sources.append(source)
    return {
        "answer": answer,
        "citations": sources,
        "answer_citation_occurrences": occurrences,
    }


_TOOL_CALL_BLOCK = re.compile(r"<tool_call>.*?</tool_call>|<function=[^>]*>.*?</function>", re.S | re.I)


def _clean_llm_answer_text(raw: str) -> str:
    text = str(raw or "")
    text = _TOOL_CALL_BLOCK.sub("", text)
    if "<tool_call>" in text or "<function=" in text:
        text = text[: min(i for i in (text.find("<tool_call>"), text.find("<function=")) if i >= 0)]
    return text


def _interleave_sources(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按文档轮询混排，防止前 top_k 条被单一文件占满而漏掉对比对象。"""
    groups: dict[str, list[dict[str, Any]]] = {}
    order: list[str] = []
    for row in rows or []:
        meta = row.get("metadata") or {}
        key = str(meta.get("document_id") or row.get("source") or meta.get("source") or "")
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(row)
    if len(order) < 2:
        return list(rows or [])
    result: list[dict[str, Any]] = []
    idx = 0
    while True:
        added = False
        for key in order:
            if idx < len(groups[key]):
                result.append(groups[key][idx])
                added = True
        if not added:
            break
        idx += 1
    return result


class DatasetAnswers:
    def __init__(
        self,
        vector: VectorIndexService,
        query: Callable[..., dict[str, Any]],
        multi_query: Callable[..., dict[str, Any]],
        record_gap: Callable[[str, str, str], None],
        recheck_anchors: Callable[..., list[dict[str, Any]]],
        sheet_evidence: Callable[..., tuple[str, list[dict[str, Any]]]] | None = None,
    ) -> None:
        self._vector = vector
        self._query = query
        self._multi_query = multi_query
        self._record_query_gap = record_gap
        self._recheck_anchors = recheck_anchors
        self._sheet_evidence = sheet_evidence

    def _compute_extra(
        self,
        result: dict[str, Any],
        *,
        dataset_id: str,
        query: str,
        tenant_id: str,
        version: str | int,
        metadata_filter: dict[str, Any] | None,
        access_context: DatasetAccessContext | dict[str, Any] | None,
    ) -> tuple[str, list[dict[str, Any]]]:
        if self._sheet_evidence is None or not result.get("success"):
            return "", []
        try:
            return self._sheet_evidence(
                dataset_id=dataset_id,
                query=query,
                tenant_id=tenant_id,
                version=version,
                metadata_filter=metadata_filter,
                access_context=access_context,
                chunks=result.get("chunks") or [],
            )
        except RECOVERABLE_ERRORS:
            return "", []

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
        top_k_req = max(1, int(top_k))
        pool_k = top_k_req if top_k_req <= 1 else max(top_k_req, min(30, top_k_req * 6))
        result = self._query(
            dataset_id=dataset_id,
            query=query,
            top_k=pool_k,
            tenant_id=tenant_id,
            version=version,
            metadata_filter=metadata_filter,
            rerank=rerank,
            rerank_score_threshold=rerank_score_threshold,
            access_context=access_context,
            context_window=1,
            history=history,
            min_relevance=min_relevance,
            mmr_lambda=mmr_lambda,
            retrieval_mode=retrieval_mode,
            vector_weight=vector_weight,
            keyword_weight=keyword_weight,
            expand_section=expand_section,
        )
        pool = list(result.get("chunks") or []) if isinstance(result.get("chunks"), list) else []
        if pool:
            interleaved = _interleave_sources(pool)
            by_group: dict[str, list[dict[str, Any]]] = {}
            for row in pool:
                meta = row.get("metadata") or {}
                gkey = str(meta.get("document_id") or row.get("source") or "")
                by_group.setdefault(gkey, []).append(row)
            selected_rows = interleaved[:top_k_req]
            for row in selected_rows:
                meta = row.get("metadata") or {}
                gkey = str(meta.get("document_id") or row.get("source") or "")
                siblings = by_group.get(gkey) or []
                sibling_texts = [
                    str(s.get("text") or "")
                    for s in siblings
                    if s is not row and str(s.get("text") or "").strip()
                ]
                own_text = str(row.get("text") or "")
                if not sibling_texts:
                    continue
                combined = own_text
                for extra_t in sibling_texts:
                    if extra_t not in combined:
                        combined = combined + "\n\n" + extra_t
                if len(combined) <= 3500:
                    new_meta = dict(meta)
                    new_meta["context"] = combined
                    new_meta["context_mode"] = "section"
                    row["metadata"] = new_meta
            result["chunks"] = selected_rows
        extra_context, calc_items = self._compute_extra(
            result,
            dataset_id=dataset_id,
            query=query,
            tenant_id=tenant_id,
            version=version,
            metadata_filter=metadata_filter,
            access_context=access_context,
        )
        synthesized = self._synthesize_answer(
            result,
            llm_call=llm_call,
            max_context_chars=max_context_chars,
            extra_context=extra_context,
        )
        if calc_items:
            synthesized["computed_facts"] = calc_items
        if (
            synthesized.get("no_answer")
            and result.get("chunks")
            and not calc_items
            and not (result.get("index") or {}).get("vector_retrieval_incomplete")
        ):
            self._record_query_gap(dataset_id, query, str(result.get("tenant_id") or tenant_id))
        return synthesized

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
        """Query several datasets and rank their pooled candidates on one scale.

        Mature knowledge bases (Dify / FastGPT / RAGFlow) let one question span a
        whole knowledge-base group; per-dataset query alone cannot answer that.
        Per-dataset scores are rank-based and saturate at the same value, so fusion
        pools each dataset's candidates and re-runs hybrid retrieval over the union
        instead of comparing incomparable per-dataset scores. Each dataset keeps
        its own tenant and ACL checks - pooling never widens visibility.
        """
        keys: list[str] = []
        for raw in dataset_ids or []:
            key = str(raw or "").strip()
            if key and key not in keys:
                keys.append(key)
        if not keys:
            return {
                "success": False,
                "message": "dataset_ids is required",
                "dataset_ids": [],
                "query": query,
                "chunks": [],
                "citations": [],
                "answer": "",
            }
        if rerank_score_threshold is not None and not valid_rerank_score(rerank_score_threshold):
            return rerank_failure(dataset_ids=keys, invalid=True)
        floor = RerankFloor(rerank_score_threshold) if rerank_score_threshold is not None else None
        original_query = query
        rewritten = ""
        if history:
            from app.infrastructure.llm.query_rewrite import rewrite_query

            rewritten = rewrite_query(query, history)
            if rewritten:
                query = rewritten
        finals = max(1, min(int(top_k), 50))
        candidate_k = max(finals * 4, 20)
        results: list[tuple[str, dict[str, Any]]] = []
        failures: list[dict[str, Any]] = []
        pooled: list[dict[str, Any]] = []
        retrieval_index: dict[str, Any] = {}
        for key in keys:
            result = self._query(
                dataset_id=key,
                query=query,
                top_k=candidate_k,
                tenant_id=tenant_id,
                version=version,
                metadata_filter=metadata_filter,
                rerank=False,
                _pool_candidates=floor is not None,
                access_context=access_context,
                context_window=0 if floor else context_window,
                min_relevance=min_relevance,
                retrieval_mode=retrieval_mode,
                vector_weight=vector_weight,
                keyword_weight=keyword_weight,
                expand_section=False if floor else expand_section,
                # Retrieval uses the shared rewrite; gap accounting uses the user's text unless suppressed.
                _gap_original_query=(
                    original_query if _gap_original_query is None else _gap_original_query
                ),
            )
            if (result.get("index") or {}).get("vector_retrieval_incomplete"):
                retrieval_index["vector_retrieval_incomplete"] = True
            if not result.get("success"):
                failures.append(
                    {"dataset_id": key, "message": str(result.get("message") or "query failed")}
                )
                continue
            results.append((key, result))
            if (
                _answer_gap_scopes is not None
                and not (result.get("index") or {}).get("vector_retrieval_incomplete")
                and result.get("chunks")
                and result.get("answer_grounded") is False
            ):
                _answer_gap_scopes.append((key, str(result.get("tenant_id") or tenant_id)))
            for row in result.get("chunks") or []:
                if not isinstance(row, dict):
                    continue
                raw_metadata = row.get("metadata")
                metadata = raw_metadata if isinstance(raw_metadata, dict) else {}
                pooled.append(
                    {
                        **row,
                        "dataset_id": key,
                        "metadata": {**metadata, "_dataset_id": key},
                    }
                )
        fused = self._pool_retrieve(
            pooled,
            query,
            finals,
            rerank=rerank,
            floor=floor,
            mmr_lambda=mmr_lambda,
            retrieval_mode=retrieval_mode,
            vector_weight=vector_weight,
            keyword_weight=keyword_weight,
            retrieval_index=retrieval_index,
        )
        if fused is None:
            return rerank_failure(dataset_ids=keys)
        if fused:
            fused = self._recheck_anchors(
                fused,
                tenants={key: str(result.get("tenant_id") or "") for key, result in results},
                version=version,
                metadata_filter=metadata_filter,
                access_context=access_context,
                query_text=None if floor else query.strip(),
                anchors_only=floor is not None,
                context_window=context_window,
                expand_section=expand_section,
            )
        grounding = evidence_grounding(query, [_dict_to_retrieved_chunk(row) for row in fused])
        threshold = resolve_min_relevance(min_relevance)
        incomplete = bool(retrieval_index.get("vector_retrieval_incomplete"))
        payload: dict[str, Any] = {
            "success": bool(results) and (bool(fused) or not incomplete),
            "dataset_ids": keys,
            "query": query,
            "chunks": fused,
            "citations": [],
            "answer": "",
            "grounding": round(grounding, 4),
            "min_relevance": round(threshold, 4),
            "answer_grounded": bool(fused) and grounding >= threshold,
            **(floor.report if floor else {}),
            "tenant_id": str(results[0][1].get("tenant_id") if results else ""),
            "version": str(version or ""),
            "datasets": [
                {
                    "dataset_id": key,
                    "vector_backend_used": bool(result.get("vector_backend_used")),
                    "index": result.get("index") or {},
                }
                for key, result in results
            ],
        }
        if incomplete:
            payload["index"] = retrieval_index
            if not fused:
                payload["error_code"] = "vector_retrieval_unavailable"
                payload["message"] = "向量检索暂不可用，无法确认知识库无命中"
        if rewritten:
            payload["original_query"] = original_query
            payload["query_rewritten"] = True
        if failures:
            payload["failed_datasets"] = failures
        return payload

    def _pool_retrieve(
        self,
        pooled: list[dict[str, Any]],
        query: str,
        top_k: int,
        *,
        rerank: bool,
        floor: RerankFloor | None = None,
        mmr_lambda: float | None = None,
        retrieval_mode: str = "hybrid",
        vector_weight: float = 1.0,
        keyword_weight: float = 1.0,
        retrieval_index: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]] | None:
        """Rank pooled candidates from several datasets on a single scoring scale."""
        if not pooled:
            return []
        rows: dict[tuple[str, str, int], dict[str, Any]] = {}
        for row in pooled:
            raw_metadata = row.get("metadata")
            metadata = raw_metadata if isinstance(raw_metadata, dict) else {}
            key = (
                str(metadata.get("_dataset_id") or ""),
                str(metadata.get("document_id") or row.get("source") or ""),
                int(row.get("chunk_index") or 0),
            )
            rows.setdefault(key, row)
        chunks = [_dict_to_retrieved_chunk(row) for row in rows.values()]
        # 向量/BM25 两条通道各自默认只取 10 条；候选池要做 MMR 时必须全量排序，
        # 否则长尾里的独立文档根本进不了池子。
        retriever = HybridRetriever(
            embedder=self._vector.embedder,
            top_k=len(chunks),
            top_k_vector=len(chunks),
            top_k_bm25=len(chunks),
            mode=retrieval_mode,
            vector_weight=vector_weight,
            keyword_weight=keyword_weight,
        )
        retriever.index(chunks)
        top = retriever.retrieve(query)
        if retrieval_index is not None and retriever.vector_retrieval_incomplete:
            retrieval_index["vector_retrieval_incomplete"] = True
        from app.application.dataset_rag.retrieval import (
            _auto_rerank_available,
            _rerank_chunks,
            _semantic_rerank_chunks,
        )
        from app.application.dataset_rag.retrieval_policy import (
            mmr_rerank,
            resolve_mmr_lambda,
        )

        try:
            auto = False if rerank else _auto_rerank_available()
        except (RuntimeError, TypeError, OverflowError):
            if floor is None:
                raise
            return None
        lambda_value = resolve_mmr_lambda(mmr_lambda)
        # MMR 需要完整候选池才能在长尾里挑出「不同文档」；池子本身已按
        # 每个库的候选上限收敛，不会无限膨胀。
        retrieve_k = len(top) if lambda_value > 0 else top_k
        if rerank or auto or floor is not None:
            ranked = _semantic_rerank_chunks(query, top, top_k=retrieve_k, auto=auto, floor=floor)
            if ranked is None and floor is not None:
                return None
            top = ranked if ranked is not None else _rerank_chunks(query, top, top_k=retrieve_k)
        else:
            top = top[:retrieve_k]
        if lambda_value > 0:
            top = mmr_rerank(
                query,
                top,
                lambda_=lambda_value,
                top_k=top_k,
                embedder=self._vector.embedder,
            )
        output: list[dict[str, Any]] = []
        for chunk in top:
            metadata = chunk.metadata or {}
            key = (
                str(metadata.get("_dataset_id") or ""),
                str(metadata.get("document_id") or chunk.source or ""),
                int(chunk.chunk_index or 0),
            )
            row = rows.get(key) or {}
            output.append(
                {
                    **_chunk_to_dict(chunk, public=True),
                    "dataset_id": str(row.get("dataset_id") or metadata.get("_dataset_id") or ""),
                }
            )
        return output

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
        low_relevance_scopes: list[tuple[str, str]] = []
        result = self._multi_query(
            dataset_ids=dataset_ids,
            query=query,
            top_k=top_k,
            tenant_id=tenant_id,
            version=version,
            metadata_filter=metadata_filter,
            rerank=rerank,
            rerank_score_threshold=rerank_score_threshold,
            access_context=access_context,
            context_window=1,
            history=history,
            min_relevance=min_relevance,
            mmr_lambda=mmr_lambda,
            retrieval_mode=retrieval_mode,
            vector_weight=vector_weight,
            keyword_weight=keyword_weight,
            expand_section=expand_section,
            _answer_gap_scopes=low_relevance_scopes,
        )
        answer = self._synthesize_answer(
            result, llm_call=llm_call, max_context_chars=max_context_chars
        )
        if answer.get("no_answer") and not (result.get("index") or {}).get(
            "vector_retrieval_incomplete"
        ):
            for dataset_id, resolved_tenant in low_relevance_scopes:
                self._record_query_gap(dataset_id, query, resolved_tenant)
        return answer

    def _prepare_answer_prompt(
        self,
        result: dict[str, Any],
        *,
        max_context_chars: int | None = None,
        extra_context: str = "",
    ) -> tuple[str, CitationTracker, list[RetrievedChunk]] | None:
        """构造带引用编号与预算的证据提示词；拒答场景返回 None。"""
        if result.get("success") is False or (
            (not result.get("chunks") or result.get("answer_grounded") is False)
            and not extra_context
        ):
            return None
        retrieved = [_dict_to_retrieved_chunk(row) for row in result["chunks"]]
        prompt_chunks: list[RetrievedChunk] = []
        for row, chunk in zip(result["chunks"], retrieved, strict=True):
            meta = row.get("metadata") or {}
            # 章节扩展（section）按契约进入正文；window 邻居切片只有前 500 字且相互重叠，
            # 若替换正文会把表格合计行截断，因此 window 模式直接使用完整块原文。
            context = str(meta.get("context") or "") if meta.get("context_mode") == "section" else ""
            if not context or context == chunk.text:
                prompt_chunks.append(chunk)
            else:
                prompt_chunks.append(
                    RetrievedChunk(
                        text=context,
                        score=chunk.score,
                        source=chunk.source,
                        chunk_index=chunk.chunk_index,
                        char_start=chunk.char_start,
                        char_end=chunk.char_end,
                        metadata=chunk.metadata,
                        source_url=chunk.source_url,
                        page=chunk.page,
                    )
                )
        budget = _resolve_max_context_chars(max_context_chars)
        budgeted: list[RetrievedChunk] = []
        used = 0
        truncated = False
        for chunk in prompt_chunks:
            remaining = budget - used
            if remaining <= 0:
                truncated = True
                break
            text = chunk.text
            if len(text) > remaining:
                truncated = True
                if remaining == 1:
                    break
                text = text[: remaining - 1] + "…"
            budgeted.append(
                RetrievedChunk(
                    text=text,
                    score=chunk.score,
                    source=chunk.source,
                    chunk_index=chunk.chunk_index,
                    char_start=chunk.char_start,
                    char_end=chunk.char_end,
                    metadata=chunk.metadata,
                    source_url=chunk.source_url,
                    page=chunk.page,
                )
            )
            used += len(text)
        prompt_max_chars = budget + len(budgeted) * 320 + 64
        prompt, visible_count, emitted_chars, format_truncated = CitationTracker(
            retrieved_chunks=budgeted
        ).format_for_prompt_with_stats(
            max_chars=prompt_max_chars,
            max_excerpt_chars=None,
            max_source_chars=256,
        )
        result["context_chars"] = emitted_chars + len(extra_context)
        result["context_truncated"] = truncated or format_truncated or visible_count < len(budgeted)
        if visible_count == 0 or emitted_chars == 0 or not prompt.strip():
            if not extra_context:
                return None
            return extra_context, CitationTracker(retrieved_chunks=[]), []
        if extra_context:
            prompt = extra_context + "\n\n" + prompt
        tracker = CitationTracker(retrieved_chunks=retrieved[:visible_count])
        return prompt, tracker, retrieved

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
        """SSE 事件流：meta → 若干 delta → done（拒答时直接 delta+done）。"""

        def retrieve() -> dict[str, Any]:
            result = self._query(
                dataset_id=dataset_id,
                query=query,
                top_k=top_k,
                tenant_id=tenant_id,
                version=version,
                metadata_filter=metadata_filter,
                rerank=rerank,
                rerank_score_threshold=rerank_score_threshold,
                access_context=access_context,
                context_window=1,
                history=history,
                min_relevance=min_relevance,
                mmr_lambda=mmr_lambda,
                retrieval_mode=retrieval_mode,
                vector_weight=vector_weight,
                keyword_weight=keyword_weight,
                expand_section=expand_section,
            )
            # query() already records successful empty results. Record nonempty
            # low-relevance refusals before emitting meta, even if SSE disconnects.
            if (
                result.get("success")
                and not (result.get("index") or {}).get("vector_retrieval_incomplete")
                and result.get("chunks")
                and result.get("answer_grounded") is False
            ):
                self._record_query_gap(dataset_id, query, str(result.get("tenant_id") or tenant_id))
            return result

        # Share the existing bounded ASGI worker pool and retain request context.
        result = await run_in_threadpool(retrieve)
        extra_context, calc_items = await run_in_threadpool(
            self._compute_extra,
            result,
            dataset_id=dataset_id,
            query=query,
            tenant_id=tenant_id,
            version=version,
            metadata_filter=metadata_filter,
            access_context=access_context,
        )
        yield {
            "event": "meta",
            "data": {
                "success": bool(result.get("success")),
                "dataset_id": result.get("dataset_id", dataset_id),
                "query": result.get("query", query),
                "grounding": result.get("grounding", 0.0),
                "answer_grounded": result.get("answer_grounded", False),
                "chunk_count": len(result.get("chunks") or []),
                **({"computed_facts": calc_items} if calc_items else {}),
                **(
                    {"vector_retrieval_incomplete": True}
                    if (result.get("index") or {}).get("vector_retrieval_incomplete")
                    else {}
                ),
                **({"rerank_filter": result["rerank_filter"]} if "rerank_filter" in result else {}),
                "chunks": result.get("chunks") or [],
            },
        }
        prepared = await run_in_threadpool(
            self._prepare_answer_prompt,
            result,
            max_context_chars=max_context_chars,
            extra_context=extra_context,
        )
        query_text = str(result.get("query") or query)
        if not result.get("success"):
            yield {
                "event": "error",
                "data": (
                    {"message": result["message"], "error_code": result["error_code"]}
                    if result.get("error_code")
                    in {
                        "rerank_unavailable",
                        "invalid_rerank_threshold",
                        "vector_retrieval_unavailable",
                    }
                    else {"message": "知识库检索失败，请检查访问权限和查询条件"}
                ),
            }
            return
        if prepared is None:
            refusal = _no_answer_message(result)
            yield {"event": "delta", "data": {"text": refusal}}
            yield {
                "event": "done",
                "data": {
                    "answer": refusal,
                    "citations": [],
                    "answer_citation_occurrences": [],
                    "no_answer": True,
                    "answer_grounded": False,
                    "context_chars": result.get("context_chars", 0),
                    "context_truncated": bool(result.get("context_truncated")),
                },
            }
            return
        prompt, tracker, retrieved = prepared
        if llm_stream is None:
            from app.infrastructure.llm.knowledge_answer import get_kb_answer_stream

            llm_stream = get_kb_answer_stream()
        pieces: list[str] = []
        if llm_stream is not None:
            async for piece in llm_stream(query_text, prompt):
                if not piece:
                    continue
                pieces.append(str(piece))
                yield {"event": "delta", "data": {"text": str(piece)}}
        used_fallback = not pieces
        if used_fallback:
            tracker = CitationTracker(retrieved_chunks=retrieved[:1])
            fallback = _deterministic_answer(query_text, retrieved)
            pieces.append(fallback)
            yield {"event": "delta", "data": {"text": fallback}}
        yield {
            "event": "done",
            "data": {
                **_cited_answer(tracker, "".join(pieces), result, used_fallback=used_fallback),
                "context_chars": result.get("context_chars", 0),
                "context_truncated": bool(result.get("context_truncated")),
            },
        }

    def _synthesize_answer(
        self,
        result: dict[str, Any],
        *,
        llm_call: Callable[[str, str], str] | None = None,
        max_context_chars: int | None = None,
        extra_context: str = "",
    ) -> dict[str, Any]:
        if not result.get("success"):
            result.setdefault("answer", "")
            result.setdefault("citations", [])
            result["answer_citation_occurrences"] = []
            result.setdefault("raw", "")
            return result
        prepared = self._prepare_answer_prompt(
            result, max_context_chars=max_context_chars, extra_context=extra_context
        )
        if prepared is None:
            # 没有候选或证据覆盖率低于门槛时明确拒答，避免模型用无关片段编造答案。
            result["answer"] = _no_answer_message(result)
            result["citations"] = []
            result["answer_citation_occurrences"] = []
            result["raw"] = ""
            result["no_answer"] = True
            result["answer_grounded"] = False
            return result
        prompt, tracker, retrieved = prepared
        if llm_call is None:
            from app.infrastructure.llm.knowledge_answer import get_kb_answer_llm_call

            llm_call = get_kb_answer_llm_call()
        query_text = str(result.get("query") or "")
        raw_answer = _clean_llm_answer_text(llm_call(query_text, prompt) if llm_call else "")
        if (not raw_answer or not raw_answer.strip()) and llm_call:
            raw_answer = _clean_llm_answer_text(
                llm_call(query_text, prompt + "\n\n（请直接以中文写出最终文字答案，严禁输出任何 <tool_call> 或函数调用标记。）")
            )
        used_fallback = not (raw_answer and raw_answer.strip())
        if used_fallback:
            tracker = CitationTracker(retrieved_chunks=retrieved[:1])
            raw_answer = _deterministic_answer(str(result.get("query") or ""), retrieved)
        result.update(_cited_answer(tracker, raw_answer, result, used_fallback=used_fallback))
        result["raw"] = raw_answer
        return result
