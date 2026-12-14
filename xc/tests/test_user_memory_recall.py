"""Compatibility memory APIs share the scoped, confirmed MemoryV2 authority."""

import json

import pytest

from app.application.agent_task_context import scoped_personal_memory_id
from app.application.user_memory.retrieve import build_memory_context, search
from app.application.user_memory.write import normalize_memory_text, remember


@pytest.fixture
def authority(monkeypatch, tmp_path):
    from app.domain.shared_services import user_memory_service as module

    monkeypatch.setenv("XCAGI_USER_MEMORY_JSON_PATH", str(tmp_path / "memory.json"))
    monkeypatch.setenv("XCAGI_LONG_TERM_MEMORY_BACKEND", "legacy")
    monkeypatch.setenv("USER_MEMORY_VECTOR_DB_PATH", str(tmp_path / "vectors.sqlite"))
    module.reset_user_memory_service()
    service = module.get_user_memory_service()
    yield service, tmp_path / "memory.json"
    module.reset_user_memory_service()


def owner(tenant="2"):
    return scoped_personal_memory_id({"actor_id": "7", "tenant_id": tenant, "mod_id": "crm"})


def test_legacy_facade_proposes_pending_and_deduplicates(authority):
    service, path = authority
    first = remember("客户偏好蓝色包装", scope="user", owner_id=owner())
    second = remember("客户偏好蓝色包装", scope="user", owner_id=owner())
    assert first["created"] and second["merged"]
    assert first["id"] == second["id"]
    assert search("蓝色", scope="user", owner_id=owner()) == []
    service.confirm_memory_candidate(owner(), first["id"])
    assert "蓝色" in search("蓝色", scope="user", owner_id=owner())[0]["text"]
    persisted = json.loads(path.read_text())
    assert persisted[owner()]["recall_facts"] == []
    assert persisted[owner()]["memory_v2_records"][0]["status"] == "active"


def test_compat_recall_obeys_correction_and_revocation(authority):
    service, _ = authority
    created = remember("客户偏好蓝色包装", scope="user", owner_id=owner())
    service.confirm_memory_candidate(owner(), created["id"])
    service.correct_memory(owner(), created["id"], value={"statement": "客户偏好绿色包装"})
    assert "绿色" in build_memory_context("客户包装", scope="user", owner_id=owner())
    assert "蓝色" not in build_memory_context("客户包装", scope="user", owner_id=owner())
    service.delete_memory(owner(), created["id"])
    assert build_memory_context("客户包装", scope="user", owner_id=owner()) == ""
    assert service.list_memories(owner())[0]["history"]


def test_compat_recall_rejects_foreign_store_even_for_confirmed_records(authority):
    from types import SimpleNamespace
    from unittest.mock import Mock

    service, _ = authority
    created = remember("客户偏好蓝色包装", scope="user", owner_id=owner())
    assert service.confirm_memory_candidate(owner(), created["id"])["success"]
    stale = service._store.get_memory(owner())
    foreign = SimpleNamespace(get_memory=Mock(return_value=stale))

    assert search("蓝色", scope="user", owner_id=owner(), store=service._store)
    assert search("蓝色", scope="user", owner_id=owner(), store=foreign) == []
    assert service.delete_memory(owner(), created["id"])["success"]
    assert build_memory_context("蓝色", scope="user", owner_id=owner(), store=foreign) == ""
    foreign.get_memory.assert_not_called()
    assert search("蓝色", scope="user", owner_id=owner()) == []


def test_first_legacy_save_cannot_inject_governed_records(authority, monkeypatch):
    from app.utils import user_memory as legacy

    service, path = authority
    source = remember("客户偏好蓝色包装", scope="user", owner_id=owner())
    assert service.confirm_memory_candidate(owner(), source["id"])["success"]
    records = service.list_memories(owner())
    other = owner("3")
    monkeypatch.setattr(legacy.UserMemoryStore, "_instance", None)
    store = legacy.UserMemoryStore()
    snapshot = legacy.UserMemory(other, {"theme": {"value": "blue"}})
    snapshot.memory_v2_records = records
    snapshot.recall_facts = [{"id": "untrusted", "text": "旧企业秘密"}]
    store.save_memory(other, snapshot)

    persisted = json.loads(path.read_text())
    assert persisted[other]["memory_v2_records"] == []
    assert persisted[other]["recall_facts"] == []
    assert service.get_preference(other, "theme") == "blue"
    assert service.list_memories(owner()) == records
    assert service.list_memories(other) == []
    assert search("蓝色", scope="user", owner_id=other) == []


