"""Real package metadata → health and login receipt, using only isolated fixture paths."""

from __future__ import annotations

import json
import runpy
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.build_identity import build_identity, verified_source_sha

SHA = "70da5cdf6ca18abc44eb5370734314ca6663fb8f"
VERSION = "1.0.0.1"


@pytest.fixture
def packaged_identity(tmp_path, monkeypatch):
    for name in (
        "XCAGI_GIT_SHA",
        "FHD_GIT_SHA",
        "GIT_SHA",
        "XCAGI_BUILD_SHA",
        "XCMAX_PRODUCT_VERSION",
        "XCAGI_VERSION",
        "APP_VERSION",
        "XCAGI_RELEASE_ID",
        "XCAGI_DESKTOP_RESOURCES",
    ):
        monkeypatch.delenv(name, raising=False)
    resources = tmp_path / "XCAGI.app" / "Contents" / "Resources"
    internal = resources / "backend" / "_internal"
    internal.mkdir(parents=True)
    monkeypatch.setenv("FHD_DEPLOY_ROOT", str(internal))
    generator = (
        Path(__file__).resolve().parents[1] / "scripts/package/generate-desktop-build-info.py"
    )
    runpy.run_path(str(generator))["write_build_info"](
        version=VERSION, git_sha=SHA, output=resources / "build-info.json"
    )
    return resources


