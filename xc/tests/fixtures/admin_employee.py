"""Authenticated administrator and SQL employee-run evidence for route tests."""

from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.application.admin_control.employee_run import EmployeeRunner
from app.application.agent_orchestrator import SQLAlchemyAgentRunRepository, run_repository
from app.application.employee_runtime import run_ledger
from app.db.models.agent import AgentRunRecord, AgentTaskRecord
from app.db.models.employee_run_log import EmployeeRunLog
from app.fastapi_routes.admin_control.employee_backend import (
    CanonicalEmployeeBackend,
    employee_identity,
)
from app.fastapi_routes.admin_control.employee_execution import EmployeeExecution


@pytest.fixture
def admin_employee(monkeypatch, trusted_actor):
    from collections import OrderedDict

    from app.utils.resilience import rate_limiter

    # Each case owns a new database but reuses tenant 7. Keep tool health local
    # to that case; repeated requests still share its original circuit state.
    monkeypatch.setattr(rate_limiter, "_tool_breakers", OrderedDict())
    actor = trusted_actor(user_id=17, role="admin")
    factory = actor.factory
    repository = SQLAlchemyAgentRunRepository(session_factory=factory)
    repository._ensure_schema()
    engine = factory.kw["bind"]
    with engine.begin() as db:
        db.exec_driver_sql("CREATE TABLE admin_employee_effects (employee_id TEXT, run_id TEXT)")

    @contextmanager
    def database():
        with factory() as db:
            yield db

    monkeypatch.setattr(run_ledger, "get_db", database)
    # Lazy imports retain the getter itself. Replace only its backing store so
    # later workspaces cannot keep querying this fixture's deleted SQLite file.
    monkeypatch.setattr(run_repository, "_agent_run_repository", repository)
    state = SimpleNamespace(output={"success": True, "summary": "stored effect"}, error=None)

    def execute(employee_id, task, payload, **kwargs):
        context = kwargs["runtime_context"]
        assert context["user_id"] == 17 and str(context["tenant_id"]) == "7"
        assert context["run_id"].startswith("run_")
        with engine.begin() as db:
            db.exec_driver_sql(
                "INSERT INTO admin_employee_effects VALUES (?, ?)",
                (employee_id, context["run_id"]),
            )
        if state.error is not None:
            raise state.error
        return state.output

    invocation = Mock(side_effect=execute)
    monkeypatch.setattr(
        "app.application.employee_runtime.executor.execute_employee_task_local",
        invocation,
    )
    monkeypatch.delenv("XCAGI_AGENT_TOOL_HARD_TIMEOUT_REQUIRED", raising=False)

    def client():
        service = EmployeeExecution(
            errors=Mock(),
            identity=employee_identity,
            run=EmployeeRunner(CanonicalEmployeeBackend()).run,
        )
        app = FastAPI()
        app.add_api_route(
            "/employees/{employee_id}/execute",
            service.local_employee_execute,
            methods=["POST"],
        )
        app.add_api_route(
            "/employees/{employee_id}/runs",
            service.local_employee_runs,
            methods=["GET"],
        )
        app.add_api_route(
            "/employees/{employee_id}/runs/{run_id}/decision",
            service.local_employee_decision,
            methods=["POST"],
        )
        return TestClient(app, headers=actor.headers)

    return SimpleNamespace(
        actor=actor,
        factory=factory,
        repository=repository,
        client=client,
        invocation=invocation,
        state=state,
        body={
            "task": "observe effect",
            "input_data": {"value": 1},
            "idempotency_key": "stable-request",
        },
    )


def _assert_permission_denial(result):
    assert result["success"] is False
    assert result["outcome"] == "denied"
    assert result["execution_state"] == "blocked"
    assert result["execution_status"] == "not_started"
    assert result["retryable"] is False
    assert "run_id" not in result


def _assert_original_employee_effect(entry, original, task):
    assert entry.repository.get(original["run_id"]).to_dict() == original
    assert (
        entry.repository.get_task(user_id="17", tenant_id="7", task_id=task["task_id"]).to_dict()
        == task
    )
    assert entry.invocation.call_count == 1
    with entry.factory() as db:
        assert db.query(AgentRunRecord).count() == db.query(AgentTaskRecord).count() == 1
        assert db.query(EmployeeRunLog).count() == 1
        assert (
            db.connection().exec_driver_sql("SELECT count(*) FROM admin_employee_effects").scalar()
            == 1
        )
