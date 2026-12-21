"""Employee memories use explicit provenance and real, tenant-scoped storage."""

import json
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.application.employee_runtime.memory import EmployeeMemoryManager
from app.domain.employee.memory_scope import MemoryScope


def _manager(tenant=1, *, shared=False, employee="same-worker", **kwargs):
    scope = MemoryScope.from_config(
        employee,
        {"memory": {"scope": "tenant" if shared else "user"}},
        tenant_id=tenant,
    )
    kwargs.setdefault("provenance", {"run_id": "fixture-execution"})
    return EmployeeMemoryManager(scope, **kwargs)


@pytest.fixture
def vectors(tmp_path, monkeypatch):
    from app.application import user_memory_vector_app_service as service
    from app.domain.shared_services import user_memory_service as authority
    from app.infrastructure.persistence.user_memory_vector_store import SQLiteUserMemoryVectorStore

    # Use real durable MemoryV2 storage isolated from other suites and owners.
    monkeypatch.setenv("XCAGI_USER_MEMORY_JSON_PATH", str(tmp_path / "authority.json"))
    monkeypatch.setattr(authority, "_user_memory_service", None)
    monkeypatch.setattr(authority.UserMemoryService, "_instance", None)
    monkeypatch.setattr(authority.UserMemoryStore, "_instance", None)
    store = SQLiteUserMemoryVectorStore(str(tmp_path / "memory.sqlite"))
    ingest = service.UserMemoryVectorIngestApplicationService(vector_store=store)
    monkeypatch.setattr(service, "get_user_memory_vector_store", lambda: store)
    monkeypatch.setattr(service, "get_user_memory_vector_ingest_app_service", lambda: ingest)
    monkeypatch.setenv("XCAGI_MEMORY_RAG_MIN_SCORE", "0")
    return ingest


def test_default_employee_memory_is_private_across_users_tenants_and_employees(vectors):
    manager = _manager(provenance={"run_id": "run-real-source", "pack_id": "same-worker"})
    manager.remember("invoice private account", "tenant-one owner-41 detail", user_id=41)

    own = manager.recall("invoice private account", user_id=41)
    assert len(own.hits) == 1
    assert own.hits[0]["metadata"]["run_id"] == "run-real-source"
    assert own.hits[0]["metadata"]["provenance_status"] == "linked_run"
    assert own.hits[0]["metadata"]["verified_business_result"] is False
    assert manager.recall("invoice private account", user_id=42).hits == []
    assert _manager(2).recall("invoice private account", user_id=41).hits == []
    assert (
        _manager(employee="different-worker").recall("invoice private account", user_id=41).hits
        == []
    )


def test_explicit_enterprise_sharing_is_confined_to_one_tenant(vectors):
    manager = _manager(shared=True)
    manager.remember("invoice shared workflow", "tenant-one-only", user_id=41)
    assert len(manager.recall("invoice shared workflow", user_id=42).hits) == 1
    assert _manager(2, shared=True).recall("invoice shared workflow", user_id=42).hits == []
    assert _manager().recall("invoice shared workflow", user_id=42).hits == []


def test_legacy_employee_index_is_not_adopted_by_any_user_or_tenant(vectors):
    from app.application.user_memory_vector_app_service import UserMemoryVectorChunk

    vectors._ingest_chunks(
        "emp:same-worker",
        [UserMemoryVectorChunk("legacy", "invoice legacy secret", {"employee_id": "same-worker"})],
    )
    for tenant in (1, 2):
        for shared in (False, True):
            assert (
                _manager(tenant, shared=shared).recall("invoice legacy secret", user_id=41).hits
                == []
            )