def test_electron_resources_metadata_appears_in_real_health_route(
    packaged_identity, tmp_path, monkeypatch
):
    from app.fastapi_routes.mounts.health import register_health_routes

    monkeypatch.setenv("XCAGI_DESKTOP_RESOURCES", str(packaged_identity))
    # A stale, user-writable metadata copy must not participate in release identity.
    user_data = tmp_path / "user-data"
    user_data.mkdir()
    (user_data / "build-info.json").write_text(json.dumps({"gitSha": "f" * 40, "version": "wrong"}))
    monkeypatch.setenv("XCAGI_DATA_DIR", str(user_data))
    monkeypatch.chdir(user_data)
    app = FastAPI()
    register_health_routes(app)
    with TestClient(app) as client:
        response = client.get("/api/health?lite=true")
    payload = response.json()
    metadata = json.loads((packaged_identity / "build-info.json").read_text())
    assert payload["git_sha"] == metadata["gitSha"] == SHA
    assert payload["release_id"] == metadata["releaseId"]
    assert payload["build"]["product_version"] == metadata["version"]
    assert payload["build"]["built_at"] == metadata["builtAt"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "receipt_mode",
    ["matching", "duplicate", "missing_receipt"] + [
        f"{mode}:{field}"
        for mode in ("missing", "mismatch")
        for field in (
            "installation_id", "channel", "platform", "target_version", "target_build_sha",
            "installed_version", "installed_build_sha", "status", "error", "source",
        )
    ],
)
async def test_normal_login_receipt_and_health_share_packaged_identity(
    packaged_identity, tmp_path, monkeypatch, receipt_mode
):
    import hashlib
    import platform

    from app.application.desktop_delivery_receipt import report_desktop_login_delivery_receipt

    monkeypatch.setenv("XCAGI_DESKTOP_RESOURCES", str(packaged_identity))
    user_data = tmp_path / "user-data"
    user_data.mkdir()
    (user_data / "installation-id").write_text("isolated-installation-00001")
    monkeypatch.setenv("XCAGI_DATA_DIR", str(user_data))
    monkeypatch.setenv("XCAGI_UPDATE_CHANNEL", "stable")
    # Build the authoritative receipt independently of the submitted body. Echoing
    # the request would also accept an incorrectly constructed installation receipt.
    expected = {
        "installation_id": "isolated-installation-00001",
        "channel": "stable",
        "platform": (platform.system() or platform.platform()).lower()[:32],
        "target_version": VERSION,
        "target_build_sha": SHA,
        "installed_version": VERSION,
        "installed_build_sha": SHA,
        "status": "installed",
        "error": "",
        "source": "desktop_login",
    }
    if receipt_mode == "missing_receipt":
        response = {"ok": True}
    else:
        receipt = expected.copy()
        if ":" in receipt_mode:
            mode, field = receipt_mode.split(":", 1)
            if mode == "missing":
                receipt.pop(field)
            else:
                receipt[field] = "unexpected-value"
        response = {"ok": True, "duplicate": receipt_mode == "duplicate", "receipt": receipt}

    proxy = AsyncMock(return_value=response)
    monkeypatch.setattr("app.application.market_account._proxy_json", proxy)
    result = await report_desktop_login_delivery_receipt("fixture-market-token")
    if receipt_mode in {"matching", "duplicate"}:
        assert result == {
            "reported": True, "duplicate": receipt_mode == "duplicate", "source": "desktop_login",
        }
    else:
        assert result == {"reported": False, "reason": "market_receipt_unverified"}
    identity = build_identity()
    assert identity["git_sha"] == SHA
    assert identity["product_version"] == VERSION
    key = hashlib.sha256(
        json.dumps(expected, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    proxy.assert_awaited_once_with(
        "POST", "/api/update-installations/receipts",
        json_body={**expected, "idempotency_key": key},
        authorization="fixture-market-token", return_error_payload=True, timeout=10.0, retries=2,
    )


@pytest.mark.parametrize("subdirectory", ["", "_internal", "xcagi-backend"])
@pytest.mark.parametrize("executable", ["xcagi-backend", "xcagi-backend.exe"])
def test_frozen_backend_without_electron_env_uses_adjacent_resources(
    packaged_identity, monkeypatch, subdirectory, executable
):
    binary = packaged_identity / "backend" / subdirectory / executable
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(binary))
    assert build_identity()["git_sha"] == SHA


def test_existing_server_stamp_and_environment_priority_remain(packaged_identity, monkeypatch):
    monkeypatch.setenv("XCAGI_DESKTOP_RESOURCES", str(packaged_identity))
    stamp = packaged_identity / "backend/_internal/.build-identity.json"
    stamp.write_text(
        json.dumps({"git_sha": "a" * 40, "version": "2.0.0.0", "built_at": "server-stamp"})
    )
    identity = build_identity()
    assert identity["git_sha"] == "a" * 40
    assert identity["built_at"] == "server-stamp"
    monkeypatch.setenv("GIT_SHA", "b" * 40)
    monkeypatch.setenv("FHD_GIT_SHA", "c" * 40)
    monkeypatch.setenv("XCAGI_GIT_SHA", "d" * 40)
    monkeypatch.setenv("XCMAX_PRODUCT_VERSION", "3.0.0.0")
    assert build_identity()["git_sha"] == "d" * 40
    assert build_identity()["product_version"] == "3.0.0.0"


def test_explicit_identity_override_keeps_desktop_release_id_consistent(
    packaged_identity, monkeypatch
):
    monkeypatch.setenv("XCAGI_DESKTOP_RESOURCES", str(packaged_identity))
    monkeypatch.setenv("XCAGI_GIT_SHA", "a" * 40)
    monkeypatch.setenv("XCMAX_PRODUCT_VERSION", "2.0.0.0")
    assert build_identity()["release_id"] == "xcagi-2.0.0.0-" + "a" * 40
    monkeypatch.setenv("XCAGI_RELEASE_ID", "explicit-release")
    assert build_identity()["release_id"] == "explicit-release"


def test_development_does_not_read_checked_in_desktop_metadata(packaged_identity, monkeypatch):
    monkeypatch.setattr("app.build_identity._local_git_sha", lambda: "e" * 40)
    monkeypatch.chdir(packaged_identity)
    assert build_identity()["git_sha"] == "e" * 40
    assert build_identity()["product_version"] == ""


@pytest.mark.parametrize(
    "contents",
    [
        "not-json",
        "[]",
        '{"gitSha":"short","version":"1.0.0.1"}',
        json.dumps({"gitSha": SHA, "version": VERSION, "releaseId": "different-sha"}),
        json.dumps({"gitSha": SHA, "version": {"invalid": True}}),
    ],
)
def test_invalid_packaged_metadata_cannot_fall_back_to_host_checkout(
    packaged_identity, monkeypatch, contents
):
    (packaged_identity / "build-info.json").write_text(contents)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(packaged_identity / "backend/xcagi-backend"))
    run = AsyncMock(side_effect=AssertionError("frozen identity must not call host git"))
    monkeypatch.setattr("app.build_identity.subprocess.run", run)
    assert build_identity()["git_sha"] == ""
    run.assert_not_called()


