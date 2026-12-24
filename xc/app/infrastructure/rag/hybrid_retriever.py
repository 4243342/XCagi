"""混合检索（独立向量候选 + BM25S + RRF 融合）。"""

from __future__ import annotations

import hashlib
import logging
import re
import threading
from collections import OrderedDict
from collections.abc import Callable, Iterable
from concurrent.futures import Future
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, SupportsFloat

from app.domain.dataset_rag.vector_similarity import cosine_similarity, embedding_fingerprint
from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)

# 中文功能字：几乎每条文本都有，保留会稀释 BM25 关键词信号。
_CJK_STOP_CHARS = frozenset(
    "的了呢吧啊哦呀吗嘛么是在有和与或及就都也还我你他她它个这那怎什请问可需要多少几天内已未被把让给对从向于为以之其"
)


@dataclass
class RetrievedChunk:
    """检索结果。"""

    text: str
    score: float
    source: str = "hybrid"  # vector / bm25 / hybrid
    chunk_index: int = 0
    char_start: int = 0
    char_end: int = 0
    metadata: dict[str, Any] | None = None
    source_url: str = ""
    page: int | None = None


def _non_negative(value: Any, default: float) -> float:
    """权重必须非负；负数或非数值回落到默认值。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if number >= 0 else default


def _index_text(chunk: RetrievedChunk) -> str:
    """BM25 索引文本：来源文件名/标题 + 正文 + 自动生成的问题（Q&A 增强）；向量仍按正文计算。"""
    metadata = chunk.metadata or {}
    source_label = str(metadata.get("source") or "").strip()
    parts: list[str] = []
    if source_label:
        # 文件名常包含客户/科目等正文未重复出现的关键标识，前置并保留两次提高匹配权重。
        parts.extend([source_label, source_label])
    questions = metadata.get("auto_questions")
    if isinstance(questions, (list, tuple)):
        parts.extend(str(question).strip() for question in questions if str(question).strip())
    if parts:
        return chunk.text + "\n" + "\n".join(parts)
    return chunk.text


class _BM25Index(Protocol):
    def index(self, corpus: list[list[str]], *, show_progress: bool) -> None: ...

    def get_scores(self, query_tokens: list[str]) -> Iterable[SupportsFloat]: ...


class _BM25Module(Protocol):
    def BM25(self, *, k1: float, b: float, method: str) -> _BM25Index: ...


# BM25S ships no typing metadata. Keep a static runtime import for frozen builds.
if TYPE_CHECKING:
    bm25s: _BM25Module
else:
    import bm25s


class BM25:
    """BM25S adapter preserving the application's Chinese tokenization contract."""

    def __init__(self, k1: float = 1.5, b: float = 0.75) -> None:
        self.k1 = k1
        self.b = b
        self._index: _BM25Index | None = None
        self._n_docs = 0

    def fit(self, docs: list[str]) -> None:
        tokenized = [self._index_tokens(d) for d in docs]
        self._n_docs = len(tokenized)
        self._index = None
        if any(tokenized):
            self._index = bm25s.BM25(k1=self.k1, b=self.b, method="lucene")
            self._index.index(tokenized, show_progress=False)

    def score(self, query: str) -> list[float]:
        q_tokens = self._index_tokens(query)
        if self._index is None or not q_tokens:
            return [0.0] * self._n_docs
        return [float(score) for score in self._index.get_scores(q_tokens)]

    def _index_tokens(self, text: str) -> list[str]:
        """在单字/英文词基础上补充数字补零归一词元（如 4 与 04 互相可命中）。"""
        base = self._tokenize(text)
        extra: list[str] = []
        for t in base:
            if t.isascii() and t.isdigit():
                norm = str(int(t))
                extra.append("n:" + norm)
                if len(norm) == 1:
                    extra.append("n:0" + norm)
        return base + extra

    @staticmethod
    def _tokenize(text: str) -> list[str]:
        if not text:
            return []
        # 支持中英：英文按词、中文按字（去掉高频功能字）
        tokens: list[str] = []
        for part in re.split(r"([\u4e00-\u9fff])", text):
            if not part:
                continue
            if re.match(r"[\u4e00-\u9fff]", part):
                if part not in _CJK_STOP_CHARS:
                    tokens.append(part)
            else:
                tokens.extend(re.findall(r"[A-Za-z0-9]+", part.lower()))
        return [t for t in tokens if t]


