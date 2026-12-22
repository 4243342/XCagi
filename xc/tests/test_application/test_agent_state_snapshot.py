"""Committed SQL state remains coherent across independent writer transactions."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import event, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker

from app.application.agent_orchestrator.run_models import AgentRun, AgentStep
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.task_execution_sql_repository import (
    SQLAlchemyTaskExecutionRepository,
)
from app.application.agent_orchestrator.worker_repository import (
    TaskStorageMismatch,
    task_state_snapshot,
)
from app.db.models.agent import (
    AgentRunRecord,
    AgentTaskCommandRecord,
    AgentTaskExecutionRecord,
    AgentTaskRecord,
)
from tests.test_application.test_agent_task_admission import (
    admission_sessions as admission_sessions,
)


@pytest.fixture
def state_book(admission_sessions):
    factory = admission_sessions
    engine = factory.kw["bind"]
    if engine.dialect.name == "sqlite":
        with engine.connect() as connection:
            connection.exec_driver_sql("PRAGMA journal_mode=WAL")
    runs = SQLAlchemyAgentRunRepository(session_factory=factory)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=factory)
    run = AgentRun(user_id="owner", message="snapshot", status="running")
    run.metadata = {
        "runtime_context": {"tenant_id": "tenant"},
        "task_context": {"task_id": "task"},
    }
    runs.save(run)
    queue.enqueue(run)
    assert queue.claim("worker", lease_seconds=60) is not None
    return runs, queue, run


def _finish(runs, run):
    current = runs.get(run.run_id)
    current.status = "failed"
    current.error = "confirmed failure"
    with runs.transaction() as db:
        runs.save_in_session(db, current)
        execution = db.get(AgentTaskExecutionRecord, run.run_id)
        execution.state = "failed"
        execution.lease_owner = None
        execution.lease_expires_at = None
        db.add(
            AgentTaskCommandRecord(
                command_id="cancel-after-read",
                task_id="task",
                run_id=run.run_id,
                action="cancel",
                status="applied",
                created_at=current.updated_at,
            )
        )


def test_task_run_queue_and_command_share_one_snapshot(state_book):
    runs, queue, run = state_book
    with task_state_snapshot(runs, queue) as (reader, executions):
        task = reader.get_task(user_id="owner", tenant_id="tenant", task_id="task")
        assert task.status == "running"
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(_finish, runs, run).result(timeout=10)
        # Each repository method opens/closes its own Session; all readers must
        # nevertheless retain the owning transaction's original SQL snapshot.
        assert reader.get_many([run.run_id, "missing"])[run.run_id].status == "running"
        assert reader.get(run.run_id).status == "running"
        assert (
            reader.get_task(user_id="owner", tenant_id="tenant", task_id="task").status == "running"
        )
        assert executions.get(run.run_id).state == "running"
        assert reader.latest_task_control(run.run_id) is None
    with task_state_snapshot(runs, queue) as (reader, executions):
        assert reader.get(run.run_id).status == "failed"
        assert (
            reader.get_task(user_id="owner", tenant_id="tenant", task_id="task").status == "failed"
        )
        assert executions.get(run.run_id).state == "failed"
        assert reader.latest_task_control(run.run_id).command_id == "cancel-after-read"


def test_requested_scope_batches_preserve_all_attempts_in_http_and_sse(
    admission_sessions, monkeypatch
):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.fastapi_routes.domains.agent import task_routes
    from app.infrastructure.auth.agent_principal import AgentPrincipal

    runs = SQLAlchemyAgentRunRepository(session_factory=admission_sessions)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=admission_sessions)

    def save(db, task, *, attempt=1, user="owner", tenant="tenant", mod="allowed"):
        run = AgentRun(user_id=user, message=task)
        run.metadata = {
            "task_context": {"task_id": task, "attempt": attempt},
            "runtime_context": {"tenant_id": tenant, "_mod_authorization": {"mod_id": mod}},
        }
        runs.save_in_session(db, run)
        return run

    with runs.transaction() as db:
        for attempt in range(1, 103):
            current = save(
                db, "restricted", attempt=attempt, mod="denied" if attempt == 1 else "allowed"
            )
        save(db, "visible")
        save(db, "visible", user="other", mod="denied")
        save(db, "visible", tenant="other", mod="denied")
        save(db, "unrelated", mod="denied")
    scopes = runs.list_run_scopes(user_id="owner", task_ids={"restricted", "visible"})
    assert set(scopes) == {"restricted", "visible"}
    assert len(scopes["restricted"]) == 102
    assert ("owner", "tenant", "denied") in scopes["restricted"]
    task = runs.get_task(user_id="owner", tenant_id="tenant", task_id="restricted")
    assert task is not None and task.active_run_id == current.run_id

    monkeypatch.setattr(task_routes, "get_agent_run_repository", lambda: runs)
    monkeypatch.setattr(task_routes, "get_task_execution_repository", lambda: queue)
    monkeypatch.setattr(task_routes, "_BACKFILL_DONE", task_routes._TaskViewCache(60))
    monkeypatch.setattr(task_routes, "_SNAPSHOTS", task_routes._TaskViewCache(1))
    principal = AgentPrincipal(
        user_id="owner", tenant_id="tenant", mod_authorization={"mod_id": "allowed"}
    )

    async def authorize():
        return True

    app = FastAPI()
    app.include_router(task_routes.router)
    app.dependency_overrides[task_routes.require_agent_principal] = lambda: principal
    app.dependency_overrides[task_routes.require_stream_authorizer] = lambda: authorize
    with TestClient(app) as client:
        listing = client.get("/api/agent/tasks?limit=1")
        assert listing.status_code == 200
        assert [task["task_id"] for task in listing.json()["data"]] == ["visible"]
        stream = client.get("/api/agent/tasks/events/stream?once=true")
        assert stream.status_code == 200
        assert '"task_id": "visible"' in stream.text
        assert "restricted" not in stream.text and "unrelated" not in stream.text


def test_candidate_page_and_scopes_share_snapshot_across_new_attempt(state_book):
    from app.application.agent_orchestrator.unified_task import task_scope_matches
    from app.infrastructure.auth.agent_principal import AgentPrincipal

    runs, queue, original = state_book
    principal = AgentPrincipal(user_id="owner", tenant_id="tenant")
    with task_state_snapshot(runs, queue) as (reader, _):
        page = reader.list_tasks(user_id="owner", tenant_id="tenant", limit=100)
        assert [task.task_id for task in page] == ["task"]
        denied = AgentRun(user_id="owner", message="new restricted attempt")
        denied.metadata = {
            "task_context": {"task_id": "task", "attempt": 2},
            "runtime_context": {
                "tenant_id": "tenant",
                "_mod_authorization": {"mod_id": "other"},
            },
        }
        runs.save(denied)
        scopes = reader.list_run_scopes(user_id="owner", task_ids={"task"})
        assert scopes == {"task": [("owner", "tenant", "")]}
        assert task_scope_matches(reader, page[0], principal, scopes)
        assert page[0].active_run_id == original.run_id
    with task_state_snapshot(runs, queue) as (reader, _):
        page = reader.list_tasks(user_id="owner", tenant_id="tenant", limit=100)
        scopes = reader.list_run_scopes(user_id="owner", task_ids={"task"})
        assert len(scopes["task"]) == 2
        assert not task_scope_matches(reader, page[0], principal, scopes)
        assert page[0].active_run_id == denied.run_id


def test_snapshot_cannot_become_another_state_writer(state_book):
    runs, queue, run = state_book
    with pytest.raises(DBAPIError):
        with task_state_snapshot(runs, queue) as (reader, _):
            candidate = reader.get(run.run_id)
            candidate.status = "failed"
            reader.save(candidate)
    assert runs.get(run.run_id).status == "running"
    # A pooled SQLite connection must regain its original write setting.
    _finish(runs, run)
    assert runs.get(run.run_id).status == "failed"


def test_snapshot_rejects_mixed_storage_before_reading(state_book):
    from app.application.agent_orchestrator.task_execution_repository import (
        InMemoryTaskExecutionRepository,
    )

    runs, _, run = state_book
    stale = InMemoryTaskExecutionRepository()
    stale.enqueue(run)
    with pytest.raises(TaskStorageMismatch):
        with task_state_snapshot(runs, stale):
            pytest.fail("mixed SQL/memory view must never be published")


def test_swallowed_read_failure_invalidates_the_entire_snapshot(state_book):
    runs, queue, run = state_book
    with pytest.raises(TaskStorageMismatch, match="快照已失效"):
        with task_state_snapshot(runs, queue) as (reader, _):
            assert reader.get(run.run_id).status == "running"
            _finish(runs, run)
            # Optional child projections may catch storage errors; the outer
            # response still cannot return half old and half newly committed data.
            try:
                with reader.transaction(read_only=True) as db:
                    db.execute(text("SELECT * FROM a03_missing_state_table"))
            except DBAPIError:
                pass
            with pytest.raises(TaskStorageMismatch, match="快照已失效"):
                reader.get(run.run_id)
    assert runs.get(run.run_id).status == "failed"


def test_task_center_does_not_mix_states_while_a_worker_commits(state_book, monkeypatch):
    from app.fastapi_routes.domains.agent import task_routes
    from app.infrastructure.auth.agent_principal import AgentPrincipal

    runs, queue, run = state_book
    monkeypatch.setattr(task_routes, "get_agent_run_repository", lambda: runs)
    monkeypatch.setattr(task_routes, "get_task_execution_repository", lambda: queue)
    original = task_routes._execution_map

    def finish_between_queries(tasks, *, queue=None):
        _finish(runs, run)
        return original(tasks, queue=queue)

    monkeypatch.setattr(task_routes, "_execution_map", finish_between_queries)
    response = task_routes.list_agent_tasks(
        limit=20,
        include_archived=False,
        principal=AgentPrincipal(user_id="owner", tenant_id="tenant"),
    )
    assert response["success"] is True
    task = response["data"][0]
    assert (task["status"], task["active_run"]["status"], task["execution"]["state"]) == (
        "running",
        "running",
        "running",
    )
    assert task["control_command"] is None
    assert runs.get(run.run_id).status == "failed"


def test_list_batches_run_and_command_reads_and_detail_skips_unrelated_payloads(state_book, monkeypatch):
    from app.fastapi_routes.domains.agent import task_routes
    from app.infrastructure.auth.agent_principal import AgentPrincipal

    runs, queue, first = state_book
    other = AgentRun(user_id="owner", message="other", status="running")
    other.metadata = {
        "runtime_context": {"tenant_id": "tenant"},
        "task_context": {"task_id": "other-task"},
    }
    runs.save(other)
    with runs.transaction() as db:
        for command_id in ["a", "b"]:
            db.add(
                AgentTaskCommandRecord(
                    command_id=command_id,
                    task_id="task",
                    run_id=first.run_id,
                    action="pause",
                    status="requested",
                    created_at=first.updated_at,
                )
            )
    monkeypatch.setattr(task_routes, "get_agent_run_repository", lambda: runs)
    monkeypatch.setattr(task_routes, "get_task_execution_repository", lambda: queue)

    def forbid_per_row_read(*args, **kwargs):
        pytest.fail("task list read a run or command separately")

    with monkeypatch.context() as listing:
        listing.setattr(SQLAlchemyAgentRunRepository, "get", forbid_per_row_read)
        listing.setattr(SQLAlchemyAgentRunRepository, "latest_task_control", forbid_per_row_read)
        response = task_routes.list_agent_tasks(
            limit=200,
            include_archived=False,
            principal=AgentPrincipal(user_id="owner", tenant_id="tenant"),
        )
    tasks = {task["task_id"]: task for task in response["data"]}
    assert tasks["task"]["control_command"]["command_id"] == "b"
    assert tasks["other-task"]["control_command"] is None
    assert tasks["other-task"]["active_run"]["run_id"] == other.run_id

    mapped = []
    original = runs._record_to_run

    def record_decode(row):
        mapped.append(row.run_id)
        return original(row)

    monkeypatch.setattr(runs, "_record_to_run", record_decode)
    assert [run.run_id for run in runs.list_task_runs(user_id="owner", task_id="task")] == [
        first.run_id
    ]
    assert mapped == [first.run_id]


def test_snapshot_leaves_a_caller_connection_reusable(state_book):
    runs, _, run = state_book
    with runs.storage_identity().connect() as connection:
        factory = sessionmaker(bind=connection)
        reader = SQLAlchemyAgentRunRepository(session_factory=factory, auto_create=False)
        queue = SQLAlchemyTaskExecutionRepository(session_factory=factory, auto_create=False)
        for _ in range(2):
            with task_state_snapshot(reader, queue) as (view, _):
                assert view.get(run.run_id).status == "running"
            assert not connection.in_transaction()


async def _public_task_views(runs, queue, monkeypatch, task_id):
    from app.fastapi_routes.domains.agent import task_routes
    from app.infrastructure.auth.agent_principal import AgentPrincipal

    monkeypatch.setattr(task_routes, "get_agent_run_repository", lambda: runs)
    monkeypatch.setattr(task_routes, "get_task_execution_repository", lambda: queue)
    monkeypatch.setattr(task_routes, "_BACKFILL_DONE", task_routes._TaskViewCache(60))
    monkeypatch.setattr(task_routes, "_SNAPSHOTS", task_routes._TaskViewCache(1))
    principal = AgentPrincipal(user_id="owner", tenant_id="tenant")
    listing = task_routes.list_agent_tasks(limit=20, include_archived=True, principal=principal)
    assert listing["success"] is True
    # Use the real detail default, including history lookup. A list-only view
    # would hide legacy task keys absent from the historical run index.
    detail = task_routes._read_task_envelope(runs, task_id, principal)
    assert detail["success"] is True

    async def authorize():
        return True

    stream = await task_routes.stream_agent_tasks(
        once=True, principal=principal, authorize=authorize
    )
    chunks = [chunk async for chunk in stream.body_iterator]
    encoded = "".join(chunk.decode() if isinstance(chunk, bytes) else chunk for chunk in chunks)
    event = next(block for block in encoded.split("\n\n") if "event: task.snapshot\n" in block)
    snapshot = json.loads(event.split("data: ", 1)[1])
    return (
        {item["task_id"]: item for item in listing["data"]},
        detail["data"],
        {item["task_id"]: item for item in snapshot},
    )


def _stored_task_facts(factory):
    with factory() as db:
        return {
            model.__tablename__: [
                tuple(getattr(row, column.name) for column in model.__table__.columns)
                for row in db.query(model).order_by(*model.__table__.primary_key).all()
            ]
            for model in (AgentTaskRecord, AgentRunRecord, AgentTaskExecutionRecord)
        }


@pytest.mark.parametrize(
    "case, expected",
    [
        ("live", None),
        (
            "expired",
            {"code": "worker_lease_expired", "confirmed": False, "source": "diagnostic"},
        ),
        (
            "stalled",
            {"code": "progress_stalled", "confirmed": False, "source": "diagnostic"},
        ),
        ("timed_out", {"code": "timeout", "confirmed": True, "source": "queue"}),
    ],
)
def test_task_detail_exposes_timeout_observation_without_writing(
    state_book, monkeypatch, case, expected
):
    from datetime import UTC, datetime, timedelta

    from app.fastapi_routes.domains.agent import task_routes
    from app.infrastructure.auth.agent_principal import AgentPrincipal

    runs, queue, run = state_book
    factory = runs._session_factory
    now = datetime.now(UTC)
    past = (now - timedelta(minutes=20)).isoformat()
    with factory.begin() as db:
        row = db.get(AgentTaskExecutionRecord, run.run_id)
        if case == "expired":
            row.lease_expires_at = past
        elif case == "stalled":
            record = db.get(AgentRunRecord, run.run_id)
            payload = json.loads(record.payload_json)
            payload["updated_at"] = past
            record.updated_at = past
            record.payload_json = json.dumps(payload)
        elif case == "timed_out":
            row.state = "timed_out"
            row.lease_owner = row.lease_expires_at = row.heartbeat_at = None
            row.finished_at = now.isoformat()
            row.last_error_code = "timeout"
    monkeypatch.setattr(task_routes, "get_task_execution_repository", lambda: queue)
    before = _stored_task_facts(factory)
    principal = AgentPrincipal(user_id="owner", tenant_id="tenant")
    detail = task_routes._read_task_envelope(runs, "task", principal)
    assert detail["success"] is True
    assert detail["data"]["timeout_observation"] == expected
    denied = task_routes._read_task_envelope(
        runs, "task", AgentPrincipal(user_id="owner", tenant_id="other")
    )
    assert denied.status_code == 404
    assert _stored_task_facts(factory) == before


@pytest.mark.asyncio
async def test_legacy_task_dimensions_preserve_approval_across_task_views(
    admission_sessions, monkeypatch
):
    factory = admission_sessions
    runs = SQLAlchemyAgentRunRepository(session_factory=factory)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=factory)
    pending = AgentRun(
        user_id="owner",
        message="Original approval",
        status="waiting_user",
        steps=[
            AgentStep(
                node_id="approval",
                tool_id="customers",
                action="create",
                risk="high",
                status="waiting_user",
            )
        ],
    )
    completed = AgentRun(user_id="owner", message="Already read", status="completed")
    archived = AgentRun(user_id="owner", message="Already archived", status="completed")
    for run, task_id in (
        (pending, "legacy-approval"),
        (completed, "legacy-read"),
        (archived, "legacy-archived"),
    ):
        run.metadata = {
            "runtime_context": {"tenant_id": "tenant"},
            "task_context": {"task_id": task_id},
        }
        runs.save(run)
    queue.enqueue_waiting_approval(pending)
    read_at = "2026-11-29T12:00:00+00:00"
    archived_at = "2026-11-29T13:00:00+00:00"
    with factory.begin() as db:
        for row in db.query(AgentTaskRecord).all():
            metadata = json.loads(row.metadata_json)
            metadata.pop("state_dimensions")
            if row.task_id != "legacy-approval":
                metadata["read_at"] = read_at
                row.attention_state = ""
            if row.task_id == "legacy-archived":
                row.archived_at = archived_at
            row.metadata_json = json.dumps(metadata)

    original = _stored_task_facts(factory)
    listed, detail, streamed = await _public_task_views(runs, queue, monkeypatch, "legacy-approval")
    assert "legacy-archived" not in streamed
    assert listed["legacy-archived"]["archived_at"] == archived_at
    for view in (listed["legacy-read"], streamed["legacy-read"], listed["legacy-archived"]):
        assert (view["attention_state"], view["unread_count"], view["metadata"]["read_at"]) == (
            "",
            0,
            read_at,
        )
    from types import SimpleNamespace

    from app.application.agent_orchestrator import run_repository, task_execution_repository
    from app.fastapi_routes.mobile_extensions import backends
    from app.fastapi_routes.mobile_extensions.routes_tasks import TaskRoutes

    monkeypatch.setattr(run_repository, "_agent_run_repository", runs)
    monkeypatch.setattr(task_execution_repository, "_task_execution_repository", queue)
    mobile = TaskRoutes(backends.task_reader, lambda: None)
    user = SimpleNamespace(id="owner", tenant_id="tenant")
    mobile_listing = await mobile.mobile_task_list(limit=20, include_archived=False, user=user)
    mobile_detail = await mobile.mobile_task_detail(task_id="legacy-approval", user=user)
    mobile_task = next(
        task for task in mobile_listing["data"]["items"] if task["task_id"] == "legacy-approval"
    )
    # Reading the upgrade projection must not migrate rows, touch timestamps,
    # acknowledge results, or alter the original run / parked queue evidence.
    assert _stored_task_facts(factory) == original
    approval_views = (
        listed["legacy-approval"],
        detail,
        streamed["legacy-approval"],
        mobile_task,
        mobile_detail["data"],
    )
    assert [
        (view["approval_status"], view["approval_required"], view["attention_state"])
        for view in approval_views
    ] == [("pending", True, "approval_required")] * len(approval_views)


@pytest.mark.asyncio
@pytest.mark.parametrize("mismatch", ["tenant", "owner", "task"])
async def test_legacy_task_projection_does_not_borrow_foreign_approval(
    admission_sessions, mismatch, monkeypatch
):
    factory = admission_sessions
    runs = SQLAlchemyAgentRunRepository(session_factory=factory)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=factory)
    original = AgentRun(user_id="owner", message="Original task")
    original.metadata = {
        "runtime_context": {"tenant_id": "tenant"},
        "task_context": {"task_id": "legacy"},
    }
    foreign = AgentRun(
        user_id="other" if mismatch == "owner" else "owner",
        message="Unrelated approval",
        status="waiting_user",
        steps=[AgentStep("approval", "customers", "create", risk="high", status="waiting_user")],
    )
    foreign.metadata = {
        "runtime_context": {"tenant_id": "other" if mismatch == "tenant" else "tenant"},
        "task_context": {"task_id": "other" if mismatch == "task" else "legacy"},
    }
    runs.save(original)
    runs.save(foreign)
    queue.enqueue_waiting_approval(foreign)
    with factory.begin() as db:
        row = (
            db.query(AgentTaskRecord)
            .filter_by(task_id="legacy", user_id="owner", tenant_id="tenant")
            .one()
        )
        metadata = json.loads(row.metadata_json)
        metadata.pop("state_dimensions")
        row.metadata_json = json.dumps(metadata)
        row.active_run_id = foreign.run_id
        before = (row.metadata_json, row.updated_at)
    listed, detail, streamed = await _public_task_views(runs, queue, monkeypatch, "legacy")
    for view in (listed["legacy"], detail, streamed["legacy"]):
        assert view["approval_status"] == "unknown"
        assert view["approval_required"] is False
        assert view["metadata"]["state_dimensions"] == {}
        assert view["active_run"] is None
        assert view["execution"] is None
        assert view["capabilities"] == {}
    with factory() as db:
        row = (
            db.query(AgentTaskRecord)
            .filter_by(task_id="legacy", user_id="owner", tenant_id="tenant")
            .one()
        )
        assert (row.metadata_json, row.updated_at) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("identity_layout", ["runtime_context", "run_id"])
async def test_legacy_task_projection_uses_the_original_saved_identity_rules(
    admission_sessions, identity_layout, monkeypatch
):
    factory = admission_sessions
    runs = SQLAlchemyAgentRunRepository(session_factory=factory)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=factory)
    run = AgentRun(
        user_id="owner",
        message="Older saved task identity",
        status="waiting_user",
        steps=[AgentStep("approval", "customers", "create", risk="high", status="waiting_user")],
    )
    run.metadata = {"runtime_context": {"tenant_id": "tenant"}}
    if identity_layout == "runtime_context":
        run.metadata["runtime_context"]["task_id"] = "older-runtime-task"
    runs.save(run)
    with factory.begin() as db:
        row = db.query(AgentTaskRecord).one()
        task_id = row.task_id
        metadata = json.loads(row.metadata_json)
        metadata["state_dimensions"] = {"execution_status": "waiting_user"}
        row.metadata_json = json.dumps(metadata)
    queue.enqueue_waiting_approval(run)
    listed, detail, streamed = await _public_task_views(runs, queue, monkeypatch, task_id)
    for view in (listed[task_id], detail, streamed[task_id]):
        assert view["approval_status"] == "pending"
        assert view["approval_required"] is True
    assert detail["active_run"]["run_id"] == listed[task_id]["active_run"]["run_id"] == run.run_id
    # Verified current runs are deliberately omitted from compact SSE, not rejected.
    assert "active_run" not in streamed[task_id]
    assert streamed[task_id]["runs"] == []
    assert streamed[task_id]["capabilities"] == {}
    assert streamed[task_id]["active_run_id"] == run.run_id
    assert runs.get(run.run_id).metadata.get("task_context") is None
    with factory() as db:
        assert json.loads(db.query(AgentTaskRecord).one().metadata_json) == metadata


@pytest.mark.asyncio
@pytest.mark.parametrize("queue_state", ["unknown", "failed"])
async def test_legacy_current_queue_is_read_alongside_indexed_history(
    admission_sessions, monkeypatch, queue_state
):
    factory = admission_sessions
    runs = SQLAlchemyAgentRunRepository(session_factory=factory)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=factory)
    task_id = "mixed-history"
    earlier = AgentRun(user_id="owner", message="Earlier indexed attempt", status="queued")
    earlier.metadata = {
        "runtime_context": {"tenant_id": "tenant"},
        "task_context": {"task_id": task_id, "attempt": 1},
    }
    current = AgentRun(user_id="owner", message="Current legacy attempt", status="queued")
    current.metadata = {
        "runtime_context": {"tenant_id": "tenant", "task_id": task_id, "task_attempt": 2}
    }
    for run, state in ((earlier, "failed"), (current, queue_state)):
        runs.save(run)
        queue.enqueue(run)
        claim = queue.claim("worker", lease_seconds=60, run_id=run.run_id, tenant_id="tenant")
        assert claim is not None
        run.status = "running"
        runs.save(run)
        stopped = queue.finish(
            run.run_id,
            "worker",
            state,
            execution_count=claim.execution_count,
            error_code="worker_incomplete_state",
        )
        assert stopped is not None and stopped.state == state
    assert [run.run_id for run in runs.list_task_runs(user_id="owner", task_id=task_id)] == [
        earlier.run_id
    ]
    assert runs.get(current.run_id).metadata.get("task_context") is None
    with factory.begin() as db:
        row = db.query(AgentTaskRecord).one()
        assert (row.active_run_id, row.attempt, row.status) == (current.run_id, 2, "running")
        metadata = json.loads(row.metadata_json)
        metadata.pop("state_dimensions")
        row.metadata_json = json.dumps(metadata)
    original = _stored_task_facts(factory)
    writes = []

    def record_write(connection, cursor, statement, parameters, context, many):
        if statement.lstrip().split()[0].upper() in {"INSERT", "UPDATE", "DELETE"}:
            writes.append(statement)

    engine = factory.kw["bind"]
    event.listen(engine, "before_cursor_execute", record_write)
    try:
        listed, detail, streamed = await _public_task_views(runs, queue, monkeypatch, task_id)
    finally:
        event.remove(engine, "before_cursor_execute", record_write)
    assert writes == []
    assert _stored_task_facts(factory) == original
    for view in (listed[task_id], streamed[task_id], detail):
        assert (view["active_run_id"], view["attempt"]) == (current.run_id, 2)
        assert (view["execution"], view["status"]) == (stopped.to_dict(), queue_state)
        assert view["execution_status"] == detail["active_run"]["execution_status"]
        assert view["delivery_status"] == detail["active_run"]["delivery_status"]
        if queue_state == "unknown":
            assert view["metadata"]["non_retryable"] is True
            assert view["metadata"]["recovery"]["state"] == "manual_reconciliation_required"
    assert detail["active_run"]["run_id"] == current.run_id
    assert detail["active_run"]["status"] == queue_state
    assert [(run["run_id"], run["status"]) for run in detail["runs"]] == [
        (earlier.run_id, "failed")
    ]


def test_complete_task_dimensions_do_not_add_run_reads(admission_sessions):
    factory = admission_sessions
    runs = SQLAlchemyAgentRunRepository(session_factory=factory)
    run = AgentRun(user_id="owner", message="Current projection")
    run.metadata = {
        "runtime_context": {"tenant_id": "tenant"},
        "task_context": {"task_id": "current"},
    }
    runs.save(run)
    statements = []

    def record_query(connection, cursor, statement, parameters, context, many):
        statements.append(statement.lower())

    engine = factory.kw["bind"]
    event.listen(engine, "before_cursor_execute", record_query)
    try:
        task = runs.get_task(user_id="owner", tenant_id="tenant", task_id="current")
        listed = runs.list_tasks(user_id="owner", tenant_id="tenant")
    finally:
        event.remove(engine, "before_cursor_execute", record_query)
    assert task.metadata["state_dimensions"] == listed[0].metadata["state_dimensions"]
    assert not any("from agent_runs" in statement for statement in statements)


@pytest.mark.parametrize("new_status", ["running", "completed"])
def test_task_archive_applies_only_to_the_observed_attempt(
    admission_sessions, monkeypatch, new_status
):
    from app.application.agent_orchestrator import AgentOrchestrator
    from app.fastapi_routes.domains.agent import task_routes
    from app.infrastructure.auth.agent_principal import AgentPrincipal

    runs = SQLAlchemyAgentRunRepository(session_factory=admission_sessions)
    task_id = "retry-before-archive"
    principal = AgentPrincipal(user_id="owner", tenant_id="tenant")
    scope = {"user_id": principal.user_id, "tenant_id": principal.tenant_id, "task_id": task_id}

    def attempt(number, status):
        return AgentRun(
            user_id=principal.user_id,
            message=task_id,
            status=status,
            metadata={
                "runtime_context": {"tenant_id": principal.tenant_id},
                "task_context": {"task_id": task_id, "attempt": number},
            },
        )

    runs.save(attempt(1, "completed"))
    retried = attempt(2, new_status)
    orchestrator = AgentOrchestrator(repository=runs)
    archive = orchestrator.archive_task

    def retry_then_archive(**kwargs):
        runs.save(retried)
        return archive(**kwargs)

    monkeypatch.setattr(task_routes, "AgentOrchestrator", lambda: orchestrator)
    monkeypatch.setattr(orchestrator, "archive_task", retry_then_archive)
    response = task_routes.archive_agent_task(task_id, principal=principal)
    current = runs.get_task(**scope)
    assert (current.active_run_id, current.attempt, current.archived_at) == (retried.run_id, 2, "")
    assert response.status_code == 409

    if new_status == "completed":
        monkeypatch.setattr(orchestrator, "archive_task", archive)
        fresh = task_routes.archive_agent_task(task_id, principal=principal)
        assert fresh["data"]["archived_at"] == runs.get_task(**scope).archived_at
        assert fresh["data"]["archived_at"]


def test_one_run_lookup_for_a_full_mobile_page(state_book, admission_sessions):
    runs, queue, run = state_book
    statements = []
    engine = admission_sessions.kw["bind"]

    def trace(_conn, _cursor, statement, _parameters, _context, _many):
        if (
            AgentRunRecord.__tablename__.lower() in statement.lower()
            and statement.lstrip().upper().startswith("SELECT")
        ):
            statements.append(statement)

    with task_state_snapshot(runs, queue) as (reader, _):
        event.listen(engine, "before_cursor_execute", trace)
        try:
            ids = [run.run_id] + [f"missing-{i}" for i in range(199)]
            assert set(reader.get_many(ids)) == {run.run_id}
            assert reader.get_many([]) == {}
        finally:
            event.remove(engine, "before_cursor_execute", trace)
    assert len(statements) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["user_id", "tenant_id", "task_id"])
async def test_native_task_and_run_views_only_project_their_own_queue_receipt(
    state_book, monkeypatch, field
):
    from app.application.agent_orchestrator import run_repository, task_execution_repository
    from app.fastapi_routes.domains.agent import agent_routes, route_support, task_routes
    from app.infrastructure.auth.agent_principal import AgentPrincipal

    runs, queue, run = state_book
    monkeypatch.setattr(run_repository, "_agent_run_repository", runs)
    monkeypatch.setattr(task_execution_repository, "_task_execution_repository", queue)
    viewer = AgentPrincipal(user_id=run.user_id, tenant_id="tenant")
    with runs.transaction() as db:
        row = db.get(AgentTaskExecutionRecord, run.run_id)
        setattr(row, field, "unrelated")
        row.state = "failed"

    original = _stored_task_facts(runs._session_factory)
    listing, detail, stream = await _public_task_views(runs, queue, monkeypatch, "task")
    for task in (listing["task"], detail, stream["task"]):
        assert task["status"] == "running"
        assert task["execution"] is None
    assert detail["active_run"]["status"] == detail["runs"][0]["status"] == "running"
    response = route_support.run_response(run, principal=viewer)
    assert response["data"]["status"] == "running" and "execution" not in response
    assert agent_routes.list_agent_runs(limit=1, principal=viewer)["data"][0]["status"] == "running"
    progress = task_routes.get_agent_task_runtime(principal=viewer)["data"]["progress"]
    assert (progress["active_count"], progress["attention_count"]) == (1, 0)
    assert _stored_task_facts(runs._session_factory) == original


@pytest.mark.parametrize("action", ["pause", "cancel", "resume"])
def test_noop_control_after_run_completion_preserves_live_worker_lease(
    state_book, monkeypatch, action
):
    from app.application.agent_orchestrator import run_repository, task_execution_repository
    from app.fastapi_routes.domains.agent import agent_routes
    from app.infrastructure.auth.agent_principal import AgentPrincipal

    runs, queue, run = state_book
    monkeypatch.setattr(run_repository, "_agent_run_repository", runs)
    monkeypatch.setattr(task_execution_repository, "_task_execution_repository", queue)
    run.status = "completed"
    runs.save(run)
    before = queue.get(run.run_id)
    assert before.state == "running" and before.lease_owner == "worker"
    response = agent_routes._control_agent_run(
        run.run_id, action=action, principal=AgentPrincipal(user_id="owner", tenant_id="tenant")
    )
    assert response.status_code == 200
    assert json.loads(response.body)["execution"] == before.to_dict()
    assert queue.get(run.run_id) == before
    assert queue.finish(run.run_id, "worker", "succeeded", execution_count=before.execution_count)


def test_runtime_overview_uses_stored_progress_without_loading_active_run_payloads(
    state_book, monkeypatch
):
    from app.fastapi_routes.domains.agent.task_routes import _task_progress_overview
    from app.infrastructure.auth.agent_principal import AgentPrincipal

    runs, queue, run = state_book
    viewer = AgentPrincipal(user_id="owner", tenant_id="tenant")
    task = runs.get_task(user_id="owner", task_id="task", tenant_id="tenant")
    monkeypatch.setattr(runs, "get_many", lambda *_: pytest.fail("unneeded run payload read"))
    progress = _task_progress_overview([task], runs, queue, viewer)
    assert progress["active_count"] == progress["task_count"] == 1
    assert progress["attention_count"] == 0
