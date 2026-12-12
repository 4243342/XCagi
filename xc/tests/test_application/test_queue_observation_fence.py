"""A read-only observation must exclude new and already queued claimants."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.application.agent_orchestrator import AgentRun, SQLAlchemyAgentRunRepository
from tests.fixtures.task_admission import admission_sessions as admission_sessions


@pytest.mark.parametrize("already_enqueued", [False, True])
def test_observation_fence_serializes_queue_claim(admission_sessions, already_enqueued):
    from app.application.agent_orchestrator.task_execution_sql_repository import (
        SQLAlchemyTaskExecutionRepository,
        fence_unleased_observation,
    )

    runs = SQLAlchemyAgentRunRepository(session_factory=admission_sessions)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=admission_sessions)
    run = runs.save(AgentRun(user_id="observer-test", message="original", status="queued"))
    assert queue.get(run.run_id) is None
    if already_enqueued:
        queue.enqueue(run)

    started = threading.Event()

    def acquire():
        started.set()
        if not already_enqueued:
            queue.enqueue(run)
        return queue.claim("original-worker", lease_seconds=60, run_id=run.run_id)

    with ThreadPoolExecutor(max_workers=1) as pool:
        with runs.transaction() as db:
            assert fence_unleased_observation(db, run.run_id)
            claim = pool.submit(acquire)
            assert started.wait(timeout=5)
            # Existing PostgreSQL queue rows use SKIP LOCKED. A first insert
            # must wait on its parent, and SQLite still serializes writers.
            skip_locked = already_enqueued and db.get_bind().dialect.name == "postgresql"
            if skip_locked:
                assert claim.result(timeout=5) is None
                queued = queue.get(run.run_id)
                assert queued is not None and queued.state == "queued"
                assert queued.execution_count == 0 and not queued.lease_owner
            else:
                with pytest.raises(TimeoutError):
                    claim.result(timeout=0.2)
        owned = acquire() if skip_locked else claim.result(timeout=10)
    assert owned is not None and owned.execution_count == 1
    assert owned.run_id == run.run_id and owned.lease_owner == "original-worker"
    assert queue.claim("second-worker", lease_seconds=60, run_id=run.run_id) is None
    with runs.transaction() as db:
        assert not fence_unleased_observation(db, run.run_id)
    assert queue.get(run.run_id) == owned
