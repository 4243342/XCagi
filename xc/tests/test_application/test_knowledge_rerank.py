"""知识库语义能力与精排的单元测试。"""

from __future__ import annotations

import pytest

from app.application.dataset_rag.retrieval_policy import (
    _rerank_chunks,
    _semantic_rerank_chunks,
)
from app.application.dataset_rag.vector_index import _semantic_embedding_available
from app.infrastructure.llm.embedding_service import EmbeddingService
from app.infrastructure.rag import RetrievedChunk


def _chunk(text: str, score: float) -> RetrievedChunk:
    return RetrievedChunk(text=text, score=score, source="doc", chunk_index=0)


def _semantic_mode(monkeypatch, mode: str) -> None:
    service = EmbeddingService(mode=mode)
    monkeypatch.setattr(
        "app.infrastructure.llm.embedding_service.get_default_embedding_service",
        lambda: service,
    )


def test_hash_mode_is_not_reported_as_semantic(monkeypatch):
    _semantic_mode(monkeypatch, "hash")
    assert _semantic_embedding_available(0) is False
    # 旧数据里的向量计数不能把 hash 洗成语义
    assert _semantic_embedding_available(12) is False


@pytest.mark.parametrize("mode", ["fastembed", "local", "remote"])
def test_semantic_modes_are_reported(monkeypatch, mode):
    _semantic_mode(monkeypatch, mode)
    assert _semantic_embedding_available(0) is True


def test_semantic_rerank_uses_model_scores(monkeypatch):
    class FakeReranker:
        def score(self, query: str, passages: list[str]) -> list[float]:
            return [0.1, 0.9]

    monkeypatch.setattr(
        "app.infrastructure.rag.reranker.get_default_reranker", lambda: FakeReranker()
    )
    chunks = [_chunk("退货", 0.9), _chunk("退款七天内可申请", 0.2)]
    top = _semantic_rerank_chunks("退款多久到账", chunks, top_k=1)
    assert top is not None
    assert top[0].text == "退款七天内可申请"
    assert top[0].score == pytest.approx(0.9)
    assert top[0].source.endswith("+rerank")


def test_semantic_rerank_falls_back_when_disabled(monkeypatch):
    monkeypatch.setattr("app.infrastructure.rag.reranker.get_default_reranker", lambda: None)
    chunks = [_chunk("a", 0.5)]
    assert _semantic_rerank_chunks("a", chunks, top_k=1) is None


def test_semantic_rerank_rejects_partial_scores(monkeypatch):
    class BadReranker:
        def score(self, query: str, passages: list[str]) -> list[float]:
            return [0.5]

    monkeypatch.setattr(
        "app.infrastructure.rag.reranker.get_default_reranker", lambda: BadReranker()
    )
    chunks = [_chunk("a", 0.5), _chunk("b", 0.4)]
    assert _semantic_rerank_chunks("q", chunks, top_k=1) is None


@pytest.mark.parametrize(
    "bad",
    [float("nan"), float("inf"), -float("inf"), True, "0.95", None, 10**400],
    ids=["nan", "posinf", "neginf", "bool", "text", "none", "overflow"],
)
@pytest.mark.parametrize("position", [0, 1])
def test_semantic_rerank_rejects_invalid_batch(monkeypatch, bad, position):
    class BadReranker:
        def score(self, query, passages):
            scores = [0.9, 0.8]
            scores[position] = bad
            return scores

    monkeypatch.setattr(
        "app.infrastructure.rag.reranker.get_default_reranker", lambda: BadReranker()
    )
    chunks = [_chunk("a", 0.5), _chunk("b", 0.4)]
    assert _semantic_rerank_chunks("q", chunks, top_k=2) is None


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -float("inf")])
def test_semantic_rerank_rejects_nonfinite_backend_scores(monkeypatch, bad):
    from app.infrastructure.rag import reranker

    class Backend:
        def rerank(self, query, passages):
            return [0.9, bad]

    engine = reranker.CrossEncoderReranker("test")
    engine._backend = "fastembed"
    engine._model = Backend()
    monkeypatch.setattr(reranker, "get_default_reranker", lambda: engine)
    assert _semantic_rerank_chunks("q", [_chunk("a", 0.5), _chunk("b", 0.4)], top_k=1) is None


