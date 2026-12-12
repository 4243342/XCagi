"""Exercise governed recall before the final result limit on both ranking paths."""

from unittest.mock import Mock

import pytest

from app.application import ai_feature_isolation
from app.application import user_memory_vector_app_service as service
from app.application.user_memory import retrieve
from app.infrastructure.memory import semantic_projection


@pytest.mark.parametrize("space", ["semantic", "legacy_hash"])
@pytest.mark.parametrize(
    "prefix",
    ["personal-memory:v1:", "enterprise-memory:v1:", "global-preference:v1:"],
)
@pytest.mark.parametrize("top_k", [1, 3])
def test_governed_recall_filters_before_limit(monkeypatch, space, prefix, top_k):
    owner = prefix + "fixture"
    monkeypatch.setenv("XCAGI_USER_MEMORY_VECTOR_MAX_CHUNKS", "8")
    monkeypatch.setattr(ai_feature_isolation, "current_ai_feature_channel", lambda: None)
    monkeypatch.setattr(service, "_memory_safe", lambda content, metadata: (content, metadata))

    def hit(name, score, revision=1, source_owner=owner):
        return {
            "chunk_id": name,
            "content": name,
            "score": score,
            "metadata": {
                "source_memory_id": name,
                "source_revision": revision,
                "source_owner_id": source_owner,
            },
        }

    good = [hit(f"current-{i}", 0.8 - i * 0.1) for i in range(top_k)]
    ranked = [
        hit("revoked", 1.0),
        hit("stale", 0.99, revision=0),
        hit("other", 0.98, source_owner="other-owner"),
        *good,
    ]
    limits = []

    def candidates(limit):
        limits.append(limit)
        return ranked[:limit]

    def semantic_query(*args, **kwargs):
        return candidates(kwargs["top_k"]) if space == "semantic" else None

    monkeypatch.setattr(semantic_projection, "query_semantic_projection", semantic_query)
    store = Mock()
    store.query.side_effect = lambda **kwargs: candidates(kwargs["top_k"])
    # Use a controlled authority fixture: the production authority validator is
    # independently tested in the MemoryV2 suite.
    monkeypatch.setattr(
        retrieve,
        "filter_recalled_memories",
        lambda user_id, rows: [
            row
            for row in rows
            if row in good and row["metadata"]["source_owner_id"] == user_id
        ],
    )
    monkeypatch.setattr(retrieve, "relation_recall_hits", lambda *args: [])
    fallback = Mock(return_value=[])
    monkeypatch.setattr(retrieve, "recall_authoritative_memories", fallback)
    rag = service.UserMemoryRagApplicationService(vector_store=store, embedder=Mock())
    rag._use_semantic_projection = True

    result = rag.query(owner, "synonym", top_k=top_k, min_score=0.5)
    assert result["embedding_space"] == space
    assert result["hits"] == good
    assert limits == [8]
    fallback.assert_not_called()

    # Keep the original floor and fallback behavior.
    assert rag.query(owner, "synonym", top_k=top_k, min_score=0.95)["hits"] == []
    fallback.assert_called_once()


@pytest.mark.parametrize("space", ["semantic", "legacy_hash"])
@pytest.mark.parametrize("database", ["sqlite", "postgres"])
def test_partial_recall_fills_only_authorized_exact_identifier(
    tmp_path, monkeypatch, database, space
):
    _check_recall_window(tmp_path, monkeypatch, database, space, "exact")


@pytest.mark.parametrize("space", ["semantic", "legacy_hash"])
@pytest.mark.parametrize("database", ["sqlite", "postgres"])
@pytest.mark.parametrize("scenario", ["empty", "untagged_index", "filtered_index"])
def test_chat_evidence_respects_authority_channel(tmp_path, monkeypatch, database, space, scenario):
    _check_recall_window(tmp_path, monkeypatch, database, space, scenario)


