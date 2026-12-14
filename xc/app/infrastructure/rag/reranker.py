"""Cross-encoder reranker（成熟组件复用：fastembed / sentence-transformers）。

优先 fastembed（Apache-2.0，ONNX Runtime，无 torch），未安装时退回
sentence-transformers。默认关闭，避免首次查询静默下载大模型；显式设置
``FHD_RERANK_ENABLED=1`` 或 ``FHD_RERANK_MODEL`` 后启用。当 embedding 降级为
hash（无语义向量）时，可显式设置 ``FHD_RERANK_AUTO=1`` 让检索自动精排；模型不可用
时由调用方回退到词法重排，不影响检索主链路。
"""

from __future__ import annotations

import hashlib
import importlib.util
import logging
import os
import threading
import time
from concurrent.futures import Future, wait
from numbers import Real
from typing import Any, Callable

from app.utils.operational_errors import BOUNDARY_ERRORS, RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)

# 多语言精排，int8 量化约 0.57GB；在 50 条中文评测上 recall@1 优于 base。
DEFAULT_RERANK_MODEL = "BAAI/bge-reranker-v2-m3-int8"
RerankerFn = Callable[[str, list[str]], list[float]]

_MODEL_LOAD_WAIT = 5.0
_SCORE_WAIT = 15.0
_lock = threading.Lock()
_singleton: CrossEncoderReranker | None = None
_load_attempted = False


def _env_truthy(name: str) -> bool:
    return (os.environ.get(name) or "").strip().lower() in {"1", "true", "yes", "on"}


def rerank_enabled() -> bool:
    """显式开关，或直接给了模型名时启用。"""
    return _env_truthy("FHD_RERANK_ENABLED") or bool(
        (os.environ.get("FHD_RERANK_MODEL") or "").strip()
    )


def auto_rerank_allowed() -> bool:
    """hash 降级时是否自动精排；需显式 ``FHD_RERANK_AUTO=1``，避免静默下载模型。"""
    return _env_truthy("FHD_RERANK_AUTO")


class CrossEncoderReranker:
    """懒加载 cross-encoder（fastembed 优先、sentence-transformers 回退）。"""

    def __init__(self, model_name: str) -> None:
        self._model_name = model_name
        self._model: Any | None = None
        self._backend = ""
        self._model_lock = threading.Lock()
        self._score_slots = threading.BoundedSemaphore(4)
        self._load_deadline = 0.0
        self._loading: Future[tuple[str, Any]] | None = None

    def _load_model(self) -> tuple[str, Any]:
        try:
            from fastembed.rerank.cross_encoder import TextCrossEncoder

            return "fastembed", TextCrossEncoder(model_name=self._model_name)
        except RECOVERABLE_ERRORS:
            logger.debug("fastembed rerank 不可用，尝试 sentence-transformers")
        try:
            from sentence_transformers import CrossEncoder

            return "sentence-transformers", CrossEncoder(self._model_name)
        except RECOVERABLE_ERRORS:
            logger.warning("rerank 模型不可用：%s", self._model_name, exc_info=True)
            return "", None

    def _initialize(self, pending: Future[tuple[str, Any]]) -> None:
        # Relay unexpected constructor failures to the original scoring boundary.
        try:
            pending.set_result(self._load_model())
        except BOUNDARY_ERRORS as exc:
            pending.set_exception(exc)

    def _model_or_none(self) -> Any | None:
        with self._model_lock:
            if self._model is not None:
                return self._model
            pending = self._loading
            if pending is None:
                pending = Future()
                self._load_deadline = time.monotonic() + _MODEL_LOAD_WAIT
                try:
                    threading.Thread(
                        target=self._initialize, args=(pending,), name="rag-reranker-load", daemon=True
                    ).start()
                except RuntimeError:
                    logger.warning("精排模型加载线程启动失败", exc_info=True)
                    return None
                self._loading = pending
            remaining = self._load_deadline - time.monotonic()

        # Only the model is shared. Never queue query text for later inference.
        done, _ = wait([pending], timeout=max(0.0, remaining))
        if not done:
            return None
        with self._model_lock:
            if self._loading is pending:
                self._loading = None
                self._backend, self._model = pending.result()
                return self._model
            return pending.result()[1]

    @property
    def unit_score_contract(self) -> dict[str, str] | None:
        """Require an operator-validated backend:model pair, never infer a scale from one batch.

        FHD_RERANK_UNIT_MODEL names the exact deployed text model whose native scores are
        known to increase with relevance in [0, 1]. A backend switch invalidates the
        declaration. Keep local model paths private and do not claim probabilities.
        """
        identity = f"{self._backend}:{self._model_name}"
        if not self._backend or os.environ.get("FHD_RERANK_UNIT_MODEL", "").strip() != identity:
            return None
        return {
            "backend": self._backend,
            "model_sha256": hashlib.sha256(self._model_name.encode()).hexdigest(),
            "scale": "unit_interval",
        }

    def score(self, query: str, passages: list[str]) -> list[float]:
        if not passages:
            return []
        model = self._model_or_none()
        if model is None or not self._score_slots.acquire(blocking=False):
            return []

        # No backlog of expired queries. A timed-out native call still owns
        # its slot until it exits and cannot publish into another request.
        pending: Future[list[float]] = Future()

        def run() -> None:
            try:
                try:
                    scores = self._predict(model, query, passages)
                finally:
                    self._score_slots.release()
            except BOUNDARY_ERRORS as exc:
                pending.set_exception(exc)
            else:
                pending.set_result(scores)

        try:
            threading.Thread(target=run, name="rag-reranker-score", daemon=True).start()
        except RuntimeError:
            self._score_slots.release()
            logger.warning("精排线程启动失败", exc_info=True)
            return []
        done, _ = wait([pending], timeout=_SCORE_WAIT)
        return pending.result() if done else []

    def _predict(self, model: Any, query: str, passages: list[str]) -> list[float]:
        try:
            if self._backend == "fastembed":
                raw = list(model.rerank(query, passages))
            else:
                raw = list(model.predict([(query, text) for text in passages]))
            if any(isinstance(value, bool) or not isinstance(value, Real) for value in raw):
                return []
            try:
                return [float(value) for value in raw]
            except OverflowError:
                return []
        except RECOVERABLE_ERRORS:
            logger.warning("rerank 打分失败，回退词法重排", exc_info=True)
            return []


def get_default_reranker(*, auto: bool = False) -> CrossEncoderReranker | None:
    """返回启用的 reranker 单例；未启用或依赖缺失时返回 None。

    ``auto=True`` 用于 hash 降级时的自动精排：跳过显式开关，但仍要求依赖存在。
    """
    global _singleton, _load_attempted
    if not auto and not rerank_enabled():
        return None
    with _lock:
        if _singleton is not None:
            return _singleton
        if _load_attempted:
            return None
        _load_attempted = True
        model_name = (os.environ.get("FHD_RERANK_MODEL") or "").strip() or DEFAULT_RERANK_MODEL
        # Discovery must not import ML runtimes under the singleton lock.
        # The actual imports share the same deadline as model construction.
        if not any(
            importlib.util.find_spec(name) is not None
            for name in ("fastembed", "sentence_transformers")
        ):
            logger.warning("无可用 rerank 依赖，回退词法重排")
            return None
        _singleton = CrossEncoderReranker(model_name)
        return _singleton


def reset_reranker_for_tests() -> None:
    global _singleton, _load_attempted
    with _lock:
        _singleton = None
        _load_attempted = False
