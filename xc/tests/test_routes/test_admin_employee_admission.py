"""Admin employee admission, authorization and stable request identity."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from app.application.admin_control import employee_run
from app.application.agent_orchestrator.approval_grant import authorization_scope_hash
from app.application.agent_orchestrator.run_state_dimensions import run_state_dimensions
from app.db.models.agent import AgentRunRecord, AgentTaskRecord
from app.db.models.employee_run_log import EmployeeRunLog
from app.infrastructure.auth.agent_mod_scope import validate_actor_context
from tests.fixtures.admin_employee import (
    _assert_original_employee_effect,
    _assert_permission_denial,
)
from tests.fixtures.admin_employee import admin_employee as admin_employee
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor


@pytest.mark.parametrize(
    "identity",
    [
        {},
        {"idempotency_key": None},
        {"idempotency_key": ""},
        {"idempotency_key": " "},
        {"idempotency_key": 1},
        {"idempotency_key": "x" * 161},
        {"idempotency_key": "one", "turn_id": "another"},
        {"input_data": {"idempotency_key": "untrusted-nested-key"}},
    ],
)
def test_admin_missing_or_invalid_request_key_creates_no_run_or_effect(admin_employee, identity):
    entry = admin_employee
    with entry.client() as client:
        response = client.post("/employees/clerk/execute", json={"task": "write", **identity})
    assert response.status_code == 400, response.text
    assert response.json()["error_code"] == "task_identity_required"
    assert response.json()["execution_state"] == "not_started"
    assert response.json()["success"] is response.json()["retryable"] is False
    entry.invocation.assert_not_called()
    with entry.factory() as db:
        assert db.query(AgentRunRecord).count() == db.query(AgentTaskRecord).count() == 0
        assert db.query(EmployeeRunLog).count() == 0
        assert (
            db.connection().exec_driver_sql("SELECT count(*) FROM admin_employee_effects").scalar()
            == 0
        )


@pytest.mark.parametrize("source", ["header", "turn_id"])
def test_admin_key_sources_enter_same_authenticated_admission(admin_employee, source):
    entry = admin_employee
    body = {"task": "observe effect"}
    headers = {}
    if source == "header":
        headers["Idempotency-Key"] = "same-key"
    else:
        body["turn_id"] = "same-key"
    with entry.client() as client:
        first = client.post("/employees/clerk/execute", json=body, headers=headers)
        replay = client.post("/employees/clerk/execute", json=body, headers=headers)
    assert first.status_code == replay.status_code == 200
    assert first.json()["run_id"] == replay.json()["run_id"]
    assert replay.json()["deduplicated"] is True and replay.json()["success"] is False
    assert replay.json()["execution_state"] == "unknown"
    assert replay.json()["requires_reconciliation"] is True
    assert replay.json()["retryable"] is False
    assert replay.json()["verified"] is replay.json()["independent_verified"] is False
    assert replay.json()["verification"]["accepted"] is False
    assert replay.json()["verification"]["code"] == "result_verifier_unavailable"
    context = entry.repository.get(first.json()["run_id"]).metadata["runtime_context"]
    assert validate_actor_context(context) is None
    assert context["_actor_authorization"]["session_row_id"] == entry.actor.session_row_id
    assert context["user_id"] == str(entry.actor.user_id)
    entry.invocation.assert_called_once()


def test_concurrent_admin_requests_execute_once_and_reopen_original_receipt(
    admin_employee, monkeypatch
):
    entry = admin_employee
    barrier = Barrier(2)
    publish = employee_run.publish_task_run

    def competing_publish(**kwargs):
        barrier.wait(timeout=10)
        return publish(**kwargs)

    monkeypatch.setattr(employee_run, "publish_task_run", competing_publish)

    def send(_):
        with entry.client() as client:
            return client.post("/employees/clerk/execute", json=entry.body)

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(send, range(2)))
    assert [response.status_code for response in responses] == [200, 200], [
        r.text for r in responses
    ]
    assert len({response.json()["run_id"] for response in responses}) == 1
    assert sum(response.json()["deduplicated"] for response in responses) == 1
    monkeypatch.setattr(employee_run, "publish_task_run", publish)
    with entry.client() as client:
        replay = client.post("/employees/clerk/execute", json=entry.body).json()
        read = client.get(
            "/employees/clerk/runs", params={"idempotency_key": "stable-request"}
        ).json()
    assert replay == read
    # The local adapter wrote once, but its self-reported summary is not an
    # independent business readback. Keep the exact original effect unreplayed.
    assert read["execution_state"] == "unknown" and read["success"] is False
    assert read["requires_reconciliation"] is True and read["retryable"] is False
    assert isinstance(read["employee_run_id"], int)
    assert read["agent_run_id"] == responses[0].json()["run_id"]
    original = entry.repository.get(read["run_id"])
    assert read["state_dimensions"] == run_state_dimensions(original)
    assert read["state_dimensions"]["delivery_status"] != "delivered"
    assert original.metadata["execution_authorization_scope"] == authorization_scope_hash(
        original.metadata["runtime_context"]
    )
    assert entry.invocation.call_count == 1
    with entry.factory() as db:
        assert db.query(AgentRunRecord).count() == db.query(AgentTaskRecord).count() == 1
        assert db.query(EmployeeRunLog).count() == 1
        assert (
            db.connection().exec_driver_sql("SELECT count(*) FROM admin_employee_effects").scalar()
            == 1
        )


def test_admin_marker_collision_rejects_generic_task_without_mutation(admin_employee, monkeypatch):
    from app.application.agent_orchestrator import AgentRun
    from app.application.agent_orchestrator.approval_grant import (
        authorization_scope_hash,
    )
    from app.application.agent_orchestrator.run_models import AgentStep, ToolCall
    from app.application.agent_orchestrator.task_context import apply_task_context

    entry = admin_employee
    publish = employee_run.publish_task_run
    original = {}

    def publish_after_generic_collision(**kwargs):
        context = {**kwargs["runtime_context"], "source": "unified_task_api"}
        generic = AgentRun(
            user_id=kwargs["run"].user_id,
            message="original generic task",
            status="running",
        )
        generic.metadata["runtime_context"] = context
        generic.metadata["execution_authorization_scope"] = authorization_scope_hash(context)
        apply_task_context(generic, context)
        step = AgentStep(
            "employee", "employee", "execute", params=kwargs["params"], status="running"
        )
        generic.steps = [step]
        generic.tool_calls = [
            ToolCall(
                step.step_id,
                step.node_id,
                step.tool_id,
                step.action,
                params=step.params,
            )
        ]
        created = publish(**{**kwargs, "run": generic, "runtime_context": context})
        assert not created.deduplicated
        original["run"] = entry.repository.get(generic.run_id).to_dict()
        original["task"] = entry.repository.get_task(
            user_id=generic.user_id, tenant_id="7", task_id=context["task_id"]
        ).to_dict()
        result = publish(**kwargs)
        assert result.deduplicated
        assert (
            result.run.metadata["task_request_fingerprint"]
            == kwargs["run"].metadata["task_request_fingerprint"]
        )
        return result

    monkeypatch.setattr(employee_run, "publish_task_run", publish_after_generic_collision)
    with entry.client() as client:
        response = client.post("/employees/clerk/execute", json=entry.body)
        read = client.get("/employees/clerk/runs", params={"idempotency_key": "stable-request"})
    assert response.status_code == read.status_code == 409
    assert entry.invocation.call_count == 0
    assert entry.repository.get(original["run"]["run_id"]).to_dict() == original["run"]
    assert (
        entry.repository.get_task(
            user_id="17", tenant_id="7", task_id=original["task"]["task_id"]
        ).to_dict()
        == original["task"]
    )
    with entry.factory() as db:
        assert db.query(AgentRunRecord).count() == db.query(AgentTaskRecord).count() == 1
        assert db.query(EmployeeRunLog).count() == 0
        assert (
            db.connection().exec_driver_sql("SELECT count(*) FROM admin_employee_effects").scalar()
            == 0
        )


@pytest.mark.parametrize("binding", ["current", "upstream", "legacy_missing"])
def test_atomic_publication_cannot_rebind_an_existing_authorization(admin_employee, binding):
    from app.application.agent_orchestrator import AgentOrchestrator, AgentRun
    from app.application.agent_orchestrator.approval_grant import (
        authorization_scope_hash,
    )
    from app.application.agent_orchestrator.run_models import AgentStep
    from app.application.agent_orchestrator.task_context import apply_task_context
    from app.application.agent_orchestrator.unified_task import UnifiedTaskConflictError

    entry = admin_employee
    service = AgentOrchestrator(repository=entry.repository)
    context = {**entry.actor.context, "task_id": "scope-publication"}
    params = {"employee_id": "clerk", "task": "observe effect"}

    def candidate():
        run = AgentRun(user_id="17", message="publish without dispatch", status="running")
        run.metadata["runtime_context"] = dict(context)
        apply_task_context(run, context)
        run.steps = [AgentStep("employee", "employee", "execute", params=params)]
        return run

    def publish(run):
        return employee_run.publish_task_run(
            orchestrator=service,
            run=run,
            tool_id="employee",
            action="execute",
            params=params,
            risk="high",
            idempotent=False,
            runtime_context=context,
        )

    original = candidate()
    scope = authorization_scope_hash(
        {**context, "employee_tool_allowlist": ["other"]} if binding == "upstream" else context
    )
    original.metadata["execution_authorization_scope"] = scope
    if binding == "upstream":
        # A mismatched presealed scope must fail before its first publication,
        # as well as when someone later attempts to reuse an existing task.
        with pytest.raises(UnifiedTaskConflictError):
            publish(original)
        with entry.factory() as db:
            assert db.query(AgentRunRecord).count() == db.query(AgentTaskRecord).count() == 0
        entry.invocation.assert_not_called()
        return
    assert not publish(original).deduplicated
    if binding == "legacy_missing":
        with entry.factory.begin() as db:
            record = db.get(AgentRunRecord, original.run_id)
            stored = json.loads(record.payload_json)
            stored["metadata"].pop("execution_authorization_scope")
            record.payload_json = json.dumps(stored)
        scope = None
    if binding == "current":
        replay = publish(candidate())
        assert replay.deduplicated and replay.run.run_id == original.run_id
    else:
        with pytest.raises(UnifiedTaskConflictError):
            publish(candidate())
    assert (
        entry.repository.get(original.run_id).metadata.get("execution_authorization_scope") == scope
    )
    with entry.factory() as db:
        assert db.query(AgentRunRecord).count() == db.query(AgentTaskRecord).count() == 1
    assert entry.invocation.call_count == 0


@pytest.mark.parametrize("source", ["none", "empty", "unsealed", "forged"])
@pytest.mark.parametrize(
    "tool_id,action", [("employee", "execute"), ("catalog_products_v1", "append_price")]
)
def test_atomic_publication_requires_explicit_trusted_authorization(
    admin_employee, source, tool_id, action
):
    from app.application.agent_orchestrator import AgentOrchestrator, AgentRun
    from app.application.agent_orchestrator.task_context import apply_task_context
    from app.application.agent_orchestrator.unified_task import UnifiedTaskConflictError

    entry = admin_employee
    context = {**entry.actor.context, "task_id": "unbound-publication"}
    run = AgentRun(user_id="17", message="untrusted publication", status="running")
    run.metadata["runtime_context"] = dict(context)
    apply_task_context(run, context)
    supplied = None if source == "none" else {} if source == "empty" else dict(context)
    if source == "unsealed":
        supplied.pop("_actor_authorization")
    elif source == "forged":
        supplied["_actor_authorization"] = {"user_id": 17, "tenant_id": 7}
    with pytest.raises(UnifiedTaskConflictError):
        employee_run.publish_task_run(
            orchestrator=AgentOrchestrator(repository=entry.repository),
            run=run,
            tool_id=tool_id,
            action=action,
            params={"employee_id": "clerk", "task": "observe effect"},
            risk="high",
            idempotent=False,
            runtime_context=supplied,
        )
    assert "execution_authorization_scope" not in run.metadata
    with entry.factory() as db:
        assert db.query(AgentRunRecord).count() == db.query(AgentTaskRecord).count() == 0
    assert entry.invocation.call_count == 0


@pytest.mark.parametrize("change", ["employee", "task", "input", "approval", "tier"])
def test_admin_request_key_rejects_changed_execution(admin_employee, change):
    entry = admin_employee
    with entry.client() as client:
        assert client.post("/employees/clerk/execute", json=entry.body).status_code == 200
        body, employee = dict(entry.body), "clerk"
        if change == "employee":
            employee = "other-clerk"
        elif change == "task":
            body["task"] = "different action"
        elif change == "input":
            body["input_data"] = {"value": 2}
        elif change == "tier":
            from app.db.models.user import User

            with entry.factory.begin() as db:
                db.get(User, entry.actor.user_id).tier = "free"
        else:
            body["approval_token"] = "different-token"
        response = client.post(f"/employees/{employee}/execute", json=body)
    assert response.status_code == (403 if change == "tier" else 409), response.text
    if change == "tier":
        assert response.json()["detail"] == "employee_invoke_denied"
    assert entry.invocation.call_count == 1


def test_admin_dimensions_ignore_unverified_employee_claims(admin_employee):
    entry = admin_employee
    entry.state.output["state_dimensions"] = {
        "execution_status": "completed",
        "approval_status": "approved",
        "verification_status": "passed",
        "delivery_status": "delivered",
    }
    with entry.client() as client:
        response = client.post("/employees/clerk/execute", json=entry.body)
    assert response.status_code == 200, response.text
    body = response.json()
    original = entry.repository.get(body["run_id"])
    assert body["state_dimensions"] == run_state_dimensions(original)
    assert body["state_dimensions"]["delivery_status"] != "delivered"
    assert body["state_dimensions"]["verification_status"] != "passed"
    entry.invocation.assert_called_once()


@pytest.mark.parametrize("change", ["mod_id", "employee_id", "workspace_id", "workspace_root"])
def test_admin_recovery_rechecks_full_trusted_scope(admin_employee, monkeypatch, change):
    from pathlib import Path

    from app.fastapi_routes.admin_control import employee_execution

    entry = admin_employee
    with entry.client() as client:
        first = client.post("/employees/clerk/execute", json=entry.body).json()
        original = entry.repository.get(first["run_id"]).to_dict()
        task = entry.repository.get_task(
            user_id="17", tenant_id="7", task_id=first["task_id"]
        ).to_dict()
        trusted_context = employee_execution._trusted_context
        if change == "workspace_root":
            monkeypatch.setattr(
                "app.infrastructure.workspace.workspace_root",
                lambda: Path("/new-server-root"),
            )
        else:
            monkeypatch.setattr(
                employee_execution,
                "_trusted_context",
                lambda *args: {
                    **trusted_context(*args),
                    change: "changed-trusted-scope",
                },
            )
        repeated = client.post("/employees/clerk/execute", json=entry.body)
        read = client.get("/employees/clerk/runs", params={"idempotency_key": "stable-request"})
    assert read.status_code == 409, read.text
    if repeated.status_code == 200:
        _assert_permission_denial(repeated.json())
    else:
        assert repeated.status_code == 409, repeated.text
    _assert_original_employee_effect(entry, original, task)


@pytest.mark.parametrize("can_execute", [False, True])
def test_admin_first_admission_requires_registered_execution_permission(
    admin_employee, trusted_actor, can_execute
):
    from app.db.models.user import User

    entry = admin_employee
    role_name = "enterprise_operator"
    with entry.factory.begin() as db:
        db.get(User, 17).role = role_name
    actor = trusted_actor(
        user_id=17,
        role=role_name,
        permissions=["employee.invoke", *(["employee.execute"] if can_execute else [])],
    )
    with entry.client() as client:
        response = client.post("/employees/clerk/execute", json=entry.body, headers=actor.headers)
        assert response.status_code == 200, response.text
        receipt = client.get(
            "/employees/clerk/runs",
            params={"idempotency_key": "stable-request"},
            headers=actor.headers,
        )
        assert receipt.status_code == (200 if can_execute else 404), receipt.text
        if can_execute:
            assert response.json()["execution_state"] == "unknown"
            assert response.json()["success"] is False
            assert response.json()["requires_reconciliation"] is True
            assert response.json()["run_id"] == receipt.json()["run_id"]
        else:
            _assert_permission_denial(response.json())
            assert response.json()["error_code"] == "tool_permission_denied"
    expected = int(can_execute)
    assert entry.invocation.call_count == expected
    with entry.factory() as db:
        assert db.query(AgentRunRecord).count() == db.query(AgentTaskRecord).count() == expected
        assert db.query(EmployeeRunLog).count() == expected
        assert (
            db.connection().exec_driver_sql("SELECT count(*) FROM admin_employee_effects").scalar()
            == expected
        )


def test_admin_recovery_rechecks_live_tool_permission(admin_employee, trusted_actor):
    from app.db.models.permission import Role
    from app.db.models.user import User

    entry = admin_employee
    role_name = "enterprise_operator"
    with entry.factory.begin() as db:
        db.get(User, 17).role = role_name
    actor = trusted_actor(
        user_id=17, role=role_name, permissions=["employee.invoke", "employee.execute"]
    )
    with entry.client() as client:
        response = client.post("/employees/clerk/execute", json=entry.body, headers=actor.headers)
        assert response.status_code == 200, response.text
        first = response.json()
        original = entry.repository.get(first["run_id"]).to_dict()
        task = entry.repository.get_task(
            user_id="17", tenant_id="7", task_id=first["task_id"]
        ).to_dict()
        with entry.factory.begin() as db:
            role = db.query(Role).filter_by(name=role_name).one()
            # The route remains authorized; the original tool grant is revoked.
            role.permissions[:] = [p for p in role.permissions if p.code == "employee.invoke"]
        repeated = client.post("/employees/clerk/execute", json=entry.body, headers=actor.headers)
        read = client.get(
            "/employees/clerk/runs",
            params={"idempotency_key": "stable-request"},
            headers=actor.headers,
        )
    assert repeated.status_code == 200, repeated.text
    _assert_permission_denial(repeated.json())
    assert repeated.json()["error_code"] == "tool_permission_denied"
    assert read.status_code == 409, read.text
    _assert_original_employee_effect(entry, original, task)


def test_admin_recovery_cannot_backfill_missing_historical_authorization(
    admin_employee,
):
    entry = admin_employee
    with entry.client() as client:
        first = client.post("/employees/clerk/execute", json=entry.body).json()
        historical = entry.repository.get(first["run_id"])
        del historical.metadata["execution_authorization_scope"]
        entry.repository.save(historical)
        original = entry.repository.get(first["run_id"]).to_dict()
        task = entry.repository.get_task(
            user_id="17", tenant_id="7", task_id=first["task_id"]
        ).to_dict()
        repeated = client.post("/employees/clerk/execute", json=entry.body)
        read = client.get("/employees/clerk/runs", params={"idempotency_key": "stable-request"})
    assert repeated.status_code == read.status_code == 409, (repeated.text, read.text)
    _assert_original_employee_effect(entry, original, task)


def test_employee_receipt_projection_uses_the_active_run_store(admin_employee, monkeypatch):
    # Importing this projection during employee execution must not pin a
    # temporary database after another workspace takes over the run store.
    from app.application.agent_orchestrator import run_repository
    from app.infrastructure.xiaox import receipt_projection

    assert receipt_projection.get_agent_run_repository() is admin_employee.repository
    replacement = run_repository.SQLAlchemyAgentRunRepository(
        session_factory=admin_employee.factory, auto_create=False
    )
    monkeypatch.setattr(run_repository, "_agent_run_repository", replacement)
    assert receipt_projection.get_agent_run_repository() is replacement
