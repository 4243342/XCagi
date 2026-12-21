"""L4 relation policy and path evidence unit contracts."""

from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest

from app.application.user_memory.relation_retrieval import (
    parse_as_of,
    relation_paths,
    select_effective_records,
    validate_relation_value,
)
from app.application.user_memory.retrieve import filter_recalled_memories, relation_recall_hits


def fact(mid, subject, obj, *, predicate="employs", scope="owner", **extra):
    return {
        "memory_id": mid,
        "revision": 1,
        "scope": scope,
        "status": "active",
        "eligible_for_planner": True,
        "source_policy": "trusted_pending",
        "statement": f"{subject} {predicate} {obj}",
        "value": {
            "statement": f"{subject} {predicate} {obj}",
            "subject": subject,
            "predicate": predicate,
            "object": obj,
            "entities": [
                {"name": subject, "role": "subject", "type": "organization"},
                {"name": obj, "role": "object", "type": "organization"},
            ],
            **extra,
        },
    }


def test_effective_intervals_are_half_open_and_explicit():
    first = fact(
        "a",
        "Acme",
        "Alice",
        relation_validity={
            "effective_from": "2026-01-01T00:00:00Z",
            "effective_until": "2026-07-01T00:00:00Z",
        },
    )
    second = fact("b", "Acme", "Bob")
    selected, conflicts, unknown = select_effective_records(
        [first, second], at=datetime(2026, 7, 1, tzinfo=UTC), require_explicit=True
    )
    assert selected == [] and conflicts == [] and unknown == 1
    selected, _, _ = select_effective_records(
        [first, second], at=datetime(2026, 1, 1, tzinfo=UTC), require_explicit=True
    )
    assert selected == [first]
    assert validate_relation_value({"relation_validity": {"effective_from": "2026-01-01"}})


def test_explicit_single_value_conflicts_are_withheld_per_scope():
    one = fact("a", "Acme", "Alice", relation_cardinality="one")
    two = fact("b", "Acme", "Bob")
    tenant = fact("c", "Acme", "Chris", scope="tenant")
    selected, conflicts, _ = select_effective_records([one, two, tenant])
    assert selected == [tenant]
    assert conflicts[0]["memory_ids"] == ["a", "b"]
    assert select_effective_records([fact("d", "Acme", "Alice"), two])[1] == []


def test_explicit_identifiers_never_merge_with_same_name_candidates():
    first = fact("a", "Acme", "Alice")
    second = fact("b", "Alice", "Phoenix")
    first["value"]["entities"][1]["entity_id"] = "person:1"
    second["value"]["entities"][0]["entity_id"] = "person:2"
    assert ("owner", "b") not in relation_paths("Acme", [first, second], max_hops=2)[0]
    second["value"]["entities"][0].pop("entity_id")
    assert ("owner", "b") not in relation_paths("Acme", [first, second], max_hops=2)[0]
    second["value"]["entities"][0]["entity_id"] = "person:1"
    assert ("owner", "b") in relation_paths("Acme", [first, second], max_hops=2)[0]


def test_agent_relation_path_rejects_revoked_or_changed_intermediate():
    owner = "personal-memory:v1:test"
    first = fact("a", "Acme", "Alice")
    second = fact("b", "Alice", "Phoenix")
    service = MagicMock()
    service.list_memories.return_value = [first, second]
    hits = relation_recall_hits(owner, "Acme", memory_service=service)
    assert [hit["metadata"]["source_memory_id"] for hit in hits] == ["b"]
    service.list_memories.return_value = [{**first, "revision": 2}, second]
    assert filter_recalled_memories(owner, hits, memory_service=service) == []
    service.list_memories.return_value = [{**first, "status": "deleted"}, second]
    assert filter_recalled_memories(owner, hits, memory_service=service) == []


@pytest.mark.parametrize("floor,expected", [(0.5, ["a", "b"]), (0.45, ["a", "c"])])
def test_vector_recall_reserves_slots_only_for_eligible_relations(monkeypatch, floor, expected):
    from app.application.user_memory import retrieve
    from app.application.user_memory_vector_app_service import UserMemoryRagApplicationService

    a, b, c = (
        {"score": score, "metadata": {"source_memory_id": mid}}
        for mid, score in zip("abc", (0.9, 0.8, 0.48), strict=True)
    )
    store = MagicMock(**{"query.return_value": [a, b]})
    monkeypatch.setattr(retrieve, "filter_recalled_memories", lambda *_: [a, b])
    monkeypatch.setattr(retrieve, "relation_recall_hits", lambda *_: [c])
    hits = UserMemoryRagApplicationService(vector_store=store).query("u1", "Acme", 2, floor)["hits"]
    assert [hit["metadata"]["source_memory_id"] for hit in hits] == expected


