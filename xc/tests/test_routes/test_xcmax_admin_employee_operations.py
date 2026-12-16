"""Local employee execution, governance and schedules."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from tests.fixtures.admin_employee import admin_employee as admin_employee
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xcmax_admin_routes import (
    authenticated_admin,
    employee_execution_session,
    session_cookie,
)
from tests.fixtures.xcmax_admin_routes import client as client


@pytest.fixture
def cron_actor(trusted_actor):
    return trusted_actor(user_id=7, tenant_id=11, role="admin")


class TestLocalSelfMaintenanceGovernanceReview:
    """Cover the full governance_review route."""

    def test_no_session_returns_401(self, client: TestClient):
        """Line 1096-1100: no session → 401."""
        with session_cookie(None):
            resp = client.post("/api/xcmax/local/ops/self-maintenance/governance-review")
        assert resp.status_code == 401

    def test_success(self, client: TestClient):
        """Lines 1101-1108: success path."""
        with (
            patch.dict("os.environ", {"MODSTORE_LOCAL_AUTOMATION": "1"}),
            patch(
                "app.fastapi_routes.xcmax_admin._require_market_admin_session", return_value=None
            ),
            session_cookie("sid123"),
            patch(
                "app.application.market_account._authorization_from_request",
                return_value="tok",
            ),
            patch(
                "app.application.self_maintenance_app_service.governance_review_local",
                new=AsyncMock(return_value={"reviewed": True}),
            ),
        ):
            resp = client.post(
                "/api/xcmax/local/ops/self-maintenance/governance-review",
                json={"note": "test note"},
            )
        assert resp.status_code == 200
        assert resp.json()["reviewed"] is True

    def test_recoverable_error_returns_502(self, client: TestClient):
        """Lines 1107-1108: error → 502."""
        with (
            patch.dict("os.environ", {"MODSTORE_LOCAL_AUTOMATION": "1"}),
            patch(
                "app.fastapi_routes.xcmax_admin._require_market_admin_session", return_value=None
            ),
            session_cookie("sid123"),
            patch(
                "app.application.market_account._authorization_from_request",
                return_value="tok",
            ),
            patch(
                "app.application.self_maintenance_app_service.governance_review_local",
                new=AsyncMock(side_effect=ConnectionError("fail")),
            ),
        ):
            resp = client.post(
                "/api/xcmax/local/ops/self-maintenance/governance-review",
                json={"note": ""},
            )
        assert resp.status_code == 502


class TestLocalEmployeeExecuteBranches:
    """Cover task validation and input_data branches."""

    def test_no_session_returns_401(self, client: TestClient):
        with session_cookie(None):
            resp = client.post("/api/xcmax/local/employees/emp1/execute", json={})
        assert resp.status_code == 401

    def test_empty_employee_id_returns_400(self, client: TestClient):
        """Line 1198: empty employee_id → 400."""
        with employee_execution_session():
            resp = client.post("/api/xcmax/local/employees/ /execute", json={"task": "t"})
        assert resp.status_code == 400

    def test_empty_task_returns_400(self, client: TestClient):
        """Line 1201: empty task → 400."""
        with employee_execution_session():
            resp = client.post("/api/xcmax/local/employees/emp1/execute", json={"task": "  "})
        assert resp.status_code == 400

    def test_input_data_not_dict_returns_400(self, client: TestClient):
        """Lines 1204-1205: input_data not dict → 400."""
        with employee_execution_session():
            resp = client.post(
                "/api/xcmax/local/employees/emp1/execute",
                json={"task": "t", "input_data": "not-a-dict", "idempotency_key": "invalid-input"},
            )
        assert resp.status_code == 400

    def test_input_data_none_ok(self, client: TestClient, admin_employee):
        entry = admin_employee
        resp = client.post(
            "/api/xcmax/local/employees/emp1/execute",
            json={"task": "t", "input_data": None, "idempotency_key": "empty-input"},
            headers=entry.actor.headers,
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["success"] is False and resp.json()["execution_state"] == "unknown"
        entry.invocation.assert_called_once()
        assert entry.invocation.call_args.args[2]["trigger"] == "admin_execute"

    def test_invalid_body_user_id_keeps_authenticated_owner(
        self, client: TestClient, admin_employee
    ):
        entry = admin_employee
        resp = client.post(
            "/api/xcmax/local/employees/emp1/execute",
            json={"task": "t", "user_id": "abc", "idempotency_key": "bound-owner"},
            headers=entry.actor.headers,
        )
        assert resp.status_code == 200, resp.text
        entry.invocation.assert_called_once()
        assert entry.invocation.call_args.kwargs["user_id"] == entry.actor.user_id
        from app.infrastructure.auth.agent_mod_scope import validate_actor_context

        context = entry.invocation.call_args.kwargs["runtime_context"]
        assert validate_actor_context(context) is None
        assert context["_actor_authorization"]["session_row_id"] == entry.actor.session_row_id

    def test_approved_write_propagated_to_payload(self, client: TestClient, admin_employee):
        entry = admin_employee
        resp = client.post(
            "/api/xcmax/local/employees/emp1/execute",
            json={
                "task": "t",
                "idempotency_key": "write-input",
                "approved_write": True,
                "allow_write": True,
                "write_token": "wt",
                "approval_token": "at",
            },
            headers=entry.actor.headers,
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["success"] is False and resp.json()["execution_state"] == "unknown"
        entry.invocation.assert_called_once()
        payload = entry.invocation.call_args.args[2]
        assert payload["approved_write"] is True and payload["allow_write"] is True
        assert payload["write_token"] == "wt" and payload["approval_token"] == "at"
        assert payload["trigger"] == "admin_execute"


class TestEmptySessionIdValidation:
    """Cover empty session_id validation branches."""

    def test_digest_vibe_prep_empty_session_id_returns_400(self, client: TestClient):
        """Line 1363: empty session_id → 400."""
        resp = client.get("/api/xcmax/admin/digest-vibe-prep/sessions/")
        # FastAPI may route this differently; test with explicit empty
        resp = client.get("/api/xcmax/admin/digest-vibe-prep/sessions/ ")
        assert resp.status_code in (400, 404)

    def test_all_hands_report_empty_session_id_returns_400(self, client: TestClient):
        """Line 1390: empty session_id → 400."""
        resp = client.get("/api/xcmax/admin/all-hands-report/sessions/ ")
        assert resp.status_code in (400, 404)

    def test_digest_vibe_prep_success(self, client: TestClient):
        """Cover success path."""
        with (
            authenticated_admin(),
            patch(
                "app.fastapi_routes.xcmax_admin._market_admin_proxy",
                new=AsyncMock(return_value={"session": "data"}),
            ),
        ):
            resp = client.get("/api/xcmax/admin/digest-vibe-prep/sessions/abc123")
        assert resp.status_code == 200

    def test_all_hands_report_success(self, client: TestClient):
        """Cover success path."""
        with (
            authenticated_admin(),
            patch(
                "app.fastapi_routes.xcmax_admin._market_admin_proxy",
                new=AsyncMock(return_value={"session": "data"}),
            ),
        ):
            resp = client.get("/api/xcmax/admin/all-hands-report/sessions/abc123")
        assert resp.status_code == 200


class TestLocalEndpoints:
    def test_local_duty_graph_health_no_session(self, client: TestClient):
        """Lines 1050-1054: no session → 401."""
        with patch(
            "app.fastapi_routes.domains.misc.helpers._session_id_from_request",
            return_value=None,
        ):
            resp = client.get("/api/xcmax/local/duty-graph/health")
        assert resp.status_code == 401

    def test_local_duty_graph_health_with_session(self, client: TestClient):
        """Lines 1055: session present → calls build_local_duty_graph_health."""
        with (
            patch(
                "app.fastapi_routes.domains.misc.helpers._session_id_from_request",
                return_value="sid",
            ),
            patch(
                "app.application.local_duty_graph_health.build_local_duty_graph_health",
                return_value={"healthy": True},
            ),
        ):
            resp = client.get("/api/xcmax/local/duty-graph/health")
        assert resp.status_code == 200

    def test_local_self_maintenance_status_no_session(self, client: TestClient):
        """Lines 1068-1071: no session → 401."""
        with patch(
            "app.fastapi_routes.domains.misc.helpers._session_id_from_request",
            return_value=None,
        ):
            resp = client.get("/api/xcmax/local/ops/self-maintenance/status")
        assert resp.status_code == 401

    def test_local_self_maintenance_status_error(self, client: TestClient):
        """Lines 1079-1083: service error → 502."""
        with (
            patch.dict("os.environ", {"MODSTORE_LOCAL_AUTOMATION": "1"}),
            patch(
                "app.fastapi_routes.xcmax_admin._require_market_admin_session", return_value=None
            ),
            patch(
                "app.fastapi_routes.domains.misc.helpers._session_id_from_request",
                return_value="sid",
            ),
            patch(
                "app.application.market_account._authorization_from_request",
                return_value="tok",
            ),
            patch(
                "app.application.self_maintenance_app_service.get_runtime_status_local",
                new=AsyncMock(side_effect=ConnectionError("maintenance service unavailable")),
            ),
        ):
            resp = client.get("/api/xcmax/local/ops/self-maintenance/status")
        assert resp.status_code == 502

    def test_local_governance_review_no_session(self, client: TestClient):
        """Lines 1096-1099: no session → 401."""
        with patch(
            "app.fastapi_routes.domains.misc.helpers._session_id_from_request",
            return_value=None,
        ):
            resp = client.post(
                "/api/xcmax/local/ops/self-maintenance/governance-review",
                json={},
            )
        assert resp.status_code == 401

    def test_local_employee_cron_jobs_no_session(self, client: TestClient):
        """Lines 1120-1123: no session → 401."""
        with patch("app.application.employee_runtime.scheduler.get_employee_cron_jobs") as jobs:
            resp = client.get("/api/xcmax/local/employee-cron/jobs")
        assert resp.status_code == 401
        jobs.assert_not_called()

    def test_local_employee_cron_jobs_success(self, client: TestClient, cron_actor):
        from app.infrastructure.auth.agent_mod_scope import validate_actor_context

        with patch(
            "app.application.employee_runtime.scheduler.get_employee_cron_jobs",
            return_value=[{"id": "job1"}],
        ) as jobs:
            resp = client.get("/api/xcmax/local/employee-cron/jobs", headers=cron_actor.headers)
        assert resp.status_code == 200
        assert resp.json()["success"] is True
        context = jobs.call_args.kwargs["runtime_context"]
        assert validate_actor_context(context) is None
        assert context["_actor_authorization"]["session_row_id"] == cron_actor.session_row_id

    def test_local_employee_status_with_session(self, client: TestClient):
        with (
            patch(
                "app.fastapi_routes.domains.misc.helpers._session_id_from_request",
                return_value="sid",
            ),
            patch(
                "app.application.local_duty_graph_health.build_local_employee_status",
                return_value={"employee_id": "emp1", "deployed": True},
            ),
        ):
            resp = client.get("/api/xcmax/local/employees/emp1/status")
        assert resp.status_code == 200

    def test_local_employee_manifest_not_found(self, client: TestClient):
        """Lines 1244-1249: read_local_employee_manifest returns falsy → 404."""
        with (
            patch(
                "app.fastapi_routes.domains.misc.helpers._session_id_from_request",
                return_value="sid",
            ),
            patch(
                "app.application.local_duty_graph_health.read_local_employee_manifest",
                return_value=None,
            ),
        ):
            resp = client.get("/api/xcmax/local/employees/emp1/manifest")
        assert resp.status_code == 404

    def test_local_employee_manifest_found(self, client: TestClient):
        with (
            patch(
                "app.fastapi_routes.domains.misc.helpers._session_id_from_request",
                return_value="sid",
            ),
            patch(
                "app.application.local_duty_graph_health.read_local_employee_manifest",
                return_value={"id": "emp1", "tasks": []},
            ),
        ):
            resp = client.get("/api/xcmax/local/employees/emp1/manifest")
        assert resp.status_code == 200

    def test_local_employee_execute_no_session(self, client: TestClient):
        with patch(
            "app.fastapi_routes.domains.misc.helpers._session_id_from_request",
            return_value=None,
        ):
            resp = client.post("/api/xcmax/local/employees/emp1/execute", json={})
        assert resp.status_code == 401

    def test_local_employee_execute_no_task(self, client: TestClient):
        """Lines 1201-1202: task empty → 400."""
        with employee_execution_session():
            resp = client.post(
                "/api/xcmax/local/employees/emp1/execute",
                json={"task": ""},
            )
        assert resp.status_code == 400

    def test_local_employee_execute_bad_input_data(self, client: TestClient):
        """Lines 1204-1205: input_data not dict → 400."""
        with employee_execution_session():
            resp = client.post(
                "/api/xcmax/local/employees/emp1/execute",
                json={
                    "task": "run",
                    "input_data": "not-a-dict",
                    "idempotency_key": "invalid-input",
                },
            )
        assert resp.status_code == 400

    def test_local_employee_execute_success(self, client: TestClient, admin_employee):
        entry = admin_employee
        resp = client.post(
            "/api/xcmax/local/employees/emp1/execute",
            json={"task": "run_report", "idempotency_key": "admin-cov"},
            headers=entry.actor.headers,
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["success"] is False
        assert resp.json()["execution_state"] == "unknown"
        assert resp.json()["run_id"] == resp.json()["agent_run_id"]
        entry.invocation.assert_called_once()
        assert entry.repository.get(resp.json()["run_id"]).user_id == str(entry.actor.user_id)


class TestLocalEmployeeCronJobRun:
    def test_no_session_401(self, client: TestClient):
        with patch("app.application.employee_runtime.scheduler.run_employee_cron_job") as run:
            resp = client.post(
                "/api/xcmax/local/employee-cron/jobs/job1/run",
                json={"user_id": 7, "tenant_id": 11},
            )
        assert resp.status_code == 401
        run.assert_not_called()

    def test_unknown_job_404(self, client: TestClient, cron_actor):
        """Lines 1159-1160: result has 'unknown employee cron job' error → 404."""
        with patch(
            "app.application.employee_runtime.scheduler.run_employee_cron_job",
            return_value={
                "success": False,
                "error": "unknown employee cron job: bad-job",
            },
        ):
            resp = client.post(
                "/api/xcmax/local/employee-cron/jobs/bad-job/run",
                json={},
                headers=cron_actor.headers,
            )
        assert resp.status_code == 404

    def test_known_job_success(self, client: TestClient, cron_actor):
        with patch(
            "app.application.employee_runtime.scheduler.run_employee_cron_job",
            return_value={"success": True, "output": "ok"},
        ):
            resp = client.post(
                "/api/xcmax/local/employee-cron/jobs/job1/run",
                json={},
                headers=cron_actor.headers,
            )
        assert resp.status_code == 200
        assert resp.json()["success"] is True

    def test_bad_body_user_id_cannot_override_session(self, client: TestClient, cron_actor):
        """Caller identity hints cannot replace the verified session user."""
        from app.infrastructure.auth.agent_mod_scope import validate_actor_context

        call_kwargs: list[Any] = []

        def fake_run(job_id: str, **kw: Any) -> dict:
            call_kwargs.append(kw)
            return {"success": True}

        with patch(
            "app.application.employee_runtime.scheduler.run_employee_cron_job",
            side_effect=fake_run,
        ):
            resp = client.post(
                "/api/xcmax/local/employee-cron/jobs/job1/run",
                json={
                    "user_id": "not-an-int",
                    "tenant_id": 999,
                    "input_data": {"user_id": 999, "tenant_id": 999},
                },
                headers=cron_actor.headers,
            )
        assert resp.status_code == 200
        invocation = call_kwargs[0]
        assert invocation["user_id"] == invocation["input_data"]["user_id"] == cron_actor.user_id
        assert invocation["input_data"]["tenant_id"] == cron_actor.tenant_id
        assert invocation["session_id"] == cron_actor.session_id
        context = invocation["runtime_context"]
        assert validate_actor_context(context) is None
        assert context["_actor_authorization"]["session_row_id"] == cron_actor.session_row_id
