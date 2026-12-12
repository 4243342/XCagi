"""Historical queue evidence for the existing task snapshot, never a replay command."""

from dataclasses import replace

import pytest
from fastapi import Response

from app.application.agent_orchestrator.run_diagnostic_evidence import task_history_evidence
from app.application.agent_orchestrator.run_models import AgentRun
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.task_execution_sql_repository import (
    SQLAlchemyTaskExecutionRepository,
)
from app.fastapi_routes.domains.agent import task_routes
from app.infrastructure.auth.agent_principal import AgentPrincipal
from tests.fixtures.task_admission import admission_sessions as admission_sessions


@pytest.fixture
def attempts(admission_sessions, monkeypatch):
    factory = admission_sessions
    runs = SQLAlchemyAgentRunRepository(session_factory=factory)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=factory)
    monkeypatch.setattr(task_routes, "get_agent_run_repository", lambda: runs)
    monkeypatch.setattr(task_routes, "get_task_execution_repository", lambda: queue)
    for attempt in (1, 2):
        run = runs.save(
            AgentRun(
                "u1",
                "提取历史执行记录",
                run_id=f"run_{attempt}",
                metadata={
                    "task_context": {"task_id": "history", "attempt": attempt},
                    "runtime_context": {"tenant_id": "t1"},
                },
            )
        )
        queue.enqueue(run)
        claimed = queue.claim("worker", run_id=run.run_id, lease_seconds=60)
        if attempt == 1:
            queue.finish(
                run.run_id,
                "worker",
                "failed",
                execution_count=claimed.execution_count,
                error_code="tool_timeout",
            )
            run.status = "failed"
            runs.save(run)
    return runs, queue, AgentPrincipal("u1", tenant_id="t1")


def test_retry_snapshot_keeps_failed_attempt_and_live_claim_separate(attempts, monkeypatch):
    runs, queue, viewer = attempts
    batch = SQLAlchemyTaskExecutionRepository.list_for_run_ids
    reads = []

    def counted(self, run_ids):
        reads.append(list(run_ids))
        return batch(self, run_ids)

    monkeypatch.setattr(SQLAlchemyTaskExecutionRepository, "list_for_run_ids", counted)

    def records():
        return [(runs.get(rid).to_dict(), queue.get(rid).to_dict()) for rid in ("run_1", "run_2")]

    before = records()
    for _ in range(2):
        data = task_routes.get_agent_task_snapshot("history", Response(), viewer)["data"]
        assert data["snapshot_only"] and not data["capabilities"]
        assert data["execution"]["run_id"] == "run_2"
        history = data["history_executions"]
        assert [row["run_id"] for row in history] == [row["run_id"] for row in data["runs"]]
        first, current = sorted(history, key=lambda row: row["attempt"])
        assert (first["run_id"], first["attempt"], first["run_status"]) == ("run_1", 1, "failed")
        assert first["execution"]["last_error_code"] == "tool_timeout"
        assert first["execution"]["execution_count"] == 1
        assert first["execution"]["state"] == "failed"
        assert first["execution"]["finished_at"] == before[0][1]["finished_at"]
        assert (current["run_id"], current["attempt"]) == ("run_2", 2)
        assert current["execution"]["state"] == "running"
        assert current["execution"]["execution_count"] == 1
        assert "lease_owner" not in current["execution"]
        assert "requested_by" not in current["execution"]
    assert len(reads) == 2 and all(sorted(row) == ["run_1", "run_2"] for row in reads)
    assert records() == before
    assert (
        "history_executions" not in task_routes._read_task_envelope(runs, "history", viewer)["data"]
    )


@pytest.mark.parametrize("wrong_field", ["task_id", "user_id", "tenant_id", "run_id", None])
def test_missing_or_foreign_queue_receipt_is_unknown(attempts, monkeypatch, wrong_field):
    _, _, viewer = attempts
    batch = SQLAlchemyTaskExecutionRepository.list_for_run_ids

    def altered(self, run_ids):
        rows = batch(self, run_ids)
        previous = rows.pop("run_1")
        if wrong_field:
            rows["run_1"] = replace(previous, **{wrong_field: "foreign"})
        return rows

    monkeypatch.setattr(SQLAlchemyTaskExecutionRepository, "list_for_run_ids", altered)
    result = task_routes.get_agent_task_snapshot("history", Response(), viewer)
    rows = {row["run_id"]: row for row in result["data"]["history_executions"]}
    assert rows["run_1"]["execution"] is None
    assert rows["run_2"]["execution"]["state"] == "running"


def test_unreliable_attempt_or_diagnostic_never_becomes_a_claim(attempts):
    runs, queue, _ = attempts
    task = runs.get_task(user_id="u1", tenant_id="t1", task_id="history")
    previous = runs.get("run_1")
    row = replace(queue.get("run_1"), last_error_code="private details")
    evidence = task_history_evidence(task, previous, row)
    assert evidence["execution"]["last_error_code"] == "unclassified_failure"
    assert "private details" not in str(evidence)
    for value in (None, False, True, "1", 1.5, 0, -1, 2, 3):
        previous.metadata["task_context"]["attempt"] = value
        assert task_history_evidence(task, previous, row)["execution"] is None
    active = runs.get("run_2")
    active.metadata["task_context"]["attempt"] = 1
    assert task_history_evidence(task, active, queue.get("run_2"))["execution"] is None