class BM25IndexCache:
    """Reuse immutable indexes by exact scope and ordered input within one total budget."""

    MAX_DOCUMENTS = 10_000
    MAX_CHARACTERS = 2_000_000
    MAX_ENTRIES = 8

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._build_slots = threading.BoundedSemaphore(2)
        self._entries: OrderedDict[tuple[tuple, bytes], tuple[BM25, int, int]] = OrderedDict()
        self._pending: dict[tuple[tuple, bytes], Future[BM25]] = {}

    def get(self, scope: tuple, texts: list[str]) -> BM25:
        documents, characters = len(texts), sum(map(len, texts))
        cacheable = documents <= self.MAX_DOCUMENTS and characters <= self.MAX_CHARACTERS
        digest = hashlib.sha256()
        for text in texts:
            data = text.encode("utf-8", errors="surrogatepass")
            digest.update(len(data).to_bytes(8, "big"))
            digest.update(data)
        key = (scope, digest.digest())
        with self._lock:
            cached = self._entries.get(key)
            if cacheable and cached is not None:
                self._entries.move_to_end(key)
                return cached[0]
            pending = self._pending.get(key)
            owner = pending is None
            if pending is None:
                pending = Future()
                self._pending[key] = pending
        if not owner:
            return pending.result()
        try:
            with self._build_slots:
                index = BM25()
                index.fit(texts)
        except BaseException as exc:
            # Wake all same-key callers, propagate the failure, and permit retry.
            with self._lock:
                self._pending.pop(key)
                pending.set_exception(exc)
            raise
        with self._lock:
            if cacheable:
                self._entries[key] = (index, documents, characters)
                while (
                    len(self._entries) > self.MAX_ENTRIES
                    or sum(item[1] for item in self._entries.values()) > self.MAX_DOCUMENTS
                    or sum(item[2] for item in self._entries.values()) > self.MAX_CHARACTERS
                ):
                    self._entries.popitem(last=False)
            self._pending.pop(key)
            pending.set_result(index)
        return index