def test_scope_and_provenance_are_rechecked_for_each_vector_hit(vectors):
    from app.application.user_memory_vector_app_service import UserMemoryVectorChunk

    manager = _manager()
    metadata = {
        **manager._metadata(41),
        "execution_status": "completed",
    }
    contaminated = [
        {**metadata, "tenant_id": "2"},
        {**metadata, "user_id": "42"},
        {**metadata, "employee_id": "another"},
        {**metadata, "scope_version": 1},
        {**metadata, "source_component": "untrusted"},
        {**metadata, "execution_status": "processing"},
        {**metadata, "memory_scope": "tenant"},
        {},
    ]
    vectors._ingest_chunks(
        manager.scope.long_term_index(41),
        [
            UserMemoryVectorChunk(str(i), "invoice contaminated", meta)
            for i, meta in enumerate(contaminated)
        ],
    )
    assert manager.recall("invoice contaminated", user_id=41, top_k=20).hits == []


def test_employee_observation_reuses_authority_revision_and_tombstone(vectors):
    from app.domain.shared_services.user_memory_service import get_user_memory_service

    manager = _manager()
    owner = manager.scope.long_term_index(41)
    authority = get_user_memory_service()
    manager.remember("invoice old", "original outcome", user_id=41)
    manager.remember("invoice old", "original outcome", user_id=41)

    records = authority.list_memories(owner)
    assert len(records) == 1
    record = records[0]
    assert record["status"] == "pending"
    assert record["eligible_for_planner"] is False
    source_id = record["memory_id"]
    original = manager.recall("invoice old", user_id=41).hits
    assert len(original) == 1
    assert original[0]["metadata"]["source_memory_id"] == source_id
    assert original[0]["metadata"]["source_revision"] == record["revision"]

    corrected = authority.correct_memory(
        owner, source_id, value={"statement": "invoice corrected outcome"}
    )
    assert corrected["success"]
    assert corrected["projection"]["user_vector"] == "current"
    assert manager._filter_long_term_hits(original, user_id=41) == []
    fresh = manager.recall("invoice corrected", user_id=41).hits
    assert len(fresh) == 1
    assert fresh[0]["content"] == "invoice corrected outcome"
    assert fresh[0]["metadata"]["source_revision"] == corrected["memory"]["revision"]

    removed = authority.delete_memory(owner, source_id)
    assert removed["success"]
    assert removed["projection"]["user_vector"] == "removed"
    assert vectors.forget_source(user_id=owner, source_memory_id=source_id) == 0
    # Simulate an old replica reappearing after deletion and a delayed run replay.
    assert vectors.upsert_governed(
        user_id=owner,
        source_memory_id=source_id,
        revision=record["revision"],
        text=original[0]["content"],
        metadata=original[0]["metadata"],
    )
    manager.remember("invoice old", "original outcome", user_id=41)
    assert manager.recall("invoice old", user_id=41).hits == []
    assert authority.list_memories(owner)[0]["status"] == "deleted"
    assert authority.rebuild_memory_projections(owner)["retry_required"] == 0
    assert vectors.forget_source(user_id=owner, source_memory_id=source_id) == 0


def test_employee_legacy_v2_vector_with_valid_scope_but_no_authority_is_quarantined(vectors):
    from app.application.user_memory_vector_app_service import UserMemoryVectorChunk

    manager = _manager()
    metadata = {
        **manager._metadata(41),
        "execution_status": "completed",
    }
    vectors._ingest_chunks(
        manager.scope.long_term_index(41),
        [UserMemoryVectorChunk("old-v2", "invoice orphan experience", metadata)],
    )
    assert manager.recall("invoice orphan experience", user_id=41).hits == []