@pytest.mark.parametrize("backend", ["fastembed", "sentence-transformers"])
@pytest.mark.parametrize("negative", [False, True])
@pytest.mark.parametrize("fraction", [False, True])
def test_semantic_rerank_falls_back_on_backend_score_conversion_overflow(
    monkeypatch, backend, negative, fraction
):
    from fractions import Fraction

    from app.infrastructure.rag import reranker

    bad = (-1 if negative else 1) * 10**400
    value = Fraction(bad) if fraction else bad

    class Backend:
        def rerank(self, query, passages):
            return [0.9, value]

        def predict(self, pairs):
            return [0.9, value]

    engine = reranker.CrossEncoderReranker("test")
    engine._backend = backend
    engine._model = Backend()
    monkeypatch.setattr(reranker, "get_default_reranker", lambda: engine)
    chunks = [_chunk("a", 0.5), _chunk("b", 0.4)]
    assert engine.score("q", ["a", "b"]) == []
    assert _semantic_rerank_chunks("q", chunks, top_k=1) is None


@pytest.mark.parametrize("backend", ["fastembed", "sentence-transformers"])
@pytest.mark.parametrize("error", [OverflowError, TypeError])
def test_semantic_rerank_preserves_backend_programming_errors(monkeypatch, backend, error):
    from app.infrastructure.rag import reranker

    class Backend:
        def rerank(self, query, passages):
            raise error("backend failure")

        def predict(self, pairs):
            raise error("backend failure")

    engine = reranker.CrossEncoderReranker("test")
    engine._backend = backend
    engine._model = Backend()
    monkeypatch.setattr(reranker, "get_default_reranker", lambda: engine)
    with pytest.raises(error, match="backend failure"):
        _semantic_rerank_chunks("q", [_chunk("a", 0.5)], top_k=1)


def test_semantic_rerank_preserves_finite_raw_logits(monkeypatch):
    class RawReranker:
        def score(self, query, passages):
            return [-2, 3.5]

    monkeypatch.setattr(
        "app.infrastructure.rag.reranker.get_default_reranker", lambda: RawReranker()
    )
    chunks = [_chunk("a", 0.5), _chunk("b", 0.4)]
    top = _semantic_rerank_chunks("q", chunks, top_k=2)
    assert top is not None
    assert [chunk.score for chunk in top] == [3.5, -2.0]


def test_lexical_rerank_still_available():
    chunks = [_chunk("无关内容", 0.9), _chunk("退款政策说明", 0.1)]
    top = _rerank_chunks("退款政策", chunks, top_k=1)
    assert top[0].text == "退款政策说明"


def test_default_rerank_model_is_multilingual_int8():
    from app.infrastructure.rag import reranker

    assert reranker.DEFAULT_RERANK_MODEL == "BAAI/bge-reranker-v2-m3-int8"


def test_auto_rerank_requires_explicit_env(monkeypatch):
    from app.infrastructure.rag import reranker

    monkeypatch.delenv("FHD_RERANK_AUTO", raising=False)
    assert reranker.auto_rerank_allowed() is False
    monkeypatch.setenv("FHD_RERANK_AUTO", "1")
    assert reranker.auto_rerank_allowed() is True


def test_auto_rerank_bypasses_explicit_switch(monkeypatch):
    pytest.importorskip("fastembed")
    from app.infrastructure.rag import reranker

    monkeypatch.delenv("FHD_RERANK_ENABLED", raising=False)
    monkeypatch.delenv("FHD_RERANK_MODEL", raising=False)
    reranker.reset_reranker_for_tests()
    try:
        assert reranker.get_default_reranker() is None
        assert reranker.get_default_reranker(auto=True) is not None
    finally:
        reranker.reset_reranker_for_tests()


def test_semantic_rerank_passes_auto_flag(monkeypatch):
    seen: dict = {}

    class FakeReranker:
        def score(self, query: str, passages: list[str]) -> list[float]:
            return [1.0 for _ in passages]

    def fake_get(*, auto: bool = False):
        seen["auto"] = auto
        return FakeReranker()

    monkeypatch.setattr("app.infrastructure.rag.reranker.get_default_reranker", fake_get)
    top = _semantic_rerank_chunks("q", [_chunk("a", 0.1)], top_k=1, auto=True)
    assert top is not None and seen["auto"] is True

