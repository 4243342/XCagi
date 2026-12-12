import asyncio
import json
from unittest.mock import Mock
from uuid import uuid4

import pytest

from app.application.autonomy import maintenance_console as svc

JOB = "eaf2fd6d-c7fa-48d4-9ed0-b682ad85eca1"


@pytest.fixture
def configured(tmp_path, monkeypatch):
    monkeypatch.setenv(
        "XCAGI_RUNDECK_JOBS", json.dumps({"restart_service": JOB, "clear_logs": JOB})
    )
    monkeypatch.setenv("XCAGI_AUTONOMY_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("XCAGI_AUTONOMY_APPROVAL_LEDGER_PATH", str(tmp_path / "approval.jsonl"))
    monkeypatch.setattr(svc, "append_autonomy_audit", Mock())
    return tmp_path


@pytest.mark.parametrize(
    "item",
    [
        {"job": {"id": str(uuid4())}, "status": "running"},
        {"id": 10, "job": {"id": JOB}, "status": "succeeded"},
    ],
)
def test_cancel_rejects_foreign_or_finished_execution(configured, monkeypatch, item):
    api = Mock(return_value=item)
    monkeypatch.setattr(svc, "api", api)
    with pytest.raises(ValueError):
        svc.cancel(10, "operator")
    assert api.call_count == 1


def test_binding_change_rejects_approved_payload(configured):
    with pytest.raises(ValueError):
        svc.perform({"kind": "restart_service", "job_id": str(uuid4()), "request_id": str(uuid4())})


def test_snapshot_does_not_claim_recovery(configured, monkeypatch):
    monkeypatch.setattr(
        svc, "api", lambda *args: {"executions": [{"id": 1, "status": "succeeded"}]}
    )
    data = svc.snapshot()
    assert data["executions"][0]["recovery"] == "unverified"
    assert "token" not in json.dumps(data)


def test_unconfigured_action(configured, monkeypatch):
    perform = Mock()
    monkeypatch.setattr(svc, "perform", perform)
    with pytest.raises(ValueError):
        svc.request_run("delete_user_data", str(uuid4()), "operator")
    perform.assert_not_called()


def test_gate_precedes_service(configured, monkeypatch):
    from fastapi.responses import JSONResponse

    from app.fastapi_routes.admin_control.autonomy import AutonomyAdmin

    service = Mock()
    monkeypatch.setattr(svc, "snapshot", service)
    controller = AutonomyAdmin(
        errors=Mock(),
        gate=lambda request: JSONResponse({}, status_code=403),
        approver=lambda request: "",
        duty_health=Mock(),
    )
    response = asyncio.run(controller.admin_maintenance_tasks(Mock()))
    assert response.status_code == 403
    service.assert_not_called()


def test_missing_upstream_auth_does_not_invalidate_admin_session(monkeypatch):
    from unittest.mock import AsyncMock

    from app.fastapi_routes.admin_control.market_gateway import MarketGateway

    transport = Mock()
    transport.authorization_header.return_value = ""
    transport.resolve_authorization = AsyncMock(return_value="")
    gateway = MarketGateway(
        errors=Mock(),
        gate=lambda request: None,
        proxy=AsyncMock(),
        maintenance=AsyncMock(),
        transport=lambda: transport,
    )
    response = asyncio.run(gateway._market_admin_proxy(Mock(), "GET", "/api/ops/orchestrate/jobs"))
    assert response.status_code == 409
    assert b"upstream_auth_unavailable" in response.body
    transport.request.assert_not_called()


def test_log_cleanup_requires_review(configured, monkeypatch):
    perform = Mock()
    monkeypatch.setattr(svc, "perform", perform)
    result = svc.request_run("clear_logs", str(uuid4()), "operator")
    assert result["state"] == "pending_approval"
    perform.assert_not_called()
    record = svc.approvals.get_action_state(result["action_id"])
    assert record["payload"]["job_id"] == JOB
    assert record["payload"]["actor"] == "operator"


def test_evidence_authorizes_job_before_reading_logs(configured, monkeypatch):
    api = Mock(return_value={"job": {"id": str(uuid4())}})
    monkeypatch.setattr(svc, "api", api)
    with pytest.raises(ValueError):
        svc.execution_evidence(7)
    assert api.call_count == 1


def test_evidence_uses_rundeck_logs_without_claiming_recovery(configured, monkeypatch):
    api = Mock(
        side_effect=[
            {"id": 7, "job": {"id": JOB}, "status": "succeeded"},
            {
                "completed": True,
                "entries": [
                    {"log": "done", "node": "node-1", "stepctx": "1", "internal": "excluded"}
                ],
            },
        ]
    )
    monkeypatch.setattr(svc, "api", api)
    result = svc.execution_evidence(7)
    assert result["recovery"] == "unverified"
    assert result["entries"][0]["log"] == "done"
    assert "internal" not in result["entries"][0]
    api.assert_called_with("GET", "execution/7/output?lastlines=200")


def test_monitor_read_does_not_require_second_login_but_writes_do(monkeypatch):
    from unittest.mock import AsyncMock

    from app.fastapi_routes.admin_control.market_gateway import MarketGateway

    transport = Mock()
    transport.authorization_header.return_value = ""
    transport.resolve_authorization = AsyncMock(return_value="")
    transport.request = AsyncMock(return_value={"ok": True})
    gateway = MarketGateway(
        errors=Mock(),
        gate=lambda request: None,
        proxy=AsyncMock(),
        maintenance=AsyncMock(),
        transport=lambda: transport,
    )
    assert asyncio.run(
        gateway._market_admin_proxy(Mock(), "GET", "/api/ops/self-maintenance/status?limit=80")
    ) == {"ok": True}
    response = asyncio.run(
        gateway._market_admin_proxy(Mock(), "POST", "/api/ops/self-maintenance/run")
    )
    assert response.status_code == 409
    assert transport.request.await_count == 1


def test_remote_maintenance_command_has_one_transport_attempt(monkeypatch):
    from unittest.mock import AsyncMock

    from app.fastapi_routes.admin_control.market_gateway import MarketGateway

    transport = Mock()
    transport.authorization_header.return_value = "Bearer upstream"
    transport.request = AsyncMock(return_value={"ok": True})
    gateway = MarketGateway(
        errors=Mock(),
        gate=lambda request: None,
        proxy=AsyncMock(),
        maintenance=AsyncMock(),
        transport=lambda: transport,
    )
    asyncio.run(gateway._market_admin_proxy(Mock(), "POST", "/api/ops/self-maintenance/run"))
    assert transport.request.await_args.kwargs["retries"] == 1


@pytest.mark.parametrize(
    "upstream",
    [
        {},
        {"executions": None},
        {"executions": {}},
        [],
        {"executions": [{}]},
        {"executions": [{"id": 1, "date-started": "broken"}]},
    ],
)
def test_snapshot_rejects_an_unreadable_execution_list(configured, monkeypatch, upstream):
    from app.fastapi_routes.admin_control.autonomy import AutonomyAdmin

    monkeypatch.setattr(svc, "api", Mock(return_value=upstream))
    controller = AutonomyAdmin(
        errors=Mock(),
        gate=lambda request: None,
        approver=lambda request: "admin",
        duty_health=Mock(),
    )
    response = asyncio.run(controller.admin_maintenance_tasks(Mock()))
    assert response.status_code == 502
    assert json.loads(response.body)["ok"] is False


def test_connection_timeout_is_reported_as_upstream_unavailable(configured, monkeypatch):
    from app.fastapi_routes.admin_control.autonomy import AutonomyAdmin

    api = Mock(side_effect=svc.requests.Timeout("unavailable"))
    monkeypatch.setattr(svc, "api", api)
    controller = AutonomyAdmin(
        errors=Mock(),
        gate=lambda request: None,
        approver=lambda request: "admin",
        duty_health=Mock(),
    )
    response = asyncio.run(controller.admin_maintenance_tasks(Mock()))
    assert response.status_code == 502
    assert api.call_count == 1


@pytest.mark.parametrize("operation", ["evidence", "cancel"])
@pytest.mark.parametrize("returned", [8, None, "07", True])
def test_execution_requires_original_number(configured, monkeypatch, operation, returned):
    api = Mock(return_value={"id": returned, "job": {"id": JOB}, "status": "running"})
    monkeypatch.setattr(svc, "api", api)
    with pytest.raises(svc.requests.RequestException):
        if operation == "cancel":
            svc.cancel(7, "operator")
        else:
            svc.execution_evidence(7)
    api.assert_called_once_with("GET", "execution/7")


@pytest.mark.parametrize(
    "output",
    [{}, {"entries": None}, {"entries": [None]}, {"id": 8, "entries": []}, {"entries": "bad"}],
)
def test_evidence_rejects_missing_or_mismatched_log_receipts(configured, monkeypatch, output):
    api = Mock(side_effect=[{"id": "7", "job": {"id": JOB}, "status": "running"}, output])
    monkeypatch.setattr(svc, "api", api)
    with pytest.raises(svc.requests.RequestException):
        svc.execution_evidence(7)
    assert api.call_count == 2


def test_original_empty_output_is_valid_but_not_recovery(configured, monkeypatch):
    api = Mock(side_effect=[{"id": 7, "job": {"id": JOB}}, {"id": "7", "entries": []}])
    monkeypatch.setattr(svc, "api", api)
    result = svc.execution_evidence(7)
    assert result["id"] == "7" and result["entries"] == []
    assert result["recovery"] == "unverified"