def test_legacy_backend_location_and_build_sha_alias(packaged_identity, monkeypatch):
    (packaged_identity / "build-info.json").unlink()
    (packaged_identity / "backend/build-info.json").write_text(
        json.dumps({"buildSha": SHA, "version": VERSION, "builtAt": "legacy-timestamp"})
    )
    monkeypatch.setenv("XCAGI_DESKTOP_RESOURCES", str(packaged_identity))
    identity = build_identity()
    assert identity["git_sha"] == SHA
    assert identity["built_at"] == "legacy-timestamp"


def test_runtime_identity_cannot_reuse_stale_environment_after_package_upgrade(
    packaged_identity, monkeypatch
):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(packaged_identity / "backend/xcagi-backend"))
    assert verified_source_sha() == SHA
    monkeypatch.setenv("GIT_SHA", "a" * 40)
    assert build_identity()["git_sha"] == "a" * 40  # Existing display compatibility is retained.
    with pytest.raises(ValueError, match="conflicts"):
        verified_source_sha()


def test_runtime_identity_uses_this_executable_and_ignores_another_resources_override(
    packaged_identity, monkeypatch, tmp_path
):
    other = tmp_path / "other-package"
    other.mkdir()
    (other / "build-info.json").write_text(json.dumps({"gitSha": "a" * 40, "version": VERSION}))
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(packaged_identity / "backend/xcagi-backend.exe"))
    monkeypatch.setenv("XCAGI_DESKTOP_RESOURCES", str(other))
    assert build_identity()["git_sha"] == "a" * 40
    assert verified_source_sha() == SHA


def test_runtime_identity_uses_built_container_stamp_without_git(monkeypatch, tmp_path):
    from app import build_identity as identity_module

    source = tmp_path / "container-app"
    (source / "app").mkdir(parents=True)
    (source / ".build-identity.json").write_text(json.dumps({"git_sha": SHA}))
    monkeypatch.setattr(identity_module, "__file__", str(source / "app/build_identity.py"))
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    for name in ("XCAGI_GIT_SHA", "FHD_GIT_SHA", "GIT_SHA"):
        monkeypatch.delenv(name, raising=False)
    assert verified_source_sha() == SHA
    monkeypatch.setenv("XCAGI_GIT_SHA", "a" * 40)
    with pytest.raises(ValueError, match="conflicts"):
        verified_source_sha()
    (source / ".build-identity.json").unlink()
    with pytest.raises(ValueError, match="unavailable"):
        verified_source_sha()


def test_managed_desktop_receipt_binds_current_frozen_binary(packaged_identity, monkeypatch):
    import hashlib
    from uuid import uuid4

    from app import desktop_deployment_identity as desktop
    from app.build_identity import verified_autonomy_deployment_binding

    binary = packaged_identity / "backend" / "xcagi-backend"
    binary.write_bytes(b"packaged binary")
    monkeypatch.setattr(sys, "platform", "darwin")
    archive = packaged_identity / "app.asar"
    archive.write_bytes(b"Electron archive")
    machine = str(uuid4())
    receipt = {
        "schema": "xcagi.deployment/managed-desktop-v2",
        "status": "installed",
        "platform": sys.platform,
        "source_sha": SHA,
        "backend_path": str(binary),
        "backend_file_id": str(binary.stat().st_ino),
        "backend_volume_id": str(binary.stat().st_dev),
        "machine_sha256": hashlib.sha256(machine.encode("ascii")).hexdigest(),
        "release_artifact_sha256": "b" * 64,
        "backend_sha256": hashlib.sha256(binary.read_bytes()).hexdigest(),
        "installation_tree_sha256": desktop.installation_tree_sha256(binary, sys.platform),
    }
    raw = json.dumps(receipt).encode()
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(binary))
    monkeypatch.setattr(desktop, "_managed_installation", lambda: (raw, machine))
    assert verified_autonomy_deployment_binding() == {
        "source_sha": SHA,
        "release_artifact_sha256": "b" * 64,
        "deployment_receipt_sha256": hashlib.sha256(raw).hexdigest(),
    }
    for field in (
        "schema",
        "status",
        "platform",
        "source_sha",
        "backend_path",
        "backend_file_id",
        "backend_volume_id",
        "machine_sha256",
        "release_artifact_sha256",
        "backend_sha256",
        "installation_tree_sha256",
    ):
        raw = json.dumps({**receipt, field: "other"}).encode()
        with pytest.raises(ValueError):
            verified_autonomy_deployment_binding()
    raw = json.dumps({**receipt, "schema": "xcagi.deployment/managed-desktop-v1"}).encode()
    with pytest.raises(ValueError):
        verified_autonomy_deployment_binding()
    raw = json.dumps(receipt).encode()
    archive.write_bytes(b"modified archive")
    with pytest.raises(ValueError, match="installation tree differs"):
        verified_autonomy_deployment_binding()