def test_employee_expired_observation_retires_at_capacity_without_replay(vectors, monkeypatch):
    from app.domain.shared_services import user_memory_service as authority_module

    monkeypatch.setattr(authority_module, "MAX_MEMORY_V2_RECORDS", 1)
    monkeypatch.setenv("XCAGI_USER_MEMORY_VECTOR_TTL_DAYS", "1")
    original = _manager(provenance={"run_id": "expired-run"})
    replacement = _manager(provenance={"run_id": "new-run"})
    owner = original.scope.long_term_index(41)
    authority = authority_module.get_user_memory_service()
    original.remember("invoice old", "expired outcome", user_id=41)
    [before] = authority.list_memories(owner)
    replacement.remember("invoice new", "fresh outcome", user_id=41)
    assert len(authority.list_memories(owner)) == 1
    with authority._store.transaction():
        memory = authority._store.get_memory(owner)
        assert memory is not None
        memory.memory_v2_records[0]["recorded_at_utc"] = (
            datetime.now(UTC) - timedelta(days=2)
        ).isoformat()
        authority._store.save_memory(owner, memory)

    replacement.remember("invoice new", "fresh outcome", user_id=41)
    rows = authority.list_memories(owner)
    assert len(rows) == 2
    retired = next(row for row in rows if row["memory_id"] == before["memory_id"])
    assert retired["status"] == "deleted"
    assert retired["deleted_reason"] == "employee_observation_retention_expired"
    assert retired["revision"] == before["revision"] + 1
    assert vectors.forget_source(user_id=owner, source_memory_id=before["memory_id"]) == 0
    original.remember("invoice old", "expired outcome", user_id=41)
    assert len(authority.list_memories(owner)) == 2
    [hit] = replacement.recall("invoice new", user_id=41).hits
    assert hit["metadata"]["run_id"] == "new-run"


def test_employee_recall_ranks_authoritative_hits_after_legacy_and_stale_rows(vectors, monkeypatch):
    from app.application.user_memory_vector_app_service import UserMemoryVectorChunk
    from app.infrastructure.memory import semantic_projection

    monkeypatch.setattr(semantic_projection, "query_semantic_projection", lambda *a, **k: None)
    manager = _manager()
    owner = manager.scope.long_term_index(41)
    manager.remember("invoice authorized", "current observation", user_id=41)
    query = "invoice exact legacy match"
    metadata = {**manager._metadata(41), "execution_status": "completed"}
    legacy = [
        UserMemoryVectorChunk(f"legacy-{i}", query, metadata) for i in range(8)
    ]
    stale = [
        UserMemoryVectorChunk(
            f"stale-{i}",
            query,
            {
                **metadata,
                "source_owner_id": owner,
                "source_memory_id": f"missing-{i}",
                "source_revision": 1,
            },
        )
        for i in range(8)
    ]
    vectors._ingest_chunks(owner, [*legacy, *stale])
    [hit] = manager.recall(query, user_id=41, top_k=1).hits
    assert hit["metadata"]["run_id"] == "fixture-execution"
    assert "current observation" in hit["content"]


def test_failed_experience_retains_its_run_source_and_failure_label(vectors):
    manager = _manager()
    manager.remember("invoice export failed", "missing required field", user_id=41, success=False)
    recalled = manager.recall("invoice export failed", user_id=41)
    assert len(recalled.hits) == 1
    meta = recalled.hits[0]["metadata"]
    assert meta["execution_status"] == "failed"
    assert meta["evidence_kind"] == "execution_summary"
    assert meta["provenance_status"] == "linked_run"
    assert meta["run_id"] == "fixture-execution"
    assert "success=False" in recalled.long_term_prompt


@pytest.mark.parametrize(
    "provenance", [None, {}, {"run_id": ""}, {"run_id": " "}, {"run_id": 0}, {"run_id": True}]
)
def test_unlinked_execution_cannot_write_or_recall_long_term_experience(vectors, provenance):
    from app.application.user_memory_vector_app_service import UserMemoryVectorChunk

    manager = _manager(provenance=provenance)
    manager.remember("invoice unlinked", "do not promote", user_id=41)
    assert _manager().recall("invoice unlinked", user_id=41).hits == []
    # Old v2 rows and a forged linked_run flag both fail without a run source.
    metadata = {**manager._metadata(41), "execution_status": "completed"}
    vectors._ingest_chunks(
        manager.scope.long_term_index(41),
        [
            UserMemoryVectorChunk("unlinked", "invoice old unlinked", metadata),
            UserMemoryVectorChunk(
                "flag-only", "invoice forged flag", {**metadata, "provenance_status": "linked_run"}
            ),
        ],
    )
    assert _manager().recall("invoice", user_id=41).hits == []


