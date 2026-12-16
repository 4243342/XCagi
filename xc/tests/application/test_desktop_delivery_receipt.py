from __future__ import annotations

from contextlib import ExitStack
from unittest.mock import AsyncMock, Mock, patch

import pytest
from fastapi import BackgroundTasks, HTTPException
from fastapi.responses import JSONResponse

from app.application.desktop_delivery_receipt import (
    desktop_installation_id,
    report_desktop_login_delivery_receipt,
)


def test_desktop_installation_id_prefers_electron_identity(tmp_path, monkeypatch):
    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path))
    (tmp_path / "installation-id").write_text(
        "37793b37f088431583f1b275f844d680\n", encoding="utf-8"
    )

    assert desktop_installation_id() == "37793b37f088431583f1b275f844d680"


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", [None, b"bad", b"\xff\xfe", b"electron-install-0001\n"])
async def test_login_receipt_installation_identity_recovery(tmp_path, monkeypatch, raw):
    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path))
    path = tmp_path / "installation-id"
    if raw is not None:
        path.write_bytes(raw)
    legacy = Mock(return_value="legacy-device-00001")
    monkeypatch.setattr("app.application.desktop_delivery_receipt.get_stable_device_id", legacy)

    async def respond(*args, json_body, **kwargs):
        return {"ok": True, "receipt": {
            key: value for key, value in json_body.items() if key != "idempotency_key"
        }}

    proxy = AsyncMock(side_effect=respond)
    monkeypatch.setattr("app.application.market_account._proxy_json", proxy)
    result = await report_desktop_login_delivery_receipt("market-token")
    assert (path.read_bytes() if path.exists() else None) == raw
    if raw == b"\xff\xfe":
        assert result == {"reported": False, "reason": "installation_identity_invalid_encoding"}
        legacy.assert_not_called()
        proxy.assert_not_awaited()
        # Simulate the existing Electron identity recovery, without changing it here.
        path.write_text("electron-repaired-0001\n", encoding="utf-8")
        assert (await report_desktop_login_delivery_receipt("market-token"))["reported"] is True
        assert proxy.call_args.kwargs["json_body"]["installation_id"] == "electron-repaired-0001"
    else:
        assert result["reported"] is True
        expected = "electron-install-0001" if raw == b"electron-install-0001\n" else "legacy-device-00001"
        assert proxy.call_args.kwargs["json_body"]["installation_id"] == expected


@pytest.mark.asyncio
async def test_login_reports_idempotent_desktop_install_receipt(tmp_path, monkeypatch):
    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("XCAGI_VERSION", "1.0.0.1")
    monkeypatch.setenv("XCAGI_BUILD_SHA", "a" * 40)
    (tmp_path / "installation-id").write_text("external-device-00000001\n", encoding="utf-8")
    async def respond(*args, json_body, **kwargs):
        receipt = {key: value for key, value in json_body.items() if key != "idempotency_key"}
        return {"ok": True, "duplicate": False, "receipt": receipt}

    proxy = AsyncMock(side_effect=respond)
    monkeypatch.setattr("app.application.market_account._proxy_json", proxy)

    result = await report_desktop_login_delivery_receipt("market-token")

    assert result == {"reported": True, "duplicate": False, "source": "desktop_login"}
    _, path = proxy.call_args.args
    body = proxy.call_args.kwargs["json_body"]
    assert path == "/api/update-installations/receipts"
    assert proxy.call_args.kwargs["authorization"] == "market-token"
    assert body == {
        "installation_id": "external-device-00000001",
        "idempotency_key": body["idempotency_key"],
        "channel": "stable",
        "platform": body["platform"],
        "target_version": "1.0.0.1",
        "target_build_sha": "a" * 40,
        "installed_version": "1.0.0.1",
        "installed_build_sha": "a" * 40,
        "status": "installed",
        "error": "",
        "source": "desktop_login",
    }
    assert len(body["idempotency_key"]) == 64


