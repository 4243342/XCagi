from __future__ import annotations

import copy
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import create_engine, event, func, text
from sqlalchemy.orm import sessionmaker

from app.application.agent_orchestrator import (
    AgentArtifact,
    AgentOrchestrator,
    AgentRun,
    AgentStep,
    InMemoryAgentRunRepository,
    LLMCall,
    MemoryReference,
    RetrievalCall,
    SQLAlchemyAgentRunRepository,
    ToolCall,
)
from app.application.agent_orchestrator.run_models import RunContextScope
from app.application.agent_orchestrator.run_sql_repository import preserve_run_evidence
from app.db.models.agent import AgentRunRecord, AgentTaskRecord
from tests.fixtures.task_admission import admission_sessions as admission_sessions


def test_retry_reuses_saved_chat_plan_without_another_model_request(monkeypatch):
    from app.application.workflow.workflow_types import PlanGraph, WorkflowNode

    service = AgentOrchestrator(repository=InMemoryAgentRunRepository())
    plan = PlanGraph(
        plan_id="saved-chat-plan",
        intent="query",
        nodes=[
            WorkflowNode(
                node_id="query",
                tool_id="customers",
                action="query",
                params={"keyword": "synthetic"},
                risk="low",
                idempotent=True,
            )
        ],
    )
    original = service.start_run_from_plan(
        user_id="7", message="query", plan=plan, auto_execute=False
    )
    original.status = "failed"
    service.save_run(original)
    assert not hasattr(service, "_plan")
    retried = service.retry_run(original.run_id, requested_by="7", auto_execute=False)
    assert retried.status == "queued"
    assert retried.run_id == original.run_id
    assert retried.steps[0].step_id == original.steps[0].step_id
    assert retried.steps[0].params == {"keyword": "synthetic"}
    assert retried.metadata["plan"]["nodes"][0]["tool_id"] == "customers"


@pytest.mark.parametrize("tenant", ["target", 7, True])
def test_sql_tenant_filter_precedes_limit_across_streaming_batches(scope_book, tenant):
    repo, factory = scope_book
    expected = []
    # Desired records are older than more than two streaming batches of
    # another tenant's records belonging to the same user.
    for index in range(2):
        run = _scope_run("owner", f"target-{index}", tenant=tenant)
        repo.save(run)
        expected.insert(0, run.run_id)
    with factory.begin() as db:
        for index in range(205):
            repo.save_in_session(db, _scope_run("owner", f"other-{index}", tenant="other"))
    legacy = AgentRun(user_id="owner", message="no tenant")
    legacy.metadata["task_context"] = {"task_id": "legacy"}
    repo.save(legacy)
    repo.save(_scope_run("different-user", "outsider", tenant=tenant, message="same tenant other user"))
    fresh = SQLAlchemyAgentRunRepository(session_factory=factory, auto_create=False)
    for tenant_id, limit, ids in (
        (str(tenant), 2, expected), (str(tenant), 1, expected[:1]),
        ("missing", 2, []), ("target", 0, []), ("", 2, [legacy.run_id]),
    ):
        query = {"user_id": "owner", "tenant_id": tenant_id, "limit": limit}
        assert [row.run_id for row in fresh.list_recent(**query)] == ids
        assert [ref[0] for ref in fresh.recent_task_refs(**query)] == ids
    assert fresh.recent_task_refs(user_id="owner", tenant_id="", limit=2) == [
        (legacy.run_id, "legacy", "")
    ]
    assert fresh.recent_task_refs(user_id="owner", tenant_id=str(tenant), limit=0) == []


def test_sql_mod_filter_precedes_limit_across_batches(scope_book):
    repo, factory = scope_book
    visible = AgentRun(user_id="owner", message="visible")
    visible.metadata["runtime_context"] = {"_mod_authorization": {"mod_id": "a"}}
    repo.save(visible)
    with factory.begin() as db:
        for index in range(105):
            hidden = AgentRun(user_id="owner", message=f"hidden-{index}")
            hidden.metadata["runtime_context"] = {"_mod_authorization": {"mod_id": "b"}}
            repo.save_in_session(db, hidden)
    host = AgentRun(user_id="owner", message="host")
    repo.save(host)
    fresh = SQLAlchemyAgentRunRepository(session_factory=factory, auto_create=False)
    assert [
        run.run_id
        for run in fresh.list_recent(user_id="owner", tenant_id="", mod_id="a", limit=1)
    ] == [visible.run_id]
    assert [run.run_id for run in fresh.list_recent(user_id="owner", mod_id="", limit=1)] == [
        host.run_id
    ]
    assert fresh.list_recent(user_id="owner", mod_id="missing", limit=1) == []