@pytest.mark.parametrize("tenant, user", [(None, 41), (1, 0), (1, None), (1, True), (False, 41)])
def test_missing_identity_never_accesses_backends(monkeypatch, tenant, user):
    from app.application import user_memory_vector_app_service as service
    from app.domain.shared_services import conversation_service

    def forbidden(*args, **kwargs):
        raise AssertionError("unscoped memory backend access")

    monkeypatch.setattr(service, "get_user_memory_vector_ingest_app_service", forbidden)
    monkeypatch.setattr(service, "UserMemoryRagApplicationService", forbidden)
    monkeypatch.setattr(conversation_service, "ConversationService", forbidden)
    manager = _manager(tenant)
    manager.remember("task", "outcome", user_id=user, session_id="session")
    assert not manager.recall("task", user_id=user, session_id="session").has_content


def test_recent_sql_window_uses_latest_messages_and_enforces_owner_and_provenance(
    tmp_path, monkeypatch
):
    from app.db.models import AIConversation, AIConversationSession, User
    from app.domain.shared_services import conversation_service

    engine = create_engine(f"sqlite:///{tmp_path / 'history.sqlite'}")
    for model in (User, AIConversationSession, AIConversation):
        model.__table__.create(engine)

    @contextmanager
    def database():
        with Session(engine) as db:
            yield db

    monkeypatch.setattr(conversation_service, "get_db", database)
    manager = EmployeeMemoryManager(
        MemoryScope("same-worker", tenant_id=1, long_term_enabled=False)
    )
    meta = {**manager._metadata(41), "execution_status": "completed"}
    with Session(engine) as db:
        db.add(User(id=41, username="owner", password="unused", tenant_id=1))
        db.add(User(id=42, username="other", password="unused", tenant_id=2))
        db.add(AIConversationSession(session_id="private", user_id=41))
        db.flush()
        for i in range(1, 61):
            db.add(
                AIConversation(
                    session_id="private",
                    user_id="41",
                    role="user" if i % 2 else "assistant",
                    content=f"message-{i}",
                    conversation_metadata=json.dumps(meta),
                    # The latest pair deliberately ties; id is the stable tiebreaker.
                    created_at=datetime(2026, 1, 1) + timedelta(seconds=min(i, 59)),
                )
            )
        db.commit()
    try:
        assert [
            row["content"]
            for row in manager.recall("task", user_id=41, session_id="private").short_term_messages
        ] == [f"message-{i}" for i in range(53, 61)]
        assert manager.recall("task", user_id=42, session_id="private").short_term_messages == []
        other_tenant = EmployeeMemoryManager(
            MemoryScope("same-worker", tenant_id=2, long_term_enabled=False)
        )
        assert (
            other_tenant.recall("task", user_id=41, session_id="private").short_term_messages == []
        )
        assert (
            conversation_service.ConversationService().get_session_messages("private", limit=0)
            == []
        )
        assert (
            conversation_service.ConversationService().get_session_messages(
                "private", user_id="bad"
            )
            == []
        )
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "status, accepted",
    [
        ([], False),
        ({}, False),
        (["completed"], False),
        ({"status": "completed"}, False),
        (None, False),
        ("unknown", False),
        (True, False),
        (1, False),
        ("completed", True),
        ("failed", True),
    ],
)
def test_invalid_execution_status_isolates_only_its_sql_memory_row(
    tmp_path, monkeypatch, status, accepted
):
    from app.db.models import AIConversation, AIConversationSession, User
    from app.domain.shared_services import conversation_service

    engine = create_engine(f"sqlite:///{tmp_path / 'status-shape.sqlite'}")
    try:
        for model in (User, AIConversationSession, AIConversation):
            model.__table__.create(engine)

        @contextmanager
        def database():
            with Session(engine) as db:
                yield db

        monkeypatch.setattr(conversation_service, "get_db", database)
        manager = EmployeeMemoryManager(
            MemoryScope("same-worker", tenant_id=1, long_term_enabled=False),
            provenance={"run_id": "fixture-execution"},
        )
        meta = {**manager._metadata(41), "execution_status": "completed"}
        with Session(engine) as db:
            db.add(User(id=41, username="owner", password="unused", tenant_id=1))
            db.add(User(id=42, username="other", password="unused", tenant_id=2))
            db.add(AIConversationSession(session_id="private", user_id=41))
            db.flush()
            rows = [
                ("before", meta),
                ("candidate", {**meta, "execution_status": status}),
                ("after", {**meta, "execution_status": "failed"}),
                ("other-tenant", {**meta, "tenant_id": "2"}),
                ("other-user", {**meta, "user_id": "42"}),
                ("other-employee", {**meta, "employee_id": "different-worker"}),
            ]
            for i, (content, row_meta) in enumerate(rows):
                db.add(
                    AIConversation(
                        session_id="private",
                        user_id=row_meta["user_id"],
                        role="assistant",
                        content=content,
                        conversation_metadata=json.dumps(row_meta),
                        created_at=datetime(2026, 1, 1) + timedelta(seconds=i),
                    )
                )
            db.commit()

        # The malformed status passes SQL scope filtering: only the existing
        # memory predicate should exclude it, not the healthy adjacent rows.
        scoped = conversation_service.ConversationService().get_employee_memory(
            "private", limit=50, user_id="41", tenant_id="1", employee_id="same-worker"
        )
        assert [row[4] for row in scoped] == ["before", "candidate", "after"]
        recalled = manager.recall("task", user_id=41, session_id="private")
        expected = ["before", "candidate", "after"] if accepted else ["before", "after"]
        assert [row["content"] for row in recalled.short_term_messages] == expected
        # The long-term observation path uses the same predicate.
        assert manager._meta_matches_employee(
            {**meta, "execution_status": status}, user_id=41, allow_shared=True
        ) is accepted
    finally:
        engine.dispose()