@pytest.mark.asyncio
async def test_login_receipt_replay_is_bound_to_version_build_and_channel(monkeypatch):
    monkeypatch.setattr(
        "app.application.desktop_delivery_receipt.desktop_installation_id",
        lambda: "fixture-device-00001",
    )
    monkeypatch.setenv("XCAGI_VERSION", "1.0.0.8")
    monkeypatch.setenv("XCAGI_BUILD_SHA", "a" * 40)
    monkeypatch.delenv("XCAGI_UPDATE_CHANNEL", raising=False)
    ledger = {}

    async def respond(*args, json_body, **kwargs):
        key = json_body["idempotency_key"]
        duplicate = key in ledger
        receipt = {field: value for field, value in json_body.items() if field != "idempotency_key"}
        return {"ok": True, "duplicate": duplicate, "receipt": ledger.setdefault(key, receipt)}

    monkeypatch.setattr("app.application.market_account._proxy_json", respond)
    assert (await report_desktop_login_delivery_receipt("token"))["reported"] is True
    assert (await report_desktop_login_delivery_receipt("token"))["duplicate"] is True

    monkeypatch.setenv("XCAGI_VERSION", "1.0.0.9")
    monkeypatch.setenv("XCAGI_BUILD_SHA", "b" * 40)
    assert await report_desktop_login_delivery_receipt("token") == {
        "reported": True, "duplicate": False, "source": "desktop_login"
    }
    assert (await report_desktop_login_delivery_receipt("token"))["duplicate"] is True
    monkeypatch.setenv("XCAGI_BUILD_SHA", "c" * 40)
    assert (await report_desktop_login_delivery_receipt("token"))["duplicate"] is False
    monkeypatch.setenv("XCAGI_UPDATE_CHANNEL", "staging")
    assert (await report_desktop_login_delivery_receipt("token"))["duplicate"] is False
    assert len(ledger) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field",
    [
        "installation_id", "channel", "platform", "target_version", "target_build_sha",
        "installed_version", "installed_build_sha", "status", "source", "error", None, "ok",
    ],
)
async def test_login_receipt_rejects_unverified_response(monkeypatch, field):
    async def respond(*args, json_body, **kwargs):
        receipt = {key: value for key, value in json_body.items() if key != "idempotency_key"}
        result = {"ok": True, "duplicate": True, "receipt": receipt}
        if field is None:
            result.pop("receipt")
        elif field == "ok":
            result.pop("ok")
        else:
            receipt[field] = "wrong"
        return result

    monkeypatch.setattr("app.application.market_account._proxy_json", respond)
    assert await report_desktop_login_delivery_receipt("token") == {
        "reported": False, "reason": "market_receipt_unverified"
    }


@pytest.mark.asyncio
async def test_login_receipt_does_not_block_without_market_token():
    assert await report_desktop_login_delivery_receipt("") == {
        "reported": False,
        "reason": "missing_market_token",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("background", [False, True])
@pytest.mark.parametrize("denied", [False, True])
@pytest.mark.parametrize(
    "retry_error", [None, HTTPException(401, "unavailable"), ConnectionError("offline")]
)
@pytest.mark.parametrize("report_error", [None, ConnectionError("offline")])
async def test_desktop_login_finalize_reports_delivery_receipt(background, denied, retry_error, report_error):
    from app.application.enterprise_login_finalize import finalize_enterprise_login

    receipt = {"reported": True, "duplicate": False, "source": "desktop_login"}
    tasks = BackgroundTasks() if background else None
    flow = "app.application.enterprise_login_flow."
    market = "app.application.market_account."
    values = {
        market + "save_session_market_token": None,
        flow + "extract_market_user_blob": {"id": 29, "username": "SUNBIRD"},
        flow + "company_brand_from_user_blob": "SUNBIRD",
        flow + "bind_tenant_for_login": {"tenant_id": None, "tenant_name": "SUNBIRD"},
        "app.application.tenant_rbac_app_service.bind_verified_market_identity": None,
        flow + "_derive_and_heal_account_kind": "enterprise",
        flow + "persist_session_account_meta": None,
        "app.application.session_account_meta.persist_session_membership_tier": None,
        flow + "_reject_admin_on_desktop": {"success": False} if denied else None,
        flow + "_is_desktop_runtime": True,
    }
    with ExitStack() as stack:
        mocks = {
            path: stack.enter_context(patch(path, return_value=value))
            for path, value in values.items()
        }
        membership = stack.enter_context(
            patch(market + "fetch_market_membership_tier", new=AsyncMock(return_value="premium"))
        )
        report = stack.enter_context(
            patch(
                "app.application.desktop_delivery_receipt.report_desktop_login_delivery_receipt",
                new=AsyncMock(return_value=receipt, side_effect=report_error),
            )
        )
        retry = stack.enter_context(
            patch(
                "app.application.mod_delivery_receipt_outbox.retry_delivery_receipts_for_session",
                new=AsyncMock(return_value={}, side_effect=retry_error),
            )
        )
        result = await finalize_enterprise_login(
            result={"success": True, "user": {"id": 25}},
            session_id="session-id",
            market_result={
                "success": True,
                "token": "market-token",
                "is_enterprise": True,
                "is_market_admin": False,
            },
            account_kind="enterprise",
            username="SUNBIRD",
            sku="personal",
            background_tasks=tasks,
        )
        if background:
            membership.assert_not_awaited()
            report.assert_not_awaited()
            assert len(tasks.tasks) == (0 if denied else 2)
            sent = []

            async def send(message):
                sent.append(message)
                if message["type"] == "http.response.body":
                    membership.assert_not_awaited()
                    report.assert_not_awaited()

            await JSONResponse(result, background=tasks)({"type": "http"}, AsyncMock(), send)
            assert sent[-1]["type"] == "http.response.body"
        if denied:
            report.assert_not_awaited()
            assert result["success"] is False
        else:
            membership.assert_awaited_once_with("market-token")
            mocks[
                "app.application.session_account_meta.persist_session_membership_tier"
            ].assert_called_once_with("session-id", "premium")
            report.assert_awaited_once_with("market-token")
            retry.assert_awaited_once_with("session-id", "market-token")
            assert result["delivery_receipt"] == (
                receipt if report_error is None
                else {"reported": False, "reason": "delivery_receipt_deferred"}
            )
            assert result["success"] is True