def _check_recall_window(tmp_path, monkeypatch, database, space, scenario):
    import os
    from uuid import uuid4

    from app.domain.shared_services import user_memory_service as authority
    from app.domain.user_memory.records import UserMemory
    from app.infrastructure.persistence.user_memory_vector_store import (
        PgUserMemoryVectorStore,
        SQLiteUserMemoryVectorStore,
    )

    owner = "personal-memory:v1:" + uuid4().hex
    if database == "postgres":
        url = os.getenv("XCAGI_TEST_POSTGRES_URL")
        if not url:
            pytest.skip("XCAGI_TEST_POSTGRES_URL required for pgvector integration")
        store = PgUserMemoryVectorStore(url)
    else:
        store = SQLiteUserMemoryVectorStore(str(tmp_path / "vectors.sqlite"))
    monkeypatch.setenv("XCAGI_USER_MEMORY_VECTOR_MAX_CHUNKS", "8")
    monkeypatch.setenv("XCAGI_USER_MEMORY_JSON_PATH", str(tmp_path / "authority.json"))
    monkeypatch.setattr(authority.UserMemoryStore, "_instance", None)
    monkeypatch.setattr(authority.UserMemoryService, "_instance", None)
    monkeypatch.setattr(authority, "_user_memory_service", None)

    def fact(mid, text, **extra):
        return {"memory_id": mid, "value": text, "revision": 1, "status": "active",
                "eligible_for_planner": True, "source_policy": "trusted", **extra}

    rows = [
        fact("other", "general workflow"),
        fact("exact", "Use INV-7392."),
        fact("prefix", "Use INV-73920"),
        fact("private", "INV-7392", ai_feature_channel="business_docking"),
        fact("erp", "INV-7392", source="erp_authority"),
        fact("deleted", "INV-7392", status="revoked"),
        fact("projection-channel", "INV-7392"),
        fact("also", "INV-7392"),
        fact("unused", "ordinary"),
        fact("extra", "INV-7392"),
        fact("outside-budget", "INV-7392"),
    ]
    if scenario != "exact":
        rows = [
            fact("dock", "general workflow dock-only", ai_feature_channel="business_docking"),
            fact("chat", "general workflow chat-only", metadata={"ai_feature_channel": "smart_chat"}),
            fact("legacy", "general workflow legacy"),
        ]
    memory = UserMemory(user_id=owner, memory_v2_records=rows)
    authority.UserMemoryStore().save_memory(owner, memory)
    other = [1.0] + [0.0] * 255
    orthogonal = [0.0, 1.0] + [0.0] * 254

    class Embeddings:
        mode = "local"
        embedding_fingerprint = "test:1897"

        def dim(self):
            return 256

        def embed_query(self, text):
            return other

        def embed_texts(self, texts):
            return [other if "general" in t else orthogonal for t in texts]

    embedder = Embeddings()
    monkeypatch.setattr(semantic_projection, "get_default_embedding_service", lambda: embedder)
    store.create_or_update_index(owner, owner)

    def chunk(mid, text, vector, **metadata):
        return {
            "chunk_id": mid, "content": text, "embedding": vector,
            "metadata": {"source_memory_id": mid, "source_owner_id": owner, "source_revision": 1,
                         "source": "memory_v2", **metadata},
        }

    try:
        if scenario != "exact":
            if scenario != "empty":
                tag = {"ai_feature_channel": "business_docking"} if scenario == "filtered_index" else {}
                store.upsert_chunks(owner, [chunk("dock", rows[0]["value"], other, **tag)])
            rag = service.UserMemoryRagApplicationService(
                vector_store=store, embedder=None if space == "semantic" else embedder
            )
            with ai_feature_isolation.ai_feature_channel("smart_chat"):
                result = rag.query(owner, "general workflow", top_k=3, min_score=0)
                ids = {h["metadata"]["source_memory_id"] for h in result["hits"]}
                assert ids == {"chat", "legacy"}
                from app.application.ai_chat import chat_evidence, conversation_history

                monkeypatch.setenv("XCAGI_MEMORY_RAG_MIN_SCORE", "0")
                monkeypatch.setattr(service, "get_user_memory_rag_app_service", lambda: rag)
                monkeypatch.setattr(conversation_history, "authorized_memory_context", lambda *_: (owner, None))
                monkeypatch.setattr(chat_evidence, "_prepare_history", lambda *_: {})
                evidence = chat_evidence.prepare_chat_evidence(
                    Mock(), {"local_user_id": 7, "session_id": "fixture"}, "general workflow"
                )["chat_memory_evidence"]
                assert "chat-only" in evidence and "dock-only" not in evidence
            with ai_feature_isolation.ai_feature_channel("business_docking"):
                hits = rag.query(owner, "general workflow", top_k=3, min_score=0)["hits"]
                ids = {h["metadata"]["source_memory_id"] for h in hits}
                assert "dock" in ids and "chat" not in ids
            return
        store.upsert_chunks(owner, [chunk("other", "general workflow", other),
                                   chunk("exact", "Use INV-7392.", orthogonal),
                                   chunk("projection-channel", "INV-7392", orthogonal,
                                         ai_feature_channel="business_docking")])
        rag = service.UserMemoryRagApplicationService(
            vector_store=store, embedder=None if space == "semantic" else embedder
        )
        with ai_feature_isolation.ai_feature_channel("smart_chat"):
            result = rag.query(owner, "请查 INV-7392", top_k=3, min_score=0.5)
            assert result["embedding_space"] == space
            ids = [h["metadata"]["source_memory_id"] for h in result["hits"]]
            assert ids == ["other", "exact", "also"]
            assert all(
                h["metadata"]["retrieval_mode"] == "lexical_exact" for h in result["hits"][1:]
            )
            full = rag.query(owner, "INV-7392", top_k=1, min_score=0.5)["hits"]
            assert [h["metadata"]["source_memory_id"] for h in full] == ["other"]
            if database == "sqlite" and space == "legacy_hash":
                from app.application.ai_chat import chat_evidence, conversation_history

                monkeypatch.setenv("XCAGI_MEMORY_RAG_MIN_SCORE", "0.5")
                monkeypatch.setattr(service, "get_user_memory_rag_app_service", lambda: rag)
                monkeypatch.setattr(
                    conversation_history, "authorized_memory_context", lambda *_: (owner, None)
                )
                monkeypatch.setattr(chat_evidence, "_prepare_history", lambda *_: {})
                evidence = chat_evidence.prepare_chat_evidence(
                    Mock(), {"local_user_id": 7, "session_id": "fixture"}, "请查 INV-7392"
                )
                recalled = evidence["chat_memory_evidence"].split("【长期记忆】")[1]
                assert "2. 记忆：Use INV-7392." in recalled
            assert len(rag.query(owner, "general", top_k=3, min_score=0.5)["hits"]) == 1
            more = rag.query(owner, "INV-7392", top_k=15, min_score=0.5)["hits"]
            assert "outside-budget" not in {h["metadata"]["source_memory_id"] for h in more}
    finally:
        store.delete_index(owner)