@pytest.mark.parametrize("backend", ["fastembed", "sentence-transformers"])
def test_cross_encoder_loads_once_under_concurrent_score(monkeypatch, backend):
    import sys
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace

    from app.infrastructure.rag.reranker import CrossEncoderReranker

    entered = threading.Event()
    release = threading.Event()
    second_load = threading.Event()
    second_started = threading.Event()
    calls = []

    class Model:
        def rerank(self, query, passages):
            return [0.75] * len(passages)

        def predict(self, pairs):
            return [0.75] * len(pairs)

    def construct(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            entered.set()
            assert release.wait(5)
        else:
            second_load.set()
        return Model()

    def unavailable(*args, **kwargs):
        raise ImportError("not installed")

    monkeypatch.setitem(
        sys.modules,
        "fastembed.rerank.cross_encoder",
        SimpleNamespace(TextCrossEncoder=construct if backend == "fastembed" else unavailable),
    )
    monkeypatch.setitem(
        sys.modules, "sentence_transformers", SimpleNamespace(CrossEncoder=construct)
    )
    engine = CrossEncoderReranker("test")

    def second():
        second_started.set()
        return engine.score("q", ["a"])

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(engine.score, "q", ["a"])
        try:
            assert entered.wait(5)
            other = pool.submit(second)
            assert second_started.wait(5)
            second_load.wait(0.25)
        finally:
            release.set()
        assert first.result(timeout=5) == other.result(timeout=5) == [0.75]
    assert len(calls) == 1
    assert engine._backend == backend
    assert engine.score("q", ["b"]) == [0.75]
    assert len(calls) == 1


def test_cross_encoder_retries_after_failed_initialization(monkeypatch):
    import sys
    from types import SimpleNamespace

    from app.infrastructure.rag.reranker import CrossEncoderReranker

    def unavailable(*args, **kwargs):
        raise ImportError("not installed")

    monkeypatch.setitem(
        sys.modules, "fastembed.rerank.cross_encoder", SimpleNamespace(TextCrossEncoder=unavailable)
    )
    monkeypatch.setitem(
        sys.modules, "sentence_transformers", SimpleNamespace(CrossEncoder=unavailable)
    )
    engine = CrossEncoderReranker("test")
    assert engine.score("q", ["a"]) == []
    monkeypatch.setitem(
        sys.modules,
        "fastembed.rerank.cross_encoder",
        SimpleNamespace(
            TextCrossEncoder=lambda **kw: SimpleNamespace(rerank=lambda q, p: [0.5])
        ),
    )
    assert engine.score("q", ["a"]) == [0.5]
    assert engine._backend == "fastembed"


@pytest.mark.parametrize("strict", [False, True])
def test_slow_model_load_releases_queries_then_reuses_the_same_model(monkeypatch, strict):
    import sys
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace

    from app.application.dataset_rag.retrieval_policy import RerankFloor
    from app.infrastructure.rag import reranker

    entered, release, loaded = threading.Event(), threading.Event(), threading.Event()
    loads, scored = [], []

    def score(query, passages):
        scored.append(query)
        return [0.8]

    def construct(**kwargs):
        loads.append(kwargs)
        entered.set()
        assert release.wait(5)
        loaded.set()
        return SimpleNamespace(rerank=score)

    monkeypatch.setitem(sys.modules, "fastembed.rerank.cross_encoder", SimpleNamespace(TextCrossEncoder=construct))
    monkeypatch.setattr(reranker, "_MODEL_LOAD_WAIT", 0.05)
    monkeypatch.setenv("FHD_RERANK_UNIT_MODEL", "fastembed:fixture")
    engine = reranker.CrossEncoderReranker("fixture")
    monkeypatch.setattr(reranker, "get_default_reranker", lambda: engine)
    floor = RerankFloor(0.7) if strict else None
    chunks = [_chunk("evidence", 0.4)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            first = pool.submit(_semantic_rerank_chunks, "old", chunks, top_k=1, floor=floor)
            assert entered.wait(2)
            second = pool.submit(engine.score, "other", ["text"])
            assert first.result(timeout=1) is None
            assert second.result(timeout=1) == []
            assert not floor or not floor.report
            assert len(loads) == 1
        finally:
            release.set()
    assert loaded.wait(2)
    assert engine._loading is not None
    engine._loading.result(timeout=2)
    assert engine.score("new", ["text"]) == [0.8]
    assert len(loads) == 1
    assert scored == ["new"]


def test_constructor_error_reaches_caller_and_next_load_can_recover(monkeypatch):
    from types import SimpleNamespace

    from app.infrastructure.rag.reranker import CrossEncoderReranker

    engine = CrossEncoderReranker("fixture")

    def invalid():
        raise TypeError("invalid constructor")

    monkeypatch.setattr(engine, "_load_model", invalid)
    assert engine.score("empty", []) == []
    with pytest.raises(TypeError, match="invalid constructor"):
        engine.score("q", ["a"])
    backend = SimpleNamespace(rerank=lambda q, p: [0.8])
    monkeypatch.setattr(engine, "_load_model", lambda: ("fastembed", backend))
    assert engine.score("again", ["a"]) == [0.8]


@pytest.mark.parametrize("backend", ["fastembed", "sentence-transformers"])
def test_stalled_inference_is_bounded_and_late_scores_cannot_fill_another_query(monkeypatch, backend):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from app.application.dataset_rag.retrieval_policy import RerankFloor
    from app.infrastructure.rag import reranker

    entered, release = threading.Event(), threading.Event()
    calls = []

    class Model:
        def rerank(self, query, passages):
            calls.append(query)
            if query == "slow":
                entered.set()
                assert release.wait(5)
                return [0.95]
            return [0.1]

        def predict(self, pairs):
            return self.rerank(pairs[0][0], [pairs[0][1]])

    engine = reranker.CrossEncoderReranker("fixture")
    engine._backend = backend
    engine._model = Model()
    engine._score_slots = threading.BoundedSemaphore(1)
    monkeypatch.setattr(reranker, "_SCORE_WAIT", 0.05)
    monkeypatch.setattr(reranker, "get_default_reranker", lambda: engine)
    monkeypatch.setenv("FHD_RERANK_UNIT_MODEL", f"{backend}:fixture")
    chunks = [_chunk("evidence", 0.4)]
    floor = RerankFloor(0.7)
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            first = pool.submit(_semantic_rerank_chunks, "slow", chunks, top_k=1, floor=floor)
            assert entered.wait(2)
            assert first.result(timeout=1) is None
            assert not floor.report
            assert engine.score("busy", ["other"]) == []
            assert calls == ["slow"]
        finally:
            release.set()
    assert engine._score_slots.acquire(timeout=2)
    engine._score_slots.release()
    assert not floor.report
    assert _semantic_rerank_chunks("new", chunks, top_k=1, floor=RerankFloor(0.7)) == []
    assert calls == ["slow", "new"]


def test_reranker_discovery_defers_optional_runtime_imports(monkeypatch):
    import builtins
    import importlib.util

    from app.infrastructure.rag import reranker

    original = builtins.__import__

    def checked_import(name, *args, **kwargs):
        assert name not in {"fastembed", "sentence_transformers"}
        return original(name, *args, **kwargs)

    reranker.reset_reranker_for_tests()
    try:
        with monkeypatch.context() as patch:
            patch.setattr(builtins, "__import__", checked_import)
            patch.setattr(importlib.util, "find_spec", lambda name: None)
            assert reranker.get_default_reranker(auto=True) is None
            reranker.reset_reranker_for_tests()
            patch.setattr(importlib.util, "find_spec", lambda name: object())
            assert reranker.get_default_reranker(auto=True) is not None
    finally:
        reranker.reset_reranker_for_tests()


@pytest.mark.parametrize("backend", ["fastembed", "sentence-transformers"])
@pytest.mark.parametrize("strict", [False, True])
def test_reranker_load_thread_start_failure_degrades_and_retries(monkeypatch, backend, strict):
    import threading
    from types import SimpleNamespace

    from app.application.dataset_rag.retrieval_policy import RerankFloor
    from app.infrastructure.rag import reranker

    engine = reranker.CrossEncoderReranker("fixture")
    loads, scored = [], []

    def score(query, passages):
        scored.append(query)
        return [0.8] * len(passages)

    model = SimpleNamespace(
        rerank=score, predict=lambda pairs: score(pairs[0][0], pairs)
    )

    def load():
        loads.append(1)
        return backend, model

    monkeypatch.setattr(engine, "_load_model", load)
    monkeypatch.setattr(reranker, "get_default_reranker", lambda: engine)
    monkeypatch.setenv("FHD_RERANK_UNIT_MODEL", f"{backend}:fixture")
    original_start = threading.Thread.start

    def fail_loader(thread):
        if thread.name == "rag-reranker-load":
            raise RuntimeError("can't start new thread")
        return original_start(thread)

    chunks = [_chunk("evidence", 0.4)]
    floor = RerankFloor(0.7) if strict else None
    with monkeypatch.context() as patch:
        patch.setattr(threading.Thread, "start", fail_loader)
        assert _semantic_rerank_chunks("old", chunks, top_k=1, floor=floor) is None
        assert engine.score("old", ["a"]) == []
    assert engine._loading is None and engine._model is None
    assert loads == scored == []
    assert not floor or not floor.report

    result = _semantic_rerank_chunks("new", chunks, top_k=1, floor=floor)
    assert result is not None and result[0].score == pytest.approx(0.8)
    assert loads == [1] and scored == ["new"]
    assert not floor or floor.report["rerank_filter"]["backend"] == backend


def test_reranker_constructor_runtime_error_is_not_hidden(monkeypatch):
    from app.infrastructure.rag.reranker import CrossEncoderReranker

    engine = CrossEncoderReranker("fixture")

    def invalid():
        raise RuntimeError("constructor failure")

    monkeypatch.setattr(engine, "_load_model", invalid)
    with pytest.raises(RuntimeError, match="constructor failure"):
        engine.score("q", ["a"])
    assert engine._loading is None