@pytest.mark.parametrize(
    "tenant,mod,session,revision",
    [(1, "m", "s", 3.0), (True, True, 7, True), (1e20, "m", "s", 3), (10**25, "m", "s", 0)],
)
def test_runtime_scope_keeps_legacy_scalar_and_alias_semantics(
    scope_book, tenant, mod, session, revision
):
    scope = RunContextScope(str(tenant), str(mod), str(session), int(revision))
    for repository in (InMemoryAgentRunRepository(), scope_book[0]):
        run = AgentRun("owner", "legacy identity")
        run.metadata["runtime_context"] = {
            "tenant_id": tenant,
            "mod_id": "",
            "active_mod_id": mod,
            "session_id": False,
            "conversation_id": session,
            "_conversation_revision": revision,
            "_mod_authorization": {"mod_id": "different authorization identity"},
        }
        repository.save(run)
        assert [
            item.run_id
            for item in repository.list_recent(user_id="owner", runtime_scope=scope, limit=1)
        ] == [run.run_id]
        assert repository.list_recent(user_id="other-owner", runtime_scope=scope, limit=1) == []
        assert repository.list_recent(user_id="owner", runtime_scope=scope, limit=0) == []


def test_postgres_streaming_scope_read_uses_total_cost_cursor_plan(monkeypatch):
    from contextlib import contextmanager
    from unittest.mock import MagicMock

    from app.application.agent_orchestrator import run_sql_repository
    repo = SQLAlchemyAgentRunRepository(session_factory=MagicMock())
    monkeypatch.setattr(repo, "_ensure_schema", lambda: None)
    monkeypatch.setattr(
        run_sql_repository,
        "_runtime_scope_candidates",
        lambda *args, **kwargs: text("1 = 1"),
    )

    db = MagicMock()
    db.get_bind.return_value.dialect.name = "postgresql"
    db.query.return_value.filter.return_value.order_by.return_value.yield_per.return_value = iter(
        ()
    )

    @contextmanager
    def session_scope(*, read_only=False):
        assert read_only is True
        yield db

    monkeypatch.setattr(repo, "_session_scope", session_scope)

    repo.list_recent(
        user_id="owner",
        runtime_scope=RunContextScope("1", "", "session", 0),
        limit=1,
    )

    executed_sql = " ".join(str(call.args[0]) for call in db.execute.call_args_list)
    assert "SET LOCAL cursor_tuple_fraction = 1.0" in executed_sql


def _session_context():
    return {
        "tenant_id": "tenant",
        "mod_id": "mod",
        "session_id": "session",
        "_conversation_revision": 0,
    }


@pytest.mark.parametrize("backend", ["memory", "sql"])
def test_status_filter_precedes_matches_and_limit(scope_book, backend):
    repository = InMemoryAgentRunRepository() if backend == "memory" else scope_book[0]
    for index, status in enumerate(("waiting_user", "waiting_user", "completed")):
        run = AgentRun("owner", f"run-{index}")
        run.status = status
        run.plan_id = "wanted" if index != 1 else "different"
        run.metadata["runtime_context"] = _session_context()
        repository.save(run)
        if index == 0:
            wanted = run.run_id
    service = AgentOrchestrator(repository=repository)
    scope = RunContextScope("tenant", "mod", "session", 0)
    assert [
        run.run_id
        for run in service.list_runs(
            user_id="owner",
            status="waiting_user",
            runtime_scope=scope,
            matches=lambda run: run.plan_id == "wanted",
            limit=1,
        )
    ] == [wanted]
    assert service.list_runs(status="waiting_user", runtime_scope=scope, limit=0) == []
    assert service.list_runs(status="failed", runtime_scope=scope) == []