def test_exact_candidates_recheck_revision_and_deduplicate(monkeypatch):
    owner = "personal-memory:v1:fixture"
    rows = [
        {"memory_id": name, "revision": 1, "value": "REF-42", "status": "active",
         "source_policy": "trusted", "eligible_for_planner": True}
        for name in ("direct", "overwritten", "new")
    ]
    authority = Mock()
    authority.list_memories.side_effect = [rows, [rows[0], {**rows[1], "revision": 2}, rows[2]]]
    monkeypatch.setattr(
        "app.domain.shared_services.user_memory_service.get_user_memory_service", lambda: authority
    )
    direct = {"metadata": {"source_memory_id": "direct", "source_owner_id": owner,
                           "source_revision": 1}, "score": 0.8}
    result = retrieve.fill_governed_hits(
        owner, "REF-42", [direct], limit=3, min_score=0.5, channel=None,
        lexical_budget=3, excluded=set(), identifiers={"ref-42"},
    )
    assert [hit["metadata"]["source_memory_id"] for hit in result] == ["direct", "new"]
    assert authority.list_memories.call_count == 2


def test_rebuilt_projection_uses_record_channel_instead_of_indexing_context(monkeypatch):
    from app.application.user_memory import projections
    from app.infrastructure.memory import mem0_backend

    vector, replica = Mock(), Mock()
    monkeypatch.setattr(service, "get_user_memory_vector_ingest_app_service", lambda: vector)
    monkeypatch.setattr(mem0_backend, "get_long_term_memory", lambda: replica)
    record = {
        "memory_id": "doc", "revision": 1, "status": "active", "eligible_for_planner": True,
        "source_policy": "trusted", "value": {"statement": "synthetic", "channel": "business_docking"},
    }
    owner = "personal-memory:v1:fixture"
    with ai_feature_isolation.ai_feature_channel("smart_chat"):
        projections._write_current_projection(owner, "doc", record)
        record.update(revision=2, value={"statement": "corrected", "channel": "smart_chat"})
        projections._write_current_projection(owner, "doc", record)
        record.update(revision=3, value="legacy")
        projections._write_current_projection(owner, "doc", record)
    for backend in (vector, replica):
        metadata = [call.kwargs["metadata"] for call in backend.upsert_governed.call_args_list]
        assert [row.get("ai_feature_channel") for row in metadata] == [
            "business_docking", "smart_chat", None,
        ]
        assert [row["source_revision"] for row in metadata] == [1, 2, 3]
