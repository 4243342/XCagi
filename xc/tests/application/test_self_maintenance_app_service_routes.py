"""Tests for self-maintenance local/proxy routing."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.responses import JSONResponse

from app.fastapi_routes import xcmax_admin as admin_routes
from tests.fixtures.xcmax_admin_routes import authenticated_admin
from tests.fixtures.xcmax_admin_routes import client as client


@pytest.fixture
def controller(monkeypatch):
    from app.fastapi_routes.admin_control.maintenance import SelfMaintenance

    errors = MagicMock()
    errors.recoverable.return_value = (OSError, ValueError)
    proxy = AsyncMock(return_value={"ok": True})
    gate = MagicMock(return_value=None)
    monkeypatch.delenv("MODSTORE_LOCAL_AUTOMATION", raising=False)
    return SelfMaintenance(errors=errors, proxy=proxy, gate=gate), proxy, gate


@pytest.mark.asyncio
async def test_status_alias_reads_configured_market_by_default(controller):
    service, proxy, _ = controller
    req = MagicMock()
    result = await service.local_self_maintenance_status(req, 40)
    proxy.assert_awaited_once_with(
        req, "GET", "/api/ops/self-maintenance/status?limit=40", json_body=None
    )
    assert result["control_plane"]["target"] == "market"


@pytest.mark.asyncio
async def test_explicit_local_status_passes_limit_and_provenance(controller, monkeypatch):
    service, proxy, _ = controller
    monkeypatch.setenv("MODSTORE_LOCAL_AUTOMATION", "1")
    with patch(
        "app.application.self_maintenance_app_service.get_runtime_status_local",
        new=AsyncMock(return_value={"ok": True}),
    ) as local:
        result = await service.local_self_maintenance_status(MagicMock(), 40)
    assert local.await_args.kwargs["limit"] == 40
    assert result["control_plane"]["target"] == "local"
    proxy.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method,path,fn",
    [
        ("GET", "status", "get_runtime_status_local"),
        ("POST", "run", "force_run_local"),
        ("POST", "governance-review", "governance_review_local"),
    ],
)
async def test_local_failure_never_replays_on_remote(controller, monkeypatch, method, path, fn):
    service, proxy, _ = controller
    monkeypatch.setenv("MODSTORE_LOCAL_AUTOMATION", "1")
    with patch(
        f"app.application.self_maintenance_app_service.{fn}",
        new=AsyncMock(side_effect=OSError("offline")),
    ):
        result = await service._self_maintenance_local_or_proxy(
            MagicMock(), method, f"/api/ops/self-maintenance/{path}"
        )
    assert result.status_code == 502
    proxy.assert_not_awaited()


@pytest.mark.asyncio
async def test_upstream_404_does_not_fall_back_to_another_environment(controller):
    service, proxy, _ = controller
    proxy.return_value = JSONResponse({}, status_code=404)
    with patch(
        "app.application.self_maintenance_app_service.get_runtime_status_local", new=AsyncMock()
    ) as local:
        result = await service.local_self_maintenance_status(MagicMock(), 80)
    assert result.status_code == 404
    local.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403])
async def test_admin_gate_precedes_status_and_commands(controller, status):
    service, proxy, gate = controller
    gate.return_value = JSONResponse({}, status_code=status)
    assert (await service.local_self_maintenance_status(MagicMock(), 80)).status_code == status
    assert (
        await service.local_self_maintenance_governance_review(MagicMock(), {})
    ).status_code == status
    proxy.assert_not_awaited()


@pytest.mark.asyncio
async def test_ignores_non_matching_path(controller):
    service, proxy, _ = controller
    assert (
        await service._self_maintenance_local_or_proxy(
            MagicMock(), "GET", "/api/admin/duty-graph/health"
        )
        is None
    )
    proxy.assert_not_awaited()


@pytest.mark.asyncio
async def test_market_admin_proxy_routes_yuangon_run_to_local_modstore():
    req = MagicMock()
    payload = {"dry_run": False, "force": False, "pkg_ids": ""}
    expected = {"ok": True, "onboard_summary": {"skipped": 52, "failed": 0}}
    with (
        patch(
            "app.fastapi_routes.xcmax_admin._require_market_admin_session",
            return_value=None,
        ),
        patch(
            "app.application.modstore_local_client.prefer_local_modstore",
            return_value=True,
        ),
        patch(
            "app.application.self_maintenance_app_service.run_yuangon_onboard_local",
            new=AsyncMock(return_value=expected),
        ) as mock_local,
    ):
        result = await admin_routes._market_admin_proxy(
            req,
            "POST",
            "/api/admin/yuangon-onboard/run",
            json_body=payload,
        )

    assert result == expected
    mock_local.assert_awaited_once_with(payload)


@pytest.mark.asyncio
async def test_market_admin_proxy_does_not_fallback_remote_when_local_yuangon_fails():
    req = MagicMock()
    with (
        patch(
            "app.fastapi_routes.xcmax_admin._require_market_admin_session",
            return_value=None,
        ),
        patch(
            "app.application.modstore_local_client.prefer_local_modstore",
            return_value=True,
        ),
        patch(
            "app.application.self_maintenance_app_service.run_yuangon_onboard_local",
            new=AsyncMock(side_effect=OSError("offline")),
        ),
        patch(
            "app.application.market_account._proxy_json",
            new=AsyncMock(),
        ) as mock_remote,
    ):
        result = await admin_routes._market_admin_proxy(
            req,
            "POST",
            "/api/admin/yuangon-onboard/run",
            json_body={},
        )

    assert isinstance(result, JSONResponse)
    assert result.status_code == 502
    mock_remote.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["force_run_local", "governance_review_local"])
async def test_local_command_preserves_a_rejected_caller_identity(name):
    import httpx

    from app.application import modstore_local_client, self_maintenance_app_service

    seen = []

    def endpoint(request):
        if request.method == "GET":
            return httpx.Response(200, json={"csrf_token": "csrf"})
        seen.append((request.url.path, request.headers.get("Authorization")))
        return httpx.Response(401, json={"detail": "denied"})

    with patch.object(
        modstore_local_client,
        "_async_client",
        side_effect=lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(endpoint)),
    ):
        with pytest.raises(httpx.HTTPStatusError):
            await getattr(self_maintenance_app_service, name)(authorization="Bearer caller")
    assert len(seen) == 1
    assert seen[0][1] == "Bearer caller"


def _merged_receipt(**changes):
    return {
        "status": "completed_merged",
        "run_id": "original-run",
        "policy_decision": {
            "action": "auto_merged_low_risk",
            "merge_result": {"ok": True, "merge_commit_sha": "a" * 40, **changes},
        },
    }


@pytest.mark.parametrize(
    "payload,confirmed",
    [
        (_merged_receipt(), True),
        ({"ok": True, "result": _merged_receipt(recovered=True)}, True),
        (_merged_receipt(ok=False), False),
        (_merged_receipt(merge_requested=True), False),
        (_merged_receipt(merge_commit_sha=None), False),
        (_merged_receipt(merge_commit_sha="0" * 40), False),
        (_merged_receipt(merge_commit_sha="unverified"), False),
        ({**_merged_receipt(), "status": "completed_merge_requested"}, False),
        ({**_merged_receipt(), "status": "completed_held_for_remediation"}, False),
        ({**_merged_receipt(), "policy_decision": None}, False),
        ({"ok": False, "result": _merged_receipt()}, False),
        ({"status": "completed", "run_id": "run-1"}, True),
        ({"ok": True, "result": {"status": "completed", "run_id": "run-2"}}, True),
        ({"ok": False, "result": {"status": "completed", "run_id": "run-2"}}, False),
        ({"result": {"success": False, "status": "completed", "run_id": "run-2"}}, False),
        ({"ok": True, "result": {"status": "skipped_active_lease", "run_id": "old"}}, False),
        ({"status": "failed", "run_id": "run-3"}, False),
        ({"status": "completed_with_errors", "run_id": "run-3"}, False),
        ({"status": "completed"}, False),
        ({"status": "completed", "run_id": "  "}, False),
        ({"status": "completed", "run_id": 1}, False),
        ({"ok": True}, False),
        ({"result": None}, False),
        (None, False),
    ],
)
@pytest.mark.parametrize("via_proxy", [False, True], ids=["admin", "market-proxy"])
def test_force_run_requires_confirmed_execution_receipt(
    client, monkeypatch, payload, confirmed, via_proxy
):
    monkeypatch.delenv("MODSTORE_LOCAL_AUTOMATION", raising=False)
    reason = {"reason": "test"}
    base = "/api/ops/self-maintenance/run"
    if via_proxy:
        url = "/api/xcmax/market-proxy/ops/self-maintenance/run?trace=1"
        upstream = base + "?trace=1"
    else:
        url = "/api/xcmax/admin/autonomy/self-maintenance/run"
        upstream = base
    with (
        authenticated_admin(),
        patch.object(
            admin_routes, "_market_admin_proxy", new=AsyncMock(return_value=payload)
        ) as send,
    ):
        response = client.post(url, json=reason)
    send.assert_awaited_once()
    assert send.await_args.args[1:] == ("POST", upstream)
    assert send.await_args.kwargs == {"json_body": reason}
    if confirmed:
        assert response.status_code == 200
        assert response.json() == (payload if via_proxy else {"ok": True, "result": payload})
    else:
        assert response.status_code == 409
        body = response.json()
        assert body["ok"] is False
        assert body["code"] == "maintenance_run_unconfirmed"
        assert body["result"] == payload


def test_local_proxy_checks_run_receipt_on_exact_command_only(client, monkeypatch):
    monkeypatch.setenv("MODSTORE_LOCAL_AUTOMATION", "1")
    payload = {"ok": True, "result": {"run_id": "original", "status": "skipped_active_lease"}}
    url = "/api/xcmax/market-proxy/ops/self-maintenance"
    with (
        authenticated_admin(),
        patch(
            "app.application.self_maintenance_app_service.force_run_local",
            new=AsyncMock(return_value=payload),
        ) as local,
        patch.object(admin_routes, "_market_admin_proxy", new=AsyncMock()) as remote,
    ):
        response = client.post(url + "/run?trace=1", json={"reason": "test"})
        unknown_path = client.post(url + "/unregistered/run", json={"reason": "test"})
    assert response.status_code == 409
    assert response.json()["result"] == payload
    assert unknown_path.status_code == 404
    local.assert_awaited_once()
    remote.assert_not_awaited()


@pytest.mark.parametrize("local_mode", [False, True])
def test_run_with_trailing_slash_does_not_send_command(client, monkeypatch, local_mode):
    monkeypatch.setenv("MODSTORE_LOCAL_AUTOMATION", "1" if local_mode else "0")
    with (
        authenticated_admin(),
        patch(
            "app.application.self_maintenance_app_service.force_run_local", new=AsyncMock()
        ) as local,
        patch.object(admin_routes, "_market_admin_proxy", new=AsyncMock()) as remote,
    ):
        response = client.post("/api/xcmax/market-proxy/ops/self-maintenance/run/?trace=1", json={})
    assert response.status_code == 404
    local.assert_not_awaited()
    remote.assert_not_awaited()


@pytest.mark.parametrize(
    "url",
    [
        "/api/xcmax/admin/autonomy/self-maintenance/run",
        "/api/xcmax/market-proxy/ops/self-maintenance/run",
    ],
)
@pytest.mark.parametrize(
    "status,body,expected",
    [
        (403, {"message": "denied"}, 403),
        (502, {"message": "unavailable"}, 502),
        (202, {"result": {"status": "pending", "run_id": "original"}}, 409),
        (200, {"result": {"status": "completed", "run_id": "original"}}, 200),
    ],
)
def test_force_run_checks_success_responses_and_preserves_transport_errors(
    client, monkeypatch, url, status, body, expected
):
    monkeypatch.delenv("MODSTORE_LOCAL_AUTOMATION", raising=False)
    upstream = JSONResponse(body, status_code=status)
    with (
        authenticated_admin(),
        patch.object(
            admin_routes, "_market_admin_proxy", new=AsyncMock(return_value=upstream)
        ) as send,
    ):
        response = client.post(url, json={"reason": "test"})
    send.assert_awaited_once()
    assert response.status_code == expected
    if expected == 409:
        assert response.json()["result"] == body
    else:
        assert response.json() == body