def test_sql_waiting_query_does_not_deserialize_completed_history(scope_book, monkeypatch):
    repository, factory = scope_book
    runtime = _session_context()
    waiting = AgentRun("owner", "original waiting run")
    waiting.status = "waiting_user"
    waiting.metadata["runtime_context"] = runtime
    repository.save(waiting)
    with factory.begin() as db:
        for index in range(105):
            completed = AgentRun("owner", f"completed-{index}")
            completed.status = "completed"
            completed.metadata["runtime_context"] = runtime
            repository.save_in_session(db, completed)
        for user, tenant in (("other-owner", "tenant"), ("owner", "other-tenant")):
            hidden = AgentRun(user, "waiting elsewhere")
            hidden.status = "waiting_user"
            hidden.metadata["runtime_context"] = {**runtime, "tenant_id": tenant}
            repository.save_in_session(db, hidden)

    decoded = []
    original_mapper = repository._record_to_run

    def record_to_run(record):
        decoded.append(record.run_id)
        return original_mapper(record)

    monkeypatch.setattr(repository, "_record_to_run", record_to_run)
    service = AgentOrchestrator(repository=repository)
    assert [
        run.run_id
        for run in service.list_runs(
            user_id="owner",
            status="waiting_user",
            runtime_scope=RunContextScope("tenant", "mod", "session", 0),
            limit=2,
        )
    ] == [waiting.run_id]
    assert decoded == [waiting.run_id]
    decoded.clear()
    assert (
        service.list_runs(
            user_id="owner",
            status="waiting_user",
            runtime_scope=RunContextScope("missing-tenant", "mod", "session", 0),
            limit=2,
        )
        == []
    )
    assert decoded == []


def test_sqlalchemy_agent_run_repository_persists_runs_across_instances(scope_book) -> None:
    repo, session_factory = scope_book
    run = AgentRun(user_id="u1", message="查数据库产品 XG-5003")
    run.intent = "business_db_read"
    action = {
        "node_id": "node_1", "tool_id": "business_db", "action": "read", "params": {"keyword": "XG-5003"},
        "status": "completed", "output": {"success": True},
    }
    run.steps.append(AgentStep(**action, risk="low", idempotent=True))
    run.tool_calls.append(ToolCall(
        **copy.deepcopy(action), step_id=run.steps[0].step_id,
        cost_units=1, permission="business_db.read", duration_ms=12,
    ))
    run.llm_calls.append(LLMCall(
        provider_id="openai_compatible", provider="xcauto", model="xcauto-account",
        prompt_tokens=2, completion_tokens=3, total_tokens=5, latency_ms=12.5, cost_units=1,
        billing_status="metered", billing_source="estimated_token_units",
    ))
    run.retrieval_calls.append(RetrievalCall(
        query="合同条款", retriever="rag", source="contract-v1", top_k=1,
        chunks=[{"chunk_index": 0, "text": "付款条款", "score": 0.9}],
        citations=[{"index": 1, "source": "contract.pdf", "chunk_index": 0}],
    ))
    run.memory_references.append(MemoryReference(
        query="上次客户偏好", memory_type="user_memory", source="user_memory_rag",
        hits=[{"chunk_id": "mem1", "content": "客户偏好先看涂料类报价", "score": 0.88}],
        summary="【UserMemoryRAG】客户偏好先看涂料类报价",
    ))
    run.artifacts.append(AgentArtifact(
        artifact_type="excel_records", name="报价.xlsx", source="excel_analysis",
        summary="Excel 入库记录", fields=[{"name": "产品名称"}], preview={"record_count": 1},
    ))
    run.metadata.update(
        cost_units_total=1, tool_call_count=1, llm_call_count=1, llm_token_total=5,
        llm_cost_units_total=1, ai_cost_units_total=2, retrieval_call_count=1,
        retrieval_chunk_count=1, citation_count=1, memory_reference_count=1,
        memory_hit_count=1, artifact_count=1, runtime_context={"tenant_id": "tenant-a"},
        task_context={"task_id": "task-xg-5003"},
    )
    first_event = run.add_event("run.created", "created")
    run.add_event("run.completed", "completed", {"ok": True})
    original = copy.deepcopy(run)
    saved = repo.save(run)

    assert saved.run_id == run.run_id
    assert saved.steps[0].output["success"] is True

    restored_repo = SQLAlchemyAgentRunRepository(session_factory=session_factory)
    restored = restored_repo.get(run.run_id)

    assert restored is not None
    # Check every persisted field of the original calls and evidence, including nested payloads.
    assert restored.run_id == original.run_id and restored.intent == original.intent
    for field in ("steps", "tool_calls", "llm_calls", "retrieval_calls", "memory_references", "artifacts"):
        assert getattr(restored, field) == getattr(original, field)
    assert {key: restored.metadata[key] for key in original.metadata} == original.metadata
    assert [event.event_type for event in restored.events] == [
        "run.created",
        "run.completed",
        "run.state_changed",
    ]
    assert restored.events[-1].data["reason_event_id"] == restored.events[1].event_id

    recent = restored_repo.list_recent(user_id="u1", limit=10)
    assert [item.run_id for item in recent] == [run.run_id]

    task_runs = restored_repo.list_task_runs(user_id="u1", task_id="task-xg-5003")
    assert [item.run_id for item in task_runs] == [run.run_id]
    assert restored_repo.list_task_runs(user_id="u2", task_id="task-xg-5003") == []

    events_after_first = restored_repo.list_events(run.run_id, after_event_id=first_event.event_id)
    assert [event.event_type for event in events_after_first] == [
        "run.completed",
        "run.state_changed",
    ]

    identity = {"user_id": "u1", "task_id": "task-xg-5003"}
    task = restored_repo.get_task(**identity, tenant_id="tenant-a")
    assert task is not None
    assert task.active_run_id == run.run_id
    assert task.title == run.message
    assert task.to_dict()["progress"] == task.metadata["progress"]
    assert task.to_dict()["progress"]["percent"] == 99
    assert task.to_dict()["progress"]["total_units"] == 1
    assert restored_repo.get_task(**identity, tenant_id="tenant-b") is None
    tasks = restored_repo.list_tasks(user_id="u1", tenant_id="tenant-a")
    assert [item.task_id for item in tasks] == ["task-xg-5003"]

    command = restored_repo.request_task_control(run.run_id, "pause", requested_by="u1")
    process_two_repo = SQLAlchemyAgentRunRepository(session_factory=session_factory)
    durable_command = process_two_repo.latest_task_control(run.run_id)
    assert durable_command is not None
    assert durable_command.command_id == command.command_id
    assert durable_command.status == "requested"
    replacement = process_two_repo.request_task_control(run.run_id, "cancel", requested_by="u1")
    latest = restored_repo.latest_task_control(run.run_id)
    assert latest is not None
    assert latest.command_id == replacement.command_id
    assert latest.action == "cancel"
    applied = process_two_repo.mark_task_control(
        replacement.command_id,
        "applied",
        applied_at="2026-08-12T12:00:00+00:00",
    )
    assert applied is not None
    assert applied.status == "applied"

    archived_at = "2026-08-12T12:01:00+00:00"
    # Applying the cancel command alone does not persist the run's terminal state.
    assert process_two_repo.archive_task(**identity, archived_at=archived_at) is None
    restored.status = "cancelled"
    restored.add_event("run.cancelled", "cancelled")
    restored_repo.save(restored)
    archived = process_two_repo.archive_task(**identity, archived_at=archived_at)
    assert archived is not None and archived.archived_at == archived_at
    assert process_two_repo.list_tasks(user_id="u1", tenant_id="tenant-a") == []
    tasks = process_two_repo.list_tasks(user_id="u1", tenant_id="tenant-a", include_archived=True)
    assert [item.task_id for item in tasks] == ["task-xg-5003"]

    tenant_b_run = _scope_run("u1", "task-xg-5003", tenant="tenant-b", message="同标识的另一租户任务")
    process_two_repo.save(tenant_b_run)
    for tenant, expected in (("tenant-a", run), ("tenant-b", tenant_b_run)):
        assert process_two_repo.get_task(**identity, tenant_id=tenant).active_run_id == expected.run_id
    assert process_two_repo.get_task(**identity) is None