@pytest.mark.parametrize("floor,expected", [(0.5, ["a", "b"]), (0.45, ["a", "c"])])
def test_authority_fallback_applies_score_floor_before_reserving_relation_slot(
    tmp_path, monkeypatch, floor, expected
):
    from app.application.excel_vector_app_service import HashEmbedder
    from app.application.user_memory_vector_app_service import UserMemoryRagApplicationService
    from app.domain.shared_services import user_memory_service as authority
    from app.domain.user_memory.records import UserMemory
    from app.infrastructure.persistence.user_memory_vector_store import SQLiteUserMemoryVectorStore

    owner = "personal-memory:v1:test"
    records = [
        fact("a", "Acme", "Alice"),
        fact("b", "Acme", "Bruno"),
        fact("c", "Alice", "Phoenix"),
    ]
    monkeypatch.setattr(authority.UserMemoryStore, "_instance", None)
    monkeypatch.setattr(authority.UserMemoryService, "_instance", None)
    monkeypatch.setattr(authority, "_user_memory_service", None)
    monkeypatch.setenv("XCAGI_USER_MEMORY_JSON_PATH", str(tmp_path / "authority.json"))
    authority.UserMemoryStore().save_memory(
        owner, UserMemory(user_id=owner, memory_v2_records=records)
    )
    index = SQLiteUserMemoryVectorStore(str(tmp_path / "empty-index.sqlite"))
    rag = UserMemoryRagApplicationService(vector_store=index, embedder=HashEmbedder())
    hits = rag.query(owner, "Acme", top_k=2, min_score=floor)["hits"]
    assert [hit["metadata"]["source_memory_id"] for hit in hits] == expected


@pytest.mark.parametrize(
    "timestamp",
    ["0001-01-01T00:00:00+14:00", "9999-12-31T23:59:59-14:00"],
)
def test_utc_conversion_overflow_stays_a_validation_error(timestamp):
    with pytest.raises(ValueError, match="UTC conversion is out of range"):
        parse_as_of(timestamp)
    outcome = validate_relation_value({"relation_validity": {"effective_from": timestamp}})
    assert outcome is not None
    assert outcome["success"] is False
    assert outcome["error_code"] == "memory_invalid_relation_validity"


@pytest.mark.parametrize(
    "query,name,expected",
    [
        ("xaa aa", "aa", True),
        ("aaaa", "aa", False),
        ("éaa中", "aa", True),
        ("a.a.a", "a.a", True),
        ("x_ a-", "a-", True),
        ("a\n", "a", True),
        ("项目甲", "项目", True),
        ("", "", True),
        ("aX", "a", True),
        ("_aa", "aa", False),
    ],
)
def test_relation_literal_matching_preserves_ascii_boundaries(query, name, expected):
    from app.application.user_memory.relation_retrieval import _mentions

    assert _mentions(query, name) is expected


def test_relation_matching_does_not_compile_entity_specific_patterns(monkeypatch):
    from types import SimpleNamespace

    from app.application.user_memory import relation_retrieval

    def reject_dynamic_search(*args, **kwargs):
        pytest.fail("entity-specific regex search should not be used")

    monkeypatch.setattr(
        relation_retrieval,
        "re",
        SimpleNamespace(fullmatch=relation_retrieval.re.fullmatch, search=reject_dynamic_search),
    )
    for owner in range(2):
        rows = [
            fact(f"{owner}-{i}", f"owner{owner}-project-{i:04}", f"product-{i:04}")
            for i in range(200)
        ]
        paths, truncated = relation_paths(f"查 owner{owner}-project-0000", rows, max_hops=2)
        assert set(paths) == {("owner", f"{owner}-0")}
        assert not truncated


def test_feature_channel_applies_to_every_relation_step_and_rechecks_old_paths():
    from app.application.ai_feature_isolation import ai_feature_channel

    owner = "personal-memory:v1:test"
    first = fact("a", "Acme", "Alice", ai_feature_channel="business_docking")
    second = fact("b", "Alice", "Phoenix")
    service = MagicMock()
    service.list_memories.return_value = [first, second]
    with ai_feature_channel("business_docking"):
        hits = relation_recall_hits(owner, "Acme", memory_service=service)
        assert [hit["metadata"]["source_memory_id"] for hit in hits] == ["b"]
    with ai_feature_channel("smart_chat"):
        assert relation_recall_hits(owner, "Acme", memory_service=service) == []
        assert filter_recalled_memories(owner, hits, memory_service=service) == []


@pytest.mark.parametrize("role", [[], {}, ["subject"], 1, False, 1.5])
def test_invalid_entity_role_is_rejected_and_legacy_graph_keeps_healthy_paths(role):
    first = fact("a", "Acme", "Alice")
    second = fact("b", "Alice", "Phoenix")
    bad = fact("bad", "Unrelated", "Unlinked")
    bad["value"]["entities"][0]["role"] = role
    foreign = fact("foreign", "Alice", "Foreign", scope="tenant")
    error = validate_relation_value(bad["value"])
    assert error is not None
    assert error["success"] is False
    assert error["error_code"] == "memory_invalid_entity_role"
    paths, truncated = relation_paths("Acme", [first, bad, second, foreign], max_hops=2)
    assert set(paths) == {("owner", "a"), ("owner", "b")}
    assert not truncated
    assert bad["value"]["entities"][0]["role"] == role


@pytest.mark.parametrize("role", ["subject", "object", "related", "unknown", None])
def test_existing_text_and_optional_entity_roles_remain_compatible(role):
    assert validate_relation_value({"entities": [{"role": role}]}) is None
    assert validate_relation_value({"entities": [{}]}) is None
    assert validate_relation_value({"statement": "plain"}) is None
