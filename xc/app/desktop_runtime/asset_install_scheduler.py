"""Consume durable paid-asset install commands on an authenticated desktop."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import HTTPException

from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)
INSTALL_ERRORS: tuple[type[Exception], ...] = (HTTPException, ValueError, *RECOVERABLE_ERRORS)

_INITIAL_DELAY_SECONDS = 8
_DEFAULT_INTERVAL_SECONDS = 30
_task: asyncio.Task | None = None
_stop_event: asyncio.Event | None = None


def _enabled() -> bool:
    raw = (os.environ.get("XCAGI_ASSET_INSTALL_AUTO_PULL") or "1").strip().lower()
    return raw not in {"0", "false", "off", "no"}


def _interval_seconds() -> int:
    try:
        return max(
            10,
            int(os.environ.get("XCAGI_ASSET_INSTALL_POLL_SECONDS") or _DEFAULT_INTERVAL_SECONDS),
        )
    except ValueError:
        return _DEFAULT_INTERVAL_SECONDS


def _bearer(token: str) -> str:
    value = str(token or "").strip()
    return value if value.lower().startswith("bearer ") else f"Bearer {value}"


def _receipt_directory() -> Path:
    from app.utils.path_io.path_utils import get_app_data_dir

    directory = Path(get_app_data_dir()) / "asset-install-receipts"
    if directory.is_symlink():
        raise OSError("invalid asset installation receipt directory")
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    return directory


def _command_identity(
    command: dict[str, Any], command_id: int, installation_id: str
) -> dict[str, Any]:
    asset = command.get("asset")
    if not isinstance(asset, dict):
        raise ValueError("missing asset in claimed command")
    identity = {
        "command_id": command_id,
        "installation_id": installation_id,
        "purchase_id": command.get("purchase_id"),
        "catalog_id": command.get("catalog_id"),
        "pkg_id": str(asset.get("pkg_id") or "").strip(),
        "version": str(asset.get("version") or "").strip(),
        "sha256": str(asset.get("sha256") or "").strip().lower(),
    }
    if (
        type(command.get("id")) is not int
        or command["id"] != command_id
        or command.get("installation_id") != installation_id
        or any(
            type(identity[key]) is not int or identity[key] <= 0
            for key in ("purchase_id", "catalog_id")
        )
        or not identity["pkg_id"]
        or not identity["version"]
        or not re.fullmatch(r"[0-9a-f]{64}", identity["sha256"])
    ):
        raise ValueError("claimed asset command identity is incomplete or changed")
    return identity


def _receipt_path(directory: Path, market: str, installation_id: str, command_id: int) -> Path:
    digest = hashlib.sha256(
        json.dumps([market, installation_id, command_id], separators=(",", ":")).encode()
    ).hexdigest()
    path = directory / (digest + ".json")
    if path.is_symlink():
        raise OSError("invalid asset installation receipt path")
    return path


def _acknowledged(response: Any) -> bool:
    return (
        isinstance(response, dict)
        and not response.get("__proxy_error__")
        and (response.get("ok") is True or response.get("success") is True)
        and response.get("ok") is not False
        and response.get("success") is not False
    )


def _recover_installed(identity: dict[str, Any]) -> dict[str, Any] | None:
    """Only the existing signed local install proof can resolve a crashed mutation."""
    from app.infrastructure.mods.install_receipts import read_verified_install

    proof = read_verified_install(identity["pkg_id"])
    if (
        not proof
        or proof.get("owner_scope") != ""
        or proof.get("package_version") != identity["version"]
        or proof.get("package_sha256") != identity["sha256"]
    ):
        return None
    return {
        "installation_id": identity["installation_id"],
        "status": "installed",
        "installed_mod_id": identity["pkg_id"],
        "installed_version": identity["version"],
        "error": "",
        "result": {"recovered_verified_install": True},
    }


async def _settle_claim(
    command: dict[str, Any],
    *,
    command_id: int,
    installation_id: str,
    token: str,
    market: str,
) -> dict[str, Any] | None:
    """Keep the original effect and result through transport loss and process restart."""
    from app.application.market_account import _proxy_json
    from app.fastapi_routes.mod_store_routes import _install_from_catalog
    from app.infrastructure.mods.publication_state import read_receipt, write_receipt
    from app.infrastructure.mods.state_lock import state_lock

    identity = _command_identity(command, command_id, installation_id)
    directory = _receipt_directory()
    path = _receipt_path(directory, market, installation_id, command_id)
    with state_lock(directory):
        saved = read_receipt(path) if path.exists() else None
        if path.exists() and (not saved or saved.get("identity") != identity):
            raise ValueError("original asset receipt identity cannot be reconciled")
        if command.get("status") == "installed":
            path.unlink(missing_ok=True)
            return {"command_id": command_id, "status": "installed", "reported": True}
        if command.get("status") != "claimed":
            raise ValueError("asset command is not claimed by this installation")
        if saved is not None:
            if saved.get("phase") == "result" and isinstance(saved.get("result"), dict):
                result_body = saved["result"]
                if (
                    result_body.get("installation_id") != installation_id
                    or result_body.get("status") not in {"installed", "failed"}
                    or (
                        result_body["status"] == "installed"
                        and (
                            result_body.get("installed_mod_id") != identity["pkg_id"]
                            or result_body.get("installed_version") != identity["version"]
                        )
                    )
                ):
                    raise ValueError("original installation result is inconsistent")
            elif saved.get("phase") == "installing":
                result_body = _recover_installed(identity)
                if result_body is None:
                    logger.warning("asset command %s has an unresolved local install", command_id)
                    return {"command_id": command_id, "status": "unknown", "reported": False}
            else:
                raise ValueError("invalid asset installation receipt state")
        else:
            # Freeze the server-authorized identity before changing local state.
            asset = command["asset"]
            if not str(asset.get("download_path") or "").strip():
                raise ValueError("claimed asset command is missing its download grant")
            write_receipt(path, {"identity": identity, "phase": "installing"})
            try:
                result = await _install_from_catalog(
                    identity["pkg_id"],
                    identity["version"],
                    activate=True,
                    authorization=_bearer(token),
                    download_path=str(asset["download_path"]),
                    expected_sha256=identity["sha256"],
                )
                data = result.model_dump() if hasattr(result, "model_dump") else dict(result)
                ok = data.get("success") is True
                result_body = {
                    "installation_id": installation_id,
                    "status": "installed" if ok else "failed",
                    "installed_mod_id": identity["pkg_id"] if ok else "",
                    "installed_version": identity["version"] if ok else "",
                    "error": "" if ok else str(data.get("message") or "安装失败"),
                    "result": data,
                }
            except INSTALL_ERRORS as exc:
                logger.warning("asset install command %s failed: %s", command_id, exc)
                result_body = {
                    "installation_id": installation_id,
                    "status": "failed",
                    "installed_mod_id": "",
                    "installed_version": "",
                    "error": str(exc),
                    "result": {},
                }
        write_receipt(path, {"identity": identity, "phase": "result", "result": result_body})
        completed = await _proxy_json(
            "POST",
            f"/api/asset-installations/commands/{command_id}/result",
            json_body=result_body,
            authorization=token,
            return_error_payload=True,
            timeout=12.0,
            retries=2,
        )
        reported = _acknowledged(completed)
        if reported:
            path.unlink(missing_ok=True)
        return {"command_id": command_id, "status": result_body["status"], "reported": reported}


async def poll_asset_install_commands_once(
    stop_event: asyncio.Event | None = None,
) -> dict[str, Any]:
    from app.application.desktop_delivery_receipt import desktop_installation_id
    from app.application.market_account import _proxy_json, latest_session_market_token
    from app.desktop_runtime.desktop_runtime_paths import is_desktop_mode
    from app.infrastructure.market_bridge.settings import _market_api_base_url

    if not is_desktop_mode():
        return {"processed": 0, "reason": "not_desktop"}
    token = str(latest_session_market_token() or "").strip()
    if not token:
        return {"processed": 0, "reason": "market_login_required"}
    installation_id = desktop_installation_id()
    market = _market_api_base_url().rstrip("/")
    encoded_installation_id = quote(installation_id, safe="")
    payload = await _proxy_json(
        "GET",
        f"/api/asset-installations/commands?installation_id={encoded_installation_id}&pending_only=true&limit=10",
        authorization=token,
        return_error_payload=True,
        timeout=12.0,
        retries=2,
    )
    if not isinstance(payload, dict) or payload.get("__proxy_error__"):
        return {"processed": 0, "reason": "market_unavailable"}
    items_value = payload.get("items")
    rows: list[Any] = items_value if isinstance(items_value, list) else []
    outcomes: list[dict[str, Any]] = []
    for raw in rows:
        if stop_event is not None and stop_event.is_set():
            break
        if not isinstance(raw, dict):
            continue
        raw_id = raw.get("id")
        if type(raw_id) not in {int, str}:
            continue
        try:
            command_id = int(raw_id)
        except ValueError:
            logger.warning("ignoring malformed asset installation command id")
            continue
        if command_id <= 0:
            continue
        try:
            claimed = await _proxy_json(
                "POST",
                f"/api/asset-installations/commands/{command_id}/claim",
                json_body={"installation_id": installation_id},
                authorization=token,
                return_error_payload=True,
                timeout=12.0,
                retries=2,
            )
            if not _acknowledged(claimed) or not isinstance(claimed.get("command"), dict):
                continue
            outcome = await _settle_claim(
                claimed["command"],
                command_id=command_id,
                installation_id=installation_id,
                token=token,
                market=market,
            )
            if outcome is not None:
                outcomes.append(outcome)
        except INSTALL_ERRORS as exc:
            logger.warning("asset command %s remains unsettled: %s", command_id, exc)
    return {"processed": len(outcomes), "installation_id": installation_id, "outcomes": outcomes}


async def _run(stop_event: asyncio.Event) -> None:
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=_INITIAL_DELAY_SECONDS)
        return
    except TimeoutError:
        pass
    while not stop_event.is_set():
        try:
            result = await poll_asset_install_commands_once(stop_event)
            if int(result.get("processed") or 0):
                logger.info("asset install commands consumed: %s", result)
        except RECOVERABLE_ERRORS as exc:
            logger.warning("asset install command poll failed: %s", exc)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=_interval_seconds())
        except TimeoutError:
            continue


def start_asset_install_scheduler() -> None:
    global _task, _stop_event
    if not _enabled() or "PYTEST_CURRENT_TEST" in os.environ:
        return
    from app.desktop_runtime.desktop_runtime_paths import is_desktop_mode

    if not is_desktop_mode():
        return
    if _task is not None and not _task.done():
        return
    _stop_event = asyncio.Event()
    _task = asyncio.create_task(_run(_stop_event), name="xcagi-asset-install")


async def stop_asset_install_scheduler() -> None:
    global _task, _stop_event
    if _stop_event is not None:
        _stop_event.set()
    if _task is not None:
        try:
            await asyncio.wait_for(asyncio.shield(_task), timeout=5.0)
        except TimeoutError:
            # Do not interrupt publication between local install and remote receipt.
            # Retain the handle so a second scheduler cannot take over prematurely.
            logger.warning("asset install worker still settling its current command")
            return
    _task = None
    _stop_event = None


__all__ = [
    "poll_asset_install_commands_once",
    "start_asset_install_scheduler",
    "stop_asset_install_scheduler",
]