def test_desktop_repository_persists_four_tasks_concurrently(tmp_path, monkeypatch) -> None:
    from app.db import _create_engine_for_url

    monkeypatch.setenv("XCAGI_DESKTOP_MODE", "1")
    engine = _create_engine_for_url(f"sqlite:///{tmp_path / 'agent-runs-concurrent.db'}")
    session_factory = sessionmaker(bind=engine)
    repository = SQLAlchemyAgentRunRepository(session_factory=session_factory)

    try:
        repository._ensure_schema()
        barrier = threading.Barrier(4)

        def persist_task(index: int) -> str:
            run = _scope_run("desktop-user", f"desktop-task-{index}", message=f"并发任务 {index}")
            run.metadata["task_context"]["title"] = run.message
            barrier.wait(timeout=5)
            return repository.save(run).run_id

        with ThreadPoolExecutor(max_workers=4) as executor:
            futures = [executor.submit(persist_task, index) for index in range(4)]
            saved_run_ids = [future.result(timeout=10) for future in futures]

        assert len(set(saved_run_ids)) == 4
        tasks = repository.list_tasks(user_id="desktop-user", tenant_id="tenant-1")
        assert {task.task_id for task in tasks} == {f"desktop-task-{i}" for i in range(4)}
    finally:
        engine.dispose()


@pytest.fixture
def sqlite_engine(tmp_path, request):
    def open_database(name):
        engine = create_engine(f"sqlite:///{tmp_path / name}")
        request.addfinalizer(engine.dispose)
        return engine

    return open_database