class HybridRetriever:
    """
    向量 + BM25 + RRF 融合检索器。

    流程：
      1) 向量检索：embedder + cosine，取 top_k_v
      2) 关键词检索：BM25 取 top_k_b
      3) RRF 融合：score(d) = Σ 1 / (k + rank_i(d))
      4) 取 top_k
    """

    DEFAULT_K = 60  # RRF 常数
    DEFAULT_TOP_K_VECTOR = 10
    DEFAULT_TOP_K_BM25 = 10
    DEFAULT_TOP_K = 5
    DEFAULT_MODE = "hybrid"
    MODES = frozenset({"hybrid", "vector", "keyword"})
    DEFAULT_VECTOR_WEIGHT = 1.0
    DEFAULT_KEYWORD_WEIGHT = 1.0

    def __init__(
        self,
        embedder: Callable[[str], list[float]] | None = None,
        *,
        k: int = DEFAULT_K,
        top_k_vector: int = DEFAULT_TOP_K_VECTOR,
        top_k_bm25: int = DEFAULT_TOP_K_BM25,
        top_k: int = DEFAULT_TOP_K,
        mode: str = DEFAULT_MODE,
        vector_weight: float = DEFAULT_VECTOR_WEIGHT,
        keyword_weight: float = DEFAULT_KEYWORD_WEIGHT,
        vector_candidates: list[RetrievedChunk] | None = None,
    ) -> None:
        self._embedder = embedder
        self._k = k
        self._top_k_vector = top_k_vector
        self._top_k_bm25 = top_k_bm25
        self._top_k = top_k
        normalized_mode = str(mode or self.DEFAULT_MODE).strip().lower()
        self._mode = normalized_mode if normalized_mode in self.MODES else self.DEFAULT_MODE
        self._vector_weight = _non_negative(vector_weight, self.DEFAULT_VECTOR_WEIGHT)
        self._keyword_weight = _non_negative(keyword_weight, self.DEFAULT_KEYWORD_WEIGHT)
        # Explicit single-channel modes retain their existing weight contract.
        self._keyword_enabled = self._mode == "keyword" or (
            self._mode == "hybrid" and self._keyword_weight > 0
        )
        self._vector_enabled = self._mode == "vector" or (
            self._mode == "hybrid" and self._vector_weight > 0
        )
        self._chunks: list[RetrievedChunk] = []
        self._bm25 = BM25()
        self._embeddings: list[list[float]] = []
        self._vector_candidates = vector_candidates
        self._vector_index_incomplete = False
        self.vector_retrieval_incomplete = False

    def index(
        self, chunks: list[RetrievedChunk], *,
        keyword_cache: BM25IndexCache | None = None, scope: tuple = (),
    ) -> None:
        self._chunks = list(chunks)
        if self._keyword_enabled:
            texts = [_index_text(chunk) for chunk in chunks]
            if keyword_cache is None:
                self._bm25 = BM25()
                self._bm25.fit(texts)
            else:
                self._bm25 = keyword_cache.get(scope, texts)
        self._embeddings = []
        self._vector_index_incomplete = False
        self.vector_retrieval_incomplete = False
        if not self._vector_enabled or self._vector_candidates is not None:
            return
        fingerprint = embedding_fingerprint(self._embedder)
        try:
            for chunk in chunks:
                metadata = chunk.metadata or {}
                cached = metadata.get("_embedding")
                if isinstance(cached, list) and cached:
                    if fingerprint and metadata.get("_embedding_fingerprint") != fingerprint:
                        # Keep this row in the keyword corpus until its rebuild commits.
                        self._embeddings.append([])
                    else:
                        self._embeddings.append([float(value) for value in cached])
                elif self._embedder is not None:
                    vector = self._embedder(chunk.text)
                    if not vector:
                        self._vector_index_incomplete = True
                    self._embeddings.append(vector)
                else:
                    self._embeddings.append([])
        except RECOVERABLE_ERRORS as exc:
            logger.warning("embedder 计算失败，混合检索降级为 BM25: %s", exc)
            self._embeddings = []
            self._vector_index_incomplete = True

    def retrieve(
        self,
        query: str,
        *,
        top_k: int | None = None,
        min_vector_score: float = 0.0,
    ) -> list[RetrievedChunk]:
        """融合检索；低于 ``min_vector_score`` 的向量命中不参与融合。"""
        self.vector_retrieval_incomplete = self._vector_index_incomplete
        if not self._chunks:
            return []
        limit = max(1, int(top_k or self._top_k))

        # 1) BM25
        bm25_scores = self._bm25.score(query) if self._keyword_enabled else []
        bm25_ranked = (
            sorted(
                (i for i in range(len(self._chunks)) if bm25_scores[i] > 0),
                key=lambda i: bm25_scores[i],
                reverse=True,
            )[: self._top_k_bm25]
            if self._keyword_enabled
            else []
        )

        # 2) Vector
        vector_ranked: list[int] = []
        floor = max(0.0, float(min_vector_score))
        if self._vector_enabled and self._vector_candidates is not None:
            positions = {self._chunk_key(chunk): i for i, chunk in enumerate(self._chunks)}
            for candidate in self._vector_candidates:
                idx = positions.get(self._chunk_key(candidate))
                if idx is not None and candidate.score > floor and idx not in vector_ranked:
                    vector_ranked.append(idx)
            vector_ranked = vector_ranked[: self._top_k_vector]
        elif self._vector_enabled and self._embedder is not None and self._embeddings:
            try:
                q_vec = self._embedder(query)
                if not q_vec:
                    self.vector_retrieval_incomplete = True
                else:
                    sims = [cosine_similarity(q_vec, e) for e in self._embeddings]
                    vector_ranked = sorted(
                        (i for i in range(len(self._chunks)) if sims[i] > floor),
                        key=lambda i: sims[i],
                        reverse=True,
                    )[: self._top_k_vector]
            except RECOVERABLE_ERRORS as e:
                self.vector_retrieval_incomplete = True
                logger.warning("向量检索失败: %s", e)

        # 3) RRF（可加权：精确编号依赖关键词、语义改写依赖向量）
        scores: dict[int, float] = {}
        for rank, idx in enumerate(vector_ranked):
            scores[idx] = scores.get(idx, 0.0) + self._vector_weight / (self._k + rank + 1)
        for rank, idx in enumerate(bm25_ranked):
            scores[idx] = scores.get(idx, 0.0) + self._keyword_weight / (self._k + rank + 1)

        # 4) 取 top_k
        ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)[:limit]
        results: list[RetrievedChunk] = []
        for idx, score in ranked:
            c = self._chunks[idx]
            results.append(
                RetrievedChunk(
                    text=c.text,
                    score=float(score),
                    source=(
                        "hybrid"
                        if (idx in vector_ranked and idx in bm25_ranked)
                        else ("vector" if idx in vector_ranked else "bm25")
                    ),
                    chunk_index=c.chunk_index,
                    char_start=c.char_start,
                    char_end=c.char_end,
                    metadata=c.metadata,
                    source_url=c.source_url,
                    page=c.page,
                )
            )
        return results

    @staticmethod
    def _chunk_key(chunk: RetrievedChunk) -> tuple[Any, ...]:
        metadata = chunk.metadata or {}
        return (
            str(metadata.get("tenant_id") or ""),
            str(
                metadata.get("document_id") or metadata.get("qa_id") or metadata.get("source") or ""
            ),
            str(metadata.get("document_version") or ""),
            str(metadata.get("_embedding_fingerprint") or ""),
            chunk.chunk_index,
            chunk.char_start,
            chunk.char_end,
            chunk.text,
        )
