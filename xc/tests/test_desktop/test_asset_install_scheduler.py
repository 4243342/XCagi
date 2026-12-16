from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from app.desktop_runtime.asset_install_scheduler import poll_asset_install_commands_once
from app.fastapi_routes.mod_store_routes import ModStoreInstallResult


@pytest.mark.asyncio
async def test_desktop_claims_installs_and_reports_paid_asset_command(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("app.utils.path_io.path_utils.get_app_data_dir", lambda: str(tmp_path))
    async def proxy(method: str, path: str, **kwargs):
        if method == "GET":
            return {"items": [{"id": {}}, {"id": "bad"}, {"id": 12}]}
        if path.endswith("/claim"):
            return {
                "ok": True,
                "command": {
                    "id": 12,
                    "purchase_id": 21,
                    "catalog_id": 31,
                    "installation_id": "desktop-installation-1",
                    "status": "claimed",
                    "asset": {
                        "pkg_id": "paid-mod",
                        "version": "1.2.3",
                        "sha256": "b" * 64,
                        "download_path": (
                            "/api/asset-installations/commands/12/download"
                            "?installation_id=desktop-installation-1"
                        ),
                    }
                }
            }
        assert path.endswith("/result")
        assert kwargs["json_body"]["status"] == "installed"
        return {"ok": True}

    install = AsyncMock(
        return_value=ModStoreInstallResult(
            success=True, message="installed", data={"id": "paid-mod"}
        )
    )
    with (
        patch("app.desktop_runtime.desktop_runtime_paths.is_desktop_mode", return_value=True),
        patch(
            "app.application.desktop_delivery_receipt.desktop_installation_id",
            return_value="desktop-installation-1",
        ),
        patch(
            "app.application.market_account.latest_session_market_token",
            return_value="market-token",
        ),
        patch("app.application.market_account._proxy_json", new=proxy),
        patch("app.fastapi_routes.mod_store_routes._install_from_catalog", new=install),
    ):
        result = await poll_asset_install_commands_once()

    assert result["processed"] == 1
    assert result["outcomes"] == [{"command_id": 12, "status": "installed", "reported": True}]
    install.assert_awaited_once_with(
        "paid-mod",
        "1.2.3",
        activate=True,
        authorization="Bearer market-token",
        download_path=(
            "/api/asset-installations/commands/12/download?installation_id=desktop-installation-1"
        ),
        expected_sha256="b" * 64,
    )


@pytest.mark.asyncio
async def test_asset_install_poll_is_desktop_only() -> None:
    with patch("app.desktop_runtime.desktop_runtime_paths.is_desktop_mode", return_value=False):
        result = await poll_asset_install_commands_once()
    assert result == {"processed": 0, "reason": "not_desktop"}


@pytest.mark.asyncio
async def test_stop_does_not_cancel_inflight_install(monkeypatch):
    import asyncio

    from app.desktop_runtime import asset_install_scheduler as scheduler

    entered, finish = asyncio.Event(), asyncio.Event()

    async def install():
        entered.set()
        await finish.wait()

    worker = asyncio.create_task(install())
    await entered.wait()
    monkeypatch.setattr(scheduler, "_task", worker)
    monkeypatch.setattr(scheduler, "_stop_event", asyncio.Event())
    original_wait = asyncio.wait_for

    async def immediate_timeout(awaitable, timeout):
        return await original_wait(awaitable, timeout=0)

    try:
        with patch.object(scheduler.asyncio, "wait_for", new=immediate_timeout):
            await scheduler.stop_asset_install_scheduler()
        assert scheduler._task is worker and not worker.cancelled() and not worker.done()
    finally:
        finish.set()
        await worker


@pytest.mark.asyncio
async def test_lost_asset_result_is_replayed_without_reinstall(tmp_path, monkeypatch):
    monkeypatch.setattr("app.utils.path_io.path_utils.get_app_data_dir", lambda: str(tmp_path))
    command = {
        "id": 12, "purchase_id": 21, "catalog_id": 31,
        "installation_id": "desktop-installation-1", "status": "claimed",
        "asset": {
            "pkg_id": "paid-mod", "version": "1.2.3", "sha256": "b" * 64,
            "download_path": "/api/asset-installations/commands/12/download",
        },
    }
    reports = []

    async def proxy(method, path, **kwargs):
        if method == "GET":
            return {"items": [command]}
        if path.endswith("/claim"):
            return {"ok": True, "command": command}
        reports.append(kwargs["json_body"])
        return {"__proxy_error__": True} if len(reports) == 1 else {"ok": True}

    install = AsyncMock(return_value=ModStoreInstallResult(success=True, message="ok"))
    with (
        patch("app.desktop_runtime.desktop_runtime_paths.is_desktop_mode", return_value=True),
        patch("app.application.desktop_delivery_receipt.desktop_installation_id", return_value="desktop-installation-1"),
        patch("app.application.market_account.latest_session_market_token", return_value="market-token"),
        patch("app.infrastructure.market_bridge.settings._market_api_base_url", return_value="https://market.example"),
        patch("app.application.market_account._proxy_json", new=proxy),
        patch("app.fastapi_routes.mod_store_routes._install_from_catalog", new=install),
    ):
        first = await poll_asset_install_commands_once()
        assert first["outcomes"][0]["reported"] is False
        assert len(list((tmp_path / "asset-install-receipts").glob("*.json"))) == 1
        second = await poll_asset_install_commands_once()
        assert second["outcomes"][0]["reported"] is True
        assert not list((tmp_path / "asset-install-receipts").glob("*.json"))
    install.assert_awaited_once()
    assert reports[0] == reports[1]