def test_sql_plain_save_locks_before_reading_concurrently_returned_evidence(sqlite_engine, monkeypatch):
    from app.application.agent_orchestrator import chat_trace

    engines = [sqlite_engine("save-receipt-race.sqlite") for _ in range(2)]
    repo, writer = [
        SQLAlchemyAgentRunRepository(session_factory=sessionmaker(bind=e)) for e in engines
    ]
    original = repo.save(AgentRun(user_id="owner", message="write", status="running"))
    writer._ensure_schema()
    stale = repo.get(original.run_id)
    monkeypatch.setattr(chat_trace, "get_agent_run_repository", lambda: writer)
    injected = []

    def returned_before_write(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("UPDATE agent_runs") and not injected:
            injected.append(True)
            chat_trace.mark_chat_stream_interrupted(
                original, pending=True, reason="consumer_closed"
            )
            chat_trace.record_legacy_stream_tool_receipt(
                original, sequence=1, record={"receipt": "committed-once"}
            )

    event.listen(engines[0], "before_cursor_execute", returned_before_write)
    repo.save(stale)
    final = writer.get(original.run_id)
    assert injected == [True]
    assert final.metadata["non_retryable"] is True
    assert final.metadata["recovery"]["state"] == "manual_reconciliation_required"
    assert final.metadata["stream_tool_audit"][0]["record"]["receipt"] == "committed-once"
    assert {item.event_type for item in final.events} >= {
        "run.observation_interrupted",
        "tool.receipt_observed",
    }


def test_parent_receipts_keep_sql_order_and_detach_only_retained_evidence():
    parent = _scope_run("owner", "parent", "mod")
    identity = {"parent_run_id": parent.run_id, "tenant_id": "tenant-1"}
    prior = dict(identity, status="completed", final_output={"rows": []})
    incoming = copy.deepcopy(parent)
    parent.metadata["child_results"] = {"a": prior, "b": dict(prior), "c": identity}
    updated = dict(identity, status="running")
    incoming.metadata["child_results"] = {"new": updated, "b": updated, "c": updated}
    preserve_run_evidence(incoming, parent)
    merged = incoming.metadata["child_results"]
    assert list(merged) == ["a", "b", "c", "new"]
    assert merged["new"] is merged["c"] is updated
    assert merged["a"] == merged["b"] == prior
    assert merged["a"]["final_output"] is merged["b"]["final_output"]
    merged["b"]["final_output"]["rows"].append("isolated")
    assert not prior["final_output"]["rows"]


def test_concurrent_parent_saves_keep_child_receipts_and_reject_rebinding(scope_book):
    repo, factory = scope_book
    factory.configure(expire_on_commit=False)
    parent = AgentRun(user_id="user-a", message="parent", status="running")
    parent.metadata["runtime_context"] = {"tenant_id": "tenant-a"}
    repo.save(parent)
    snapshots = [repo.get(parent.run_id), repo.get(parent.run_id)]
    barrier = threading.Barrier(2)
    receipts = {}
    for index, snapshot in enumerate(snapshots):
        child_id = f"child-{index}"
        receipt = {
            "status": "completed",
            "final_output": {"answer": index},
            "parent_task_id": parent.run_id,
            "parent_run_id": parent.run_id,
            "tenant_id": "tenant-a",
            "employee_id": f"employee-{index}",
        }
        snapshot.metadata["child_results"] = {child_id: receipt}
        receipts[child_id] = receipt

    def save(snapshot):
        independent = SQLAlchemyAgentRunRepository(session_factory=factory, auto_create=False)
        barrier.wait(timeout=10)
        independent.save(snapshot)

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(save, snapshots))
    assert repo.get(parent.run_id).metadata["child_results"] == receipts
    # A stale writer cannot erase the other child's result or rewind completion.
    stale = copy.deepcopy(snapshots[0])
    stale.metadata["runtime_context"].update(
        untrusted_sources=[{"source": "tool", "text": "returned after child commit"}],
        context_summary={"system": "", "data": []},
    )
    stale.metadata["child_results"]["child-0"].update(status="running", final_output={})
    repo.save(stale)
    assert repo.get(parent.run_id).metadata["child_results"] == receipts
    for field, value in (
        ("tenant_id", "other"),
        ("parent_run_id", "other"),
        ("employee_id", "other"),
        ("final_output", {"answer": "changed"}),
    ):
        invalid = repo.get(parent.run_id)
        invalid.metadata["child_results"]["child-0"][field] = value
        with pytest.raises(ValueError, match="child result"):
            repo.save(invalid)
        assert repo.get(parent.run_id).metadata["child_results"] == receipts


