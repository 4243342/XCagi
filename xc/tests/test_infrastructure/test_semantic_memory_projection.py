from __future__ import annotations

import json
import math
from unittest.mock import MagicMock

import pytest

from app.infrastructure.memory.semantic_projection import query_semantic_projection
from app.infrastructure.persistence.user_memory_vector_store import SQLiteUserMemoryVectorStore


def test_semantic_projection_migrates_scoped_legacy_rows_and_reuses_cache(tmp_path, monkeypatch):
    store = SQLiteUserMemoryVectorStore(str(tmp_path / "legacy.sqlite"))
    for owner in ("owner1", "owner2"):
        store.create_or_update_index(owner, owner)
        store.upsert_chunks(
            owner,
            [
                {
                    "chunk_id": owner + "-a",
                    "content": owner + " original",
                    "embedding": [1.0] + [0.0] * 255,
                    "metadata": {"source_owner_id": owner, "source_memory_id": owner},
                }
            ],
        )
    embedder = MagicMock()
    embedder.mode = "fastembed"
    embedder.embedding_fingerprint = "model-A"
    embedder.dim.return_value = 3
    embedder.embed_query.return_value = [1.0, 0.0, 0.0]
    embedder.embed_texts.return_value = [[1.0, 0.0, 0.0]]
    monkeypatch.setattr(
        "app.infrastructure.memory.semantic_projection.get_default_embedding_service",
        lambda: embedder,
    )

    def query():
        return query_semantic_projection(
            store, "owner1", "query", cutoff=0, governed_only=True, limit=10, top_k=2
        )

    assert [row["chunk_id"] for row in query()] == ["owner1-a"]
    assert [row["chunk_id"] for row in query()] == ["owner1-a"]
    embedder.embed_texts.assert_called_once_with(["owner1 original"])
    embedder.embedding_fingerprint = "model-B"
    assert query()
    assert embedder.embed_texts.call_count == 2
    assert store.delete_source(index_id="owner1", source_memory_id="owner1") == 1
    assert query() == []
    assert store.semantic_snapshot("owner1", "model-A", 0, True, 10) == []


def test_semantic_projection_fails_closed_on_incompatible_dimensions(tmp_path, monkeypatch):
    store = SQLiteUserMemoryVectorStore(str(tmp_path / "legacy.sqlite"))
    embedder = MagicMock()
    embedder.mode = "fastembed"
    embedder.dim.return_value = 3
    embedder.embed_query.return_value = [1.0, 0.0]
    monkeypatch.setattr(
        "app.infrastructure.memory.semantic_projection.get_default_embedding_service",
        lambda: embedder,
    )
    assert (
        query_semantic_projection(
            store, "owner1", "query", cutoff=0, governed_only=True, limit=10, top_k=2
        )
        is None
    )


@pytest.mark.parametrize(
    "query_vector, document_vector, expected",
    [
        ([1.0, 0.0], [1.0, 0.0], 1.0),
        ([1.0, 0.0], [1e-200, 0.0], 1.0),
        ([1e-200, 0.0], [1e-200, 0.0], 1.0),
        ([1e308, 0.0], [1e308, 0.0], 1.0),
        ([1.0, 0.0], [1e308, 0.0], 1.0),
        ([5e-324, 0.0], [-5e-324, 0.0], -1.0),
        ([1e308, 0.0], [0.0, 1e-200], 0.0),
        ([1e308, 1e308], [1e-200, 1e-200], 1.0),
        ([1.0, 1.0], [1.0, -1.0], 0.0),
    ],
)
def test_semantic_projection_extreme_vectors_survive_cache_restart(
    tmp_path, monkeypatch, query_vector, document_vector, expected
):
    path = str(tmp_path / "extreme.sqlite")
    store = SQLiteUserMemoryVectorStore(path)
    store.create_or_update_index("owner", "owner")
    store.upsert_chunks(
        "owner",
        [
            {
                "chunk_id": "a",
                "content": "original",
                "embedding": [1.0] + [0.0] * 255,
                "metadata": {"source_owner_id": "owner", "source_memory_id": "owner"},
            }
        ],
    )
    embedder = MagicMock()
    embedder.mode = "fastembed"
    embedder.embedding_fingerprint = "extreme"
    embedder.dim.return_value = 2
    embedder.embed_query.return_value = query_vector
    embedder.embed_texts.return_value = [document_vector]
    monkeypatch.setattr(
        "app.infrastructure.memory.semantic_projection.get_default_embedding_service",
        lambda: embedder,
    )
    for _ in range(2):
        hits = query_semantic_projection(
            SQLiteUserMemoryVectorStore(path),
            "owner",
            "query",
            cutoff=0,
            governed_only=True,
            limit=10,
            top_k=2,
        )
        assert hits is not None and len(hits) == 1
        assert math.isfinite(hits[0]["score"])
        assert hits[0]["score"] == pytest.approx(expected)
        json.dumps(hits, allow_nan=False)
    embedder.embed_texts.assert_called_once_with(["original"])


def test_semantic_projection_unrepresentable_query_falls_back(tmp_path, monkeypatch):
    store = SQLiteUserMemoryVectorStore(str(tmp_path / "overflow.sqlite"))
    embedder = MagicMock()
    embedder.mode = "local"
    embedder.dim.return_value = 2
    embedder.embed_query.return_value = [10**400, 0]
    monkeypatch.setattr(
        "app.infrastructure.memory.semantic_projection.get_default_embedding_service",
        lambda: embedder,
    )
    assert (
        query_semantic_projection(
            store, "owner", "query", cutoff=0, governed_only=True, limit=10, top_k=2
        )
        is None
    )
    embedder.embed_texts.assert_not_called()