def test_compat_recall_cannot_import_bare_actor_or_old_raw_facts(authority):
    service, _ = authority
    assert remember("旧企业秘密", scope="global", owner_id="7")["reason"] == "scoped_owner_required"
    raw = service._store.get_memory("7")
    raw.recall_facts = [{"id": "old", "text": "旧企业秘密", "scope": "global", "importance": 1}]
    service._store.save_memory("7", raw)
    assert search("秘密", scope="global", owner_id="7") == []
    assert search("秘密", scope="user", owner_id=owner()) == []
    assert service._store.get_memory("7").recall_facts


def test_compat_recall_isolates_tenant_and_respects_budget(authority):
    service, _ = authority
    row = remember("客户喜欢蓝色包装", scope="user", owner_id=owner())
    service.confirm_memory_candidate(owner(), row["id"])
    assert search("蓝色", scope="user", owner_id=owner("3")) == []
    text = build_memory_context("蓝色包装", scope="user", owner_id=owner(), max_chars=10)
    assert text and len(text) <= 10


@pytest.mark.parametrize(
    ("raw", "expected"), [("  你好   世界  ", "你好 世界"), ("我喜欢喝咖啡呢。", "我喜欢喝咖啡")]
)
def test_normalization_compatibility(raw, expected):
    assert normalize_memory_text(raw) == expected


def test_legacy_and_memory_v2_share_configured_snapshot_and_lock(authority, monkeypatch):
    from app.domain.shared_services import user_memory_service as canonical
    from app.utils import user_memory as legacy

    service, path = authority
    monkeypatch.setattr(legacy.UserMemoryStore, "_instance", None)
    monkeypatch.setattr(legacy.UserMemoryService, "_instance", None)
    monkeypatch.setattr(legacy, "JSON_MEMORY_PATH", str(path.parent / "old-default.json"))
    legacy_service = legacy.UserMemoryService()
    record = remember("客户偏好蓝色包装", scope="user", owner_id=owner())
    assert service.confirm_memory_candidate(owner(), record["id"])["success"]
    legacy_service.add_preference(owner(), "theme", "blue")
    assert service.get_preference(owner(), "theme") == "blue"
    assert service.list_memories(owner())[0]["memory_id"] == record["id"]
    assert legacy_service._store._repository._lock_path == (
        canonical.UserMemoryStore()._repository._lock_path
    )
    assert not (path.parent / "old-default.json").exists()


def test_memory_directory_override_is_shared_when_explicit_path_is_absent(
    tmp_path, monkeypatch
):
    from app.domain.shared_services import user_memory_service as canonical
    from app.utils import user_memory as legacy

    monkeypatch.delenv("XCAGI_USER_MEMORY_JSON_PATH", raising=False)
    monkeypatch.setenv("XCAGI_USER_MEMORY_DIR", str(tmp_path))
    monkeypatch.setattr(canonical.UserMemoryStore, "_instance", None)
    monkeypatch.setattr(legacy.UserMemoryStore, "_instance", None)
    current = canonical.UserMemoryStore()
    compatible = legacy.UserMemoryStore()
    expected = tmp_path / "memory_store.json"
    assert current._repository._backend.path == expected
    assert compatible._repository._backend.path == expected
    assert current._repository._lock_path == compatible._repository._lock_path


def test_posix_memory_publication_syncs_parent_directory(authority, monkeypatch):
    import os
    import stat

    if os.name != "posix":
        pytest.skip("POSIX directory fsync")
    service, path = authority
    backend = service._store._repository._backend
    calls = []
    real_fsync = os.fsync

    def observe_sync(fd):
        calls.append(stat.S_ISDIR(os.fstat(fd).st_mode))
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", observe_sync)
    memory = service._store.get_memory(owner())
    calls.clear()
    with backend.lock():
        backend.write({owner(): memory})
    assert calls[-2:] == [False, True]
    assert json.loads(path.read_text())[owner()]["user_id"] == owner()