@pytest.fixture
def scope_book(sqlite_engine):
    factory = sessionmaker(bind=sqlite_engine("scope.db"))
    return SQLAlchemyAgentRunRepository(session_factory=factory), factory


def test_sqlite_migration_indexes_task_and_scope_reads_without_changing_history(scope_book):
    from pathlib import Path

    from alembic.config import Config
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from alembic.script import ScriptDirectory

    from app.application.agent_orchestrator.recovery_learning import _may_have_observations
    from app.db.models.agent import RECOVERY_INDEX, TASK_INDEX

    repo, factory = scope_book
    engine = factory.kw["bind"]
    run = _scope_run("owner", "0", "allowed-mod")
    repo.save(run)
    original = repo.get(run.run_id).to_dict()

    config = Config(str(Path(__file__).parents[2] / "alembic.ini"))
    chain = ScriptDirectory.from_config(config)
    task = chain.get_revision("2026_12_22_agent_task_lookup").module
    recovery = chain.get_revision("2026_12_22_recovery_signal").module
    with engine.begin() as db, Operations.context(MigrationContext.configure(db)):
        recovery.downgrade()
        task.downgrade()
        indexes = "SELECT name FROM sqlite_master WHERE type='index'"
        assert not {TASK_INDEX, RECOVERY_INDEX}.intersection(db.exec_driver_sql(indexes).scalars())
        task.upgrade()
        task.upgrade()
        assert RECOVERY_INDEX not in db.exec_driver_sql(indexes).scalars()
        recovery.upgrade()
        recovery.upgrade()
        recovery.downgrade()
        assert TASK_INDEX in db.exec_driver_sql(indexes).scalars()
        recovery.upgrade()

    plans = []

    @event.listens_for(engine, "before_cursor_execute")
    def trace(conn, cursor, sql, params, context, many):
        if sql.startswith("SELECT") and "FROM agent_runs" in sql:
            plans.append(cursor.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall())

    assert repo.list_task_runs(user_id="owner", task_id="0")[0].to_dict() == original
    assert repo.list_run_scopes(user_id="owner", task_ids={"0"}) == {
        "0": [("owner", "tenant-1", "allowed-mod")]
    }
    assert not _may_have_observations(repo, run)
    assert len(plans) == 3
    assert all(any(TASK_INDEX in row[3] and "<expr>=?" in row[3] for row in plan) for plan in plans[:2])
    assert any(RECOVERY_INDEX in row[3] for row in plans[2]), plans[2]


def _statements(engine):
    statements = []

    @event.listens_for(engine, "before_cursor_execute")
    def capture(conn, cursor, statement, parameters, context, many):
        statements.append(statement)

    return statements


def test_save_updates_one_locked_task_from_current_run_facts(admission_sessions):
    from app.application.agent_orchestrator.run_state_dimensions import run_state_dimensions

    repo = SQLAlchemyAgentRunRepository(session_factory=admission_sessions)
    engine = admission_sessions.kw["bind"]
    run = AgentRun(user_id="owner", message="query", status="running")
    run.metadata["runtime_context"] = {"tenant_id": "t1", "task_id": "shared"}
    run = repo.save(run)
    run.metadata["state_dimensions"] = {"verification_status": "passed"}
    statements = _statements(engine)
    saved = repo.save(run)
    # The lock and the independent committed read both load the complete run.
    reads = [sql for sql in statements if sql.startswith("SELECT") and "FROM agent_runs" in sql]
    assert len(reads) == 2 and all("payload_json" in sql for sql in reads)
    tasks = [sql.split()[0] for sql in statements if "agent_tasks" in sql]
    assert tasks.count("SELECT") == 1 and "INSERT" not in tasks
    if engine.dialect.name == "postgresql":
        assert sum("FOR NO KEY UPDATE" in sql for sql in statements) == 2
        assert not any("SET status=agent_runs.status" in sql for sql in statements)
    else:
        assert sum("SET status=agent_runs.status" in sql for sql in statements) == 1
        assert not any("SET updated_at=agent_tasks.updated_at" in sql for sql in statements)
    task = repo.get_task(tenant_id="t1", user_id="owner", task_id="shared")
    assert task.metadata["state_dimensions"] == run_state_dimensions(saved)
    assert task.metadata["state_dimensions"]["verification_status"] != "passed"
    assert repo.get_task(tenant_id="t2", user_id="owner", task_id="shared") is None