@pytest.mark.parametrize("platform", ["darwin", "win32"])
def test_complete_installation_digest_covers_resources_and_hidden_entries(tmp_path, platform):
    from app.desktop_installation_tree import installation_tree_sha256

    root = tmp_path / ("XCAGI.app" if platform == "darwin" else "XCAGI")
    resources = root / "Contents" / "Resources" if platform == "darwin" else root / "resources"
    backend = resources / "backend"
    backend.mkdir(parents=True)
    binary = backend / ("xcagi-backend" if platform == "darwin" else "xcagi-backend.exe")
    binary.write_bytes(b"backend")
    original = installation_tree_sha256(binary, platform)
    (tmp_path / "user-data").write_text("external state")
    assert installation_tree_sha256(binary, platform) == original
    for sibling in (backend / ".sidecar", resources / "app.asar", root / "app-runtime.dll"):
        sibling.write_bytes(b"first")
        with_file = installation_tree_sha256(binary, platform)
        sibling.write_bytes(b"other")
        assert installation_tree_sha256(binary, platform) not in (original, with_file)
        sibling.unlink()
    assert installation_tree_sha256(binary, platform) == original


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX links and FIFOs")
def test_framework_aliases_are_verified_inside_the_installed_app(
    packaged_identity, tmp_path, monkeypatch
):
    import os

    from app import desktop_installation_tree as tree

    binary = packaged_identity / "backend" / "xcagi-backend"
    binary.write_bytes(b"backend")
    framework = packaged_identity.parent / "Frameworks" / "Electron Framework.framework"
    version = framework / "Versions" / "A"
    version.mkdir(parents=True)
    (version / "Electron Framework").write_bytes(b"native")
    (framework / "Versions" / "Current").symlink_to("A")
    (framework / "Electron Framework").symlink_to("Versions/Current/Electron Framework")
    original = tree.installation_tree_sha256(binary, "darwin")
    (version / "Electron Framework").write_bytes(b"update")
    assert tree.installation_tree_sha256(binary, "darwin") != original
    link = framework / "extra"
    for target in ("extra", "missing", "../../../../../external", str(tmp_path), "."):
        link.symlink_to(target)
        with pytest.raises(ValueError):
            tree.installation_tree_sha256(binary, "darwin")
        link.unlink()
    outside = tmp_path / "outside"
    outside.write_bytes(b"not part of installation")
    os.link(outside, link)
    with pytest.raises(ValueError):
        tree.installation_tree_sha256(binary, "darwin")
    link.unlink()
    os.mkfifo(link)
    with pytest.raises(ValueError):
        tree.installation_tree_sha256(binary, "darwin")
    link.unlink()
    with monkeypatch.context() as limits:
        limits.setattr(tree, "_MAX_BYTES", 1)
        with pytest.raises(ValueError, match="byte limit"):
            tree.installation_tree_sha256(binary, "darwin")
    monkeypatch.setattr(tree, "_MAX_ENTRIES", 2)
    with pytest.raises(ValueError, match="verification limits"):
        tree.installation_tree_sha256(binary, "darwin")


def test_during_scan_sidecar_change_is_rejected(tmp_path, monkeypatch):
    from app import desktop_installation_tree as tree

    backend = tmp_path / "resources" / "backend"
    backend.mkdir(parents=True)
    binary = backend / "xcagi-backend.exe"
    binary.write_bytes(b"backend")
    real_hash = tree._hash_file

    def replace_after_read(path, info):
        result = real_hash(path, info)
        path.write_bytes(b"replacement with different size")
        return result

    monkeypatch.setattr(tree, "_hash_file", replace_after_read)
    with pytest.raises(ValueError, match="changed during verification"):
        tree.installation_tree_sha256(binary, "win32")