def test_below_floor_vector_uses_current_memory_authority(authority, tmp_path):
    from app.application.excel_vector_app_service import HashEmbedder
    from app.application.user_memory_vector_app_service import (
        UserMemoryRagApplicationService,
        UserMemoryVectorIngestApplicationService,
    )
    from app.infrastructure.persistence.user_memory_vector_store import SQLiteUserMemoryVectorStore

    service, _ = authority
    scoped_owner = owner()
    target = remember("交付代号青竹", scope="user", owner_id=scoped_owner)["id"]
    distractor = remember("海运木箱尺寸", scope="user", owner_id=scoped_owner)["id"]
    for source_id in (target, distractor):
        assert service.confirm_memory_candidate(scoped_owner, source_id)["success"]

    # A lagging SQLite projection contains only a different, still-current fact.
    store = SQLiteUserMemoryVectorStore(str(tmp_path / "lagging.sqlite"))
    embedder = HashEmbedder()
    ingest = UserMemoryVectorIngestApplicationService(store, embedder)
    record = next(
        item for item in service.list_memories(scoped_owner) if item["memory_id"] == distractor
    )
    assert ingest.upsert_governed(
        user_id=scoped_owner,
        source_memory_id=distractor,
        revision=record["revision"],
        text="海运木箱尺寸",
    )
    rag = UserMemoryRagApplicationService(store, embedder)
    query = "交付代号青竹"
    projected = rag.query(scoped_owner, query, top_k=1, min_score=0.0)["hits"]
    assert [item["metadata"]["source_memory_id"] for item in projected] == [distractor]
    assert projected[0]["score"] < 1.0
    custom = UserMemoryRagApplicationService(store, embedder, recall_validator=lambda rows: rows)
    assert custom.query(scoped_owner, query, top_k=1, min_score=1.0)["hits"] == []

    hits = rag.query(scoped_owner, query, top_k=1, min_score=1.0)["hits"]
    assert [item["metadata"]["source_memory_id"] for item in hits] == [target]
    assert hits[0]["metadata"]["source"] == "memory_v2"
    assert hits[0]["metadata"]["source_owner_id"] == scoped_owner
    assert query in rag.format_for_prompt(scoped_owner, query, hits)
    assert rag.query(owner("3"), query, top_k=1, min_score=1.0)["hits"] == []
    service.delete_memory(scoped_owner, target)
    assert rag.query(scoped_owner, query, top_k=1, min_score=1.0)["hits"] == []


@pytest.mark.parametrize(
    "steps,scenario",
    [(1, "stable"), (2, "stable"), (3, "stable"), (2, "revoked"), (3, "tiny")],
)
def test_prompt_admitted_references_preserve_only_displayed_relation_identity(
    authority, tmp_path, steps, scenario
):
    from app.application.excel_vector_app_service import HashEmbedder
    from app.application.user_memory_vector_app_service import UserMemoryRagApplicationService
    from app.infrastructure.persistence.user_memory_vector_store import SQLiteUserMemoryVectorStore

    service, _ = authority
    scoped_owner = owner()
    facts = [f"合成关联记忆事实{i}" for i in range(steps)]
    ids = [remember(fact, scope="user", owner_id=scoped_owner)["id"] for fact in facts]
    for mid in ids:
        assert service.confirm_memory_candidate(scoped_owner, mid)["success"]
    records = {row["memory_id"]: row for row in service.list_memories(scoped_owner)}
    path = [
        {
            "memory_id": mid,
            "revision": records[mid]["revision"],
            "scope": "owner",
            "statement": "SYNTHETIC_STALE_STATEMENT",
            "extra": "SYNTHETIC_RAW_METADATA",
        }
        for mid in ids
    ]
    hits = [
        {
            "content": "SYNTHETIC_RAW_CONTENT",
            "metadata": {
                "source": "memory_v2",
                "source_owner_id": scoped_owner,
                "source_memory_id": ids[-1],
                "source_revision": records[ids[-1]]["revision"],
                "relation_path": path,
            },
        }
    ]
    if scenario == "revoked":
        assert service.delete_memory(scoped_owner, ids[0])["success"]
    rag = UserMemoryRagApplicationService(
        SQLiteUserMemoryVectorStore(str(tmp_path / "relation.sqlite")), HashEmbedder()
    )
    budget = 1 if scenario == "tiny" else 1800
    references = []
    summary = rag.format_for_prompt(
        scoped_owner, "合成关联", hits, max_chars=budget, admitted_references=references
    )
    assert summary == rag.format_for_prompt(scoped_owner, "合成关联", hits, max_chars=budget)
    assert not any(marker in str(references) for marker in ("SYNTHETIC", *facts))
    if scenario != "stable":
        assert references == []
        assert not any(fact in summary for fact in facts)
        return
    expected = {
        "source_memory_id": ids[-1],
        "source_revision": records[ids[-1]]["revision"],
    }
    if steps > 1:
        expected["relation_path"] = [
            {"memory_id": step["memory_id"], "revision": step["revision"]} for step in path
        ]
    assert references == [{"metadata": expected}]
    assert all(fact in summary for fact in facts)
    assert "SYNTHETIC_STALE_STATEMENT" not in summary
    assert path[0]["statement"] == "SYNTHETIC_STALE_STATEMENT"