def test_sqlite_writer_refreshes_stale_task_and_recreates_a_missing_projection(scope_book):
    repo, sessions = scope_book
    run = repo.save(_scope_run("owner", "shared"))
    with sessions.begin() as db:
        task = db.query(AgentTaskRecord).one()
        db.execute(text("UPDATE agent_tasks SET run_count=9"))
        assert task.run_count == 1
        repo.save_in_session(db, run)
        assert task.run_count == 9
        db.delete(task)
        db.flush()
        repo.save_in_session(db, run)
        assert db.query(AgentTaskRecord).one().active_run_id == run.run_id


def test_sqlite_task_writer_is_local_to_the_original_connection(scope_book, sqlite_engine):
    repo, sessions = scope_book
    run = repo.save(_scope_run("owner", "shared"))
    other = sqlite_engine("tasks.db")
    AgentTaskRecord.__table__.create(other)
    statements = _statements(other)
    for missing in (True, False):
        with sessions.begin() as db:
            db.bind_mapper(AgentTaskRecord, other)
            statements.clear()
            repo.save_in_session(db, run)
            assert "SET updated_at=agent_tasks.updated_at" in statements[0]
            assert any(sql.startswith("INSERT") for sql in statements) is missing
            assert db.query(AgentTaskRecord).one().active_run_id == run.run_id


def test_run_scopes_reads_json_projection_and_observes_saves(scope_book) -> None:
    repo, _ = scope_book
    run = _scope_run("owner", "task-1", "m1", tenant="t1", message="first")
    repo.save(run)

    assert repo.list_run_scopes(user_id="owner") == {"task-1": [("owner", "t1", "m1")]}
    assert [item.run_id for item in repo.list_task_runs(user_id="owner", task_id="task-1")] == [
        run.run_id
    ]

    # 授权归属直接读取已提交状态，新的运行必须立即参与过滤。
    repo.save(_scope_run("owner", "task-2", tenant="t2", message="second"))
    scopes = repo.list_run_scopes(user_id="owner")
    assert scopes["task-2"] == [("owner", "t2", "")]
    assert scopes["task-1"] == [("owner", "t1", "m1")]
    assert repo.list_run_scopes(user_id="owner", task_ids={"task-1"}) == {
        "task-1": [("owner", "t1", "m1")]
    }
    assert repo.list_run_scopes(user_id="owner", task_ids=set()) == {}


def _scope_run(user_id, task_id, mod_id=None, *, tenant="tenant-1", message=None) -> AgentRun:
    run = AgentRun(user_id=user_id, message=message or task_id)
    run.metadata["task_context"] = {"task_id": task_id}
    run.metadata["runtime_context"] = {"tenant_id": tenant}
    if mod_id is not None:
        run.metadata["runtime_context"]["_mod_authorization"] = {"mod_id": mod_id}
    return run


def _visible_scoped_task_ids(repo, user_id: str) -> list[str]:
    from types import SimpleNamespace

    from app.fastapi_routes.domains.agent.route_support import scoped_tasks

    principal = SimpleNamespace(
        user_id=user_id,
        tenant_id="tenant-1",
        mod_authorization={"mod_id": "allowed-mod"},
    )
    return [task.task_id for task in scoped_tasks(repo, principal=principal, limit=200)]


def test_scope_authority_isolated_across_databases(sqlite_engine) -> None:
    user_id = "scope-database-owner"
    first, second = [
        SQLAlchemyAgentRunRepository(session_factory=sessionmaker(bind=sqlite_engine(name)))
        for name in ("a.db", "b.db")
    ]
    first.save(_scope_run(user_id, "safe-a", "allowed-mod"))
    second.save(_scope_run(user_id, "secret-b", "other-mod"))
    assert first.list_run_scopes(user_id=user_id) == {
        "safe-a": [(user_id, "tenant-1", "allowed-mod")]
    }
    assert second.list_run_scopes(user_id=user_id) == {
        "secret-b": [(user_id, "tenant-1", "other-mod")]
    }
    assert _visible_scoped_task_ids(second, user_id) == []


def test_scope_authority_refreshes_after_a_session_commit(scope_book) -> None:
    user_id = "scope-commit-owner"
    repository, factory = scope_book
    repository.save(_scope_run(user_id, "safe-old", "allowed-mod"))
    with factory() as transaction:
        repository.save_in_session(
            transaction, _scope_run(user_id, "secret-after-commit", "other-mod")
        )
        transaction.flush()
        # Another connection reads the prior committed state while this
        # transaction is still open; it must not become authority after commit.
        assert repository.list_run_scopes(user_id=user_id) == {
            "safe-old": [(user_id, "tenant-1", "allowed-mod")]
        }
        transaction.commit()
    assert _visible_scoped_task_ids(repository, user_id) == ["safe-old"]