def test_employee_memory_does_not_become_public_history(tmp_path, monkeypatch):
    from app.application import task_conversation_store as history
    from app.application.ai_chat import chat_evidence, dialogue_memory
    from app.db.models import AIConversation, AIConversationSession, User
    from app.domain.shared_services import conversation_service as conversations

    engine = create_engine(f"sqlite:///{tmp_path / 'transcript.sqlite'}")
    for model in (User, AIConversationSession, AIConversation):
        model.__table__.create(engine)

    @contextmanager
    def database():
        with Session(engine) as db:
            yield db

    monkeypatch.setattr(conversations, "get_db", database)
    monkeypatch.setattr(history, "get_db", database)
    monkeypatch.setenv("XCAGI_DIALOGUE_MEMORY_DIR", str(tmp_path / "dialogue"))
    pushes = []
    monkeypatch.setattr(conversations, "notify_user", lambda **event: pushes.append(event))
    manager = EmployeeMemoryManager(MemoryScope("worker", tenant_id=1, long_term_enabled=False))
    meta = {**manager._metadata(41), "execution_status": "completed"}
    sid = "public-thread"
    public_at = datetime(2026, 1, 1)
    private_at = public_at + timedelta(days=1)
    with Session(engine) as db:
        db.add(User(id=41, username="owner", password="unused", tenant_id=1))
        db.add(
            AIConversationSession(
                session_id=sid,
                public_session_id=sid,
                scope_mod_id="",
                scope_tenant_id="1",
                user_id=41,
                title="Legacy private task",
                summary="Legacy private result",
                message_count=4,
                last_message_at=private_at,
            )
        )
        for role, content, metadata, when in (
            ("user", "Legacy private task", json.dumps(meta), public_at),
            ("user", "Public question", "invalid legacy metadata", public_at),
            (
                "assistant",
                "Public reply",
                json.dumps({"source": "employee_task", "custom": meta}),
                public_at,
            ),
            ("assistant", "Legacy private result", json.dumps(meta), private_at),
        ):
            db.add(
                AIConversation(
                    session_id=sid,
                    user_id="41",
                    role=role,
                    content=content,
                    conversation_metadata=metadata,
                    created_at=when,
                )
            )
        db.commit()

    store = history.task_conversation_store
    manager.remember("New private task", "New private result", user_id=41, session_id=sid)
    assert pushes == []
    with Session(engine) as db:
        private_session = (
            db.query(AIConversation.session_id)
            .filter(AIConversation.content == "New private result")
            .scalar()
        )
        assert private_session and private_session != sid
        assert db.query(AIConversation).filter_by(session_id=sid).count() == 4
    assert store.get_conversation(session_id=private_session, user_id=41)["session"] is None
    page = store.get_conversation(session_id=sid, user_id=41, limit=1)
    assert [row["content"] for row in page["messages"]] == ["Public reply"]
    assert page["snapshot_latest_id"] == page["next_before_id"] == page["messages"][0]["id"]
    oldest = store.get_conversation(
        session_id=sid, user_id=41, limit=1, before_id=page["next_before_id"]
    )
    assert [row["content"] for row in oldest["messages"]] == ["Public question"]
    assert not oldest["has_more"]
    [session] = store.list_sessions(user_id=41, limit=20)
    assert (
        session["title"],
        session["summary"],
        session["message_count"],
        session["last_message_at"],
    ) == (
        "Public question",
        "Public reply",
        2,
        public_at.isoformat(),
    )
    assert [
        r["content"]
        for r in store.memory_snapshot(session_id=sid, user_id=41, include_messages=True)[
            "messages"
        ]
    ] == [
        "Public question",
        "Public reply",
    ]
    assert [
        r["content"] for r in manager.recall("task", user_id=41, session_id=sid).short_term_messages
    ] == [
        "Legacy private task",
        "Legacy private result",
        "New private task",
        "New private result",
    ]

    context = {"session_id": sid, "tenant_id": 1, "local_user_id": 41}
    key = dialogue_memory.conversation_key(context)
    dialogue_memory._path(key).write_text(
        json.dumps(
            {
                "active": True,
                "scope": {"session_id": sid, "user_id": 41},
                "revision": 0,
                "turns": [{"role": "assistant", "content": "Legacy private result"}],
                "summary": {"kind": "langchain", "text": "Private cached summary", "source": "sql"},
                "receipts": {
                    "pending": {
                        "status": "failed",
                        "payload": {"history_persistence": {"status": "failed"}},
                    }
                },
            }
        )
    )
    restored = dialogue_memory._read(key, context)
    assert [r["content"] for r in restored["turns"]] == ["Public question", "Public reply"]
    assert restored["summary"] is None
    assert restored["receipts"]["pending"]["payload"]["history_persistence"]["status"] == "failed"
    model_history = chat_evidence._prepare_history(store, context, sid, 41)[
        "_chat_history_messages"
    ]
    assert [row["content"].split("\n", 1)[-1] for row in model_history] == [
        "Public question",
        "Public reply",
    ]

    public = conversations.ConversationService()
    public.save_message(sid, "41", "user", "Another public question", metadata=json.dumps(meta))
    assert [r[4] for r in public.get_session_messages(sid, user_id=41)] == [
        "Public question",
        "Public reply",
        "Another public question",
    ]
