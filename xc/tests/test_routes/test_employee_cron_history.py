"""Read-only history against the same SQL Cron, task and execution fixtures as admission."""

import json
from dataclasses import replace
from datetime import timedelta
from unittest.mock import patch

import pytest
from fastapi import Response

from app.application.agent_orchestrator import AgentOrchestrator
from app.application.employee_runtime import scheduler
from app.db.models.agent import AgentRunRecord, AgentTaskExecutionRecord, AgentTaskRecord
from app.fastapi_routes.domains.agent import task_routes
from app.infrastructure.auth.agent_principal import AgentPrincipal
from tests.application.test_employee_runtime_scheduler import _reset_scheduler as _reset_scheduler
from tests.application.test_employee_runtime_scheduler import canonical_cron as canonical_cron
from tests.fixtures.backend_ci_isolation import trusted_actors_on_engine
from tests.fixtures.task_admission import admission_sessions as admission_sessions


@pytest.fixture
def trusted_actor(monkeypatch, admission_sessions):
    with admission_sessions() as db:
        engine = db.get_bind()
    yield from trusted_actors_on_engine(engine, monkeypatch)


def test_cron_history_reopens_frozen_slots_without_dispatch(canonical_cron):
    case = canonical_cron
    first = case.invoke()["result"]
    receipts = [first]
    for _ in range(2):
        current = receipts[-1]["run_id"]
        AgentOrchestrator(repository=case.repository).reject_waiting_step(
            current, rejector=str(case.actor.user_id), reason="declined"
        )
        case.queue.resolve_approval(current, "reject", str(case.actor.user_id))
        scheduler.get_employee_cron_jobs(runtime_context=case.actor.context)
        scheduler._jobs["daily-orchestrator"].next_run_at += timedelta(days=1)
        receipts.append(case.invoke(source="cron")["result"])
    principal = AgentPrincipal(
        str(case.actor.user_id), tenant_id=str(case.actor.context["tenant_id"])
    )
    task_id = first["task_id"]
    with patch("app.application.employee_runtime.executor.execute_employee_task_local") as execute:
        response = task_routes.get_agent_task(task_id, principal)
        assert isinstance(response, dict), getattr(response, "body", None)
        detail = response["data"]
        assert detail["active_run_id"] == receipts[-1]["run_id"]
        assert {r["run_id"]: r["scheduled_for"] for r in detail["runs"]} == {
            r["run_id"]: r["scheduled_for"] for r in receipts
        }
        assert len({r["scheduled_for"] for r in detail["runs"]}) == 3
        assert detail["history_next"] == ""
        page = task_routes.get_agent_task(task_id, principal, detail["runs"][0]["run_id"])
        assert page["data"]["active_run_id"] == detail["active_run_id"]
        assert page["data"]["runs"] == detail["runs"][1:]
        snapshot = task_routes.get_agent_task_snapshot(
            task_id, Response(), principal, detail["runs"][0]["run_id"]
        )
        assert snapshot["data"]["runs"] == page["data"]["runs"]
        assert snapshot["data"]["snapshot_only"] is True
        assert snapshot["data"]["capabilities"] == {}
        history = snapshot["data"]["history_executions"]
        assert [row["run_id"] for row in history] == [r["run_id"] for r in page["data"]["runs"]]
        assert all(row["execution"] is not None for row in history)
        assert "history_executions" not in page["data"]
        assert task_routes.get_agent_task(task_id, principal, "missing").status_code == 404
        assert (
            task_routes.get_agent_task(task_id, replace(principal, user_id="other")).status_code
            == 404
        )
        assert (
            task_routes.get_agent_task(task_id, replace(principal, tenant_id="other")).status_code
            == 404
        )
        execute.assert_not_called()
    with case.actor.factory() as db:
        assert db.query(AgentRunRecord).count() == 3
        assert db.query(AgentTaskExecutionRecord).count() == 3
        assert db.query(AgentTaskRecord).count() == 1
        original = db.get(AgentRunRecord, first["run_id"])
        payload = json.loads(original.payload_json)
        payload["metadata"]["runtime_context"]["_mod_authorization"] = {"mod_id": "other"}
        original.payload_json = json.dumps(payload)
        db.commit()
    assert task_routes.get_agent_task(task_id, principal).status_code == 404
    with case.actor.factory() as db:
        original = db.get(AgentRunRecord, first["run_id"])
        payload["metadata"]["runtime_context"].pop("_mod_authorization")
        payload["metadata"]["cron_occurrence"]["scheduled_for"] = "broken"
        original.payload_json = json.dumps(payload)
        db.commit()
    assert task_routes.get_agent_task(task_id, principal).status_code == 404


def test_cron_history_page_is_bounded_and_cursor_is_scoped(canonical_cron):
    case = canonical_cron
    first = case.invoke()["result"]
    with case.actor.factory() as db:
        original = db.get(AgentTaskExecutionRecord, first["run_id"])
        scope = {
            "task_id": original.task_id,
            "user_id": original.user_id,
            "tenant_id": original.tenant_id,
        }
        for i in range(24):
            db.add(
                AgentTaskExecutionRecord(
                    **scope,
                    run_id=f"extra-{i:02}",
                    state="completed",
                    available_at=original.available_at,
                    created_at=original.created_at,
                    updated_at=original.updated_at,
                )
            )
        db.commit()
    newest, cursor = case.queue.cron_run_ids(**scope)
    oldest, end = case.queue.cron_run_ids(**scope, before=cursor)
    assert len(newest) == 20 and cursor == newest[-1]
    assert len(oldest) == 5 and end == ""
    assert len(set(newest + oldest)) == 25
    for key in scope:
        assert case.queue.cron_run_ids(**{**scope, key: "other"}, before=cursor) == ([], "")