@pytest.mark.parametrize("task_id", [42, True, 1e-8, "", None, 0])
def test_sql_task_query_preserves_metadata_identity(scope_book, task_id) -> None:
    repo, _ = scope_book
    expected = str(task_id or "")
    run = _scope_run("owner", expected, "other-mod")
    run.metadata["task_context"]["task_id"] = task_id
    repo.save(run)
    assert [item.run_id for item in repo.list_task_runs(user_id="owner", task_id=expected)] == [
        run.run_id
    ]
    assert repo.list_task_runs(user_id="other-owner", task_id=expected) == []
    scopes = {expected: [("owner", "tenant-1", "other-mod")]} if expected else {}
    assert repo.list_run_scopes(user_id="owner") == scopes
    assert repo.list_run_scopes(user_id="owner", task_ids={expected}) == scopes
    assert repo.recent_task_refs(user_id="owner", tenant_id="tenant-1") == (
        [(run.run_id, expected, "tenant-1")] if expected else []
    )


def test_sql_projection_skips_malformed_payload_without_losing_valid_runs(scope_book) -> None:
    repo, factory = scope_book
    valid = _scope_run("owner", "valid", "allowed-mod")
    broken = _scope_run("owner", "broken", "other-mod")
    repo.save(valid)
    repo.save(broken)
    with factory.begin() as db:
        db.get(AgentRunRecord, broken.run_id).payload_json = "{"
    assert repo.list_run_scopes(user_id="owner") == {
        "valid": [("owner", "tenant-1", "allowed-mod")]
    }
    assert [item.run_id for item in repo.list_task_runs(user_id="owner", task_id="valid")] == [
        valid.run_id
    ]
    assert repo.recent_task_refs(user_id="owner") == [(valid.run_id, "valid", "tenant-1")]


def test_sql_projection_preserves_existing_scope_for_nonfinite_run_data(scope_book) -> None:
    repo, _ = scope_book
    safe = _scope_run("owner", "safe", "allowed-mod")
    restricted = _scope_run("owner", "restricted", "other-mod")
    restricted.final_output["value"] = float("nan")
    repo.save(safe)
    repo.save(restricted)

    assert repo.get(restricted.run_id) is not None
    assert repo.list_run_scopes(user_id="owner") == {
        "safe": [("owner", "tenant-1", "allowed-mod")],
        "restricted": [("owner", "tenant-1", "other-mod")],
    }
    assert repo.list_run_scopes(user_id="owner", task_ids={"restricted"}) == {
        "restricted": [("owner", "tenant-1", "other-mod")]
    }
    assert _visible_scoped_task_ids(repo, "owner") == ["safe"]
    assert [
        run.run_id for run in repo.list_task_runs(user_id="owner", task_id="restricted")
    ] == [restricted.run_id]
    assert repo.recent_task_refs(user_id="owner", tenant_id="tenant-1", limit=1) == [
        (restricted.run_id, "restricted", "tenant-1")
    ]


def test_scope_projection_preserves_immutable_authority_for_nonmaximum_rows(tmp_path, monkeypatch, scope_book):
    monkeypatch.setattr("app.utils.path_io.path_utils.get_app_data_dir", lambda: str(scope_book))
    repository, factory = scope_book
    target = _scope_run("owner", "original-task", "a", tenant="tenant", message="target")
    target.updated_at = "2026-01-01T00:00:00"
    latest = AgentRun(user_id="owner", message="latest", updated_at="2099-01-01T00:00:00")
    repository.save(target)
    repository.save(latest)
    assert repository.list_run_scopes(user_id="owner")["original-task"] == [
        ("owner", "tenant", "a")
    ]
    with factory() as db:
        before = db.query(func.max(AgentRunRecord.updated_at), func.count()).one()
    target.metadata["runtime_context"]["_mod_authorization"]["mod_id"] = "b"
    target.updated_at = "2026-01-02T00:00:00"
    with pytest.raises(ValueError, match="run identity cannot change"):
        repository.save(target)
    with factory() as db:
        after = db.query(func.max(AgentRunRecord.updated_at), func.count()).one()
    assert before == after, "global maximum and count do not identify each authorization row"
    for reader in (repository, SQLAlchemyAgentRunRepository(session_factory=factory)):
        assert reader.list_run_scopes(user_id="owner")["original-task"] == [
            ("owner", "tenant", "a")
        ]
