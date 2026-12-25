"""Package and industry seed installation, updates, uploads and library synchronization."""

from __future__ import annotations

import asyncio
import importlib
import json
import sys
import types
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from tests.fixtures.mod_store_routes import load_store_routes, store_client
from tests.test_infrastructure.test_mod_bundle_lifecycle import bundle_library as bundle_library

store_routes = load_store_routes(market_session=True)


def assert_install_activate_setting(activate):
    with patch.object(
        store_routes,
        "_install_from_catalog",
        AsyncMock(return_value=store_routes.ModStoreInstallResult(success=True, message="ok")),
    ) as mock_install:
        with store_client() as client:
            resp = client.post(
                "/install", json={"pkg_id": "m1", "version": "1.0", "activate": activate}
            )
    assert resp.status_code == 200
    args, kwargs = mock_install.call_args
    assert kwargs.get("activate") is False


def run_sync(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


@pytest.fixture
def update_catalog(monkeypatch):
    """Keep real discovery and routing; isolate only auth and remote/local I/O."""
    from fastapi import HTTPException

    user = types.SimpleNamespace(id=7)
    rows = [{"id": "m1", "version": "2.0.0", "sha256": "a" * 64}]

    def current_user(request):
        if request.headers.get("x-session-id") != "synthetic-update-session":
            raise HTTPException(401, "login required")
        return user

    def current_owner(request, authenticated_user):
        assert authenticated_user is user
        assert request.headers["x-session-id"] == "synthetic-update-session"
        return "tenant:7"

    async def public_catalog():
        for row in rows:
            yield dict(row)

    async def market_token(request):
        assert request.headers["x-session-id"] == "synthetic-update-session"
        return "synthetic-caller-market-token"

    async def private_library(token):
        assert token == "synthetic-caller-market-token"
        return []

    for module, name, replacement in (
        ("app.infrastructure.auth.dependencies", "get_logged_in_user", current_user),
        ("app.application.tenant_workspace_prefs", "resolve_workspace_owner_id", current_owner),
        ("app.infrastructure.mods.install_receipts", "read_verified_install", lambda mid: None),
        (
            "app.application.private_mod_delivery_context",
            "_private_delivery_market_token",
            market_token,
        ),
        (
            "app.application.private_mod_delivery_artifacts",
            "fetch_private_mod_library",
            private_library,
        ),
    ):
        monkeypatch.setattr(importlib.import_module(module), name, replacement)
    monkeypatch.setattr(store_routes, "_installed_by_id", lambda: {"m1": {"version": "1.0.0"}})
    monkeypatch.setattr(store_routes, "iter_catalog_packages", public_catalog)
    return rows, {"x-session-id": "synthetic-update-session"}


class TestUploadRoute:
    def test_missing_file_returns_422(self):
        """POST /upload 无 file 字段 → 422（FastAPI 校验：file 必填）。"""
        with store_client() as client:
            resp = client.post("/upload")
        assert resp.status_code == 422

    def test_invalid_extension_returns_400(self):
        """POST /upload 非 .xcemp/.zip 文件 → 400。"""
        with store_client() as client:
            files = {"file": ("bad.txt", b"not a mod", "text/plain")}
            resp = client.post("/upload", files=files)
        assert resp.status_code == 400


    @pytest.mark.parametrize(
        "query,form,expected",
        [
            ("", {}, True),
            ("", {"activate": "false"}, False),
            ("", {"activate": "true"}, True),
            ("?activate=false", {}, False),
            ("?activate=false", {"activate": "false"}, False),
            ("?activate=true", {"activate": "false"}, None),
            ("?activate=false", {"activate": "true"}, None),
            ("", {"activate": "invalid"}, None),
        ],
    )
    def test_upload_activate_intent(self, query, form, expected):
        from app.fastapi_routes.mod_store.packages import PackageInstaller

        with (
            patch(
                "app.infrastructure.auth.dependencies.session_id_from_request",
                return_value="",
            ),
            patch.object(
                PackageInstaller,
                "upload",
                AsyncMock(
                    return_value=store_routes.ModStoreInstallResult(success=True, message="ok")
                ),
            ) as mock_upload,
            store_client() as client,
        ):
            resp = client.post(
                "/upload" + query,
                files={"file": ("synthetic.zip", b"synthetic", "application/zip")},
                data=form,
            )
        if expected is None:
            assert resp.status_code == 422
            mock_upload.assert_not_awaited()
        else:
            assert resp.status_code == 200
            assert mock_upload.await_args.args[1] is expected


class TestInstallRoute:
    def _patch_install(self):
        return patch.object(
            store_routes,
            "_install_from_catalog",
            AsyncMock(return_value=store_routes.ModStoreInstallResult(success=True, message="ok")),
        )

    def test_json_body(self):
        with self._patch_install():
            with store_client() as client:
                resp = client.post("/install", json={"pkg_id": "my-mod", "version": "1.0"})
        assert resp.status_code == 200
        assert resp.json()["success"] is True

    def test_form_body(self):
        with self._patch_install():
            with store_client() as client:
                resp = client.post("/install", data={"pkg_id": "my-mod", "version": "1.0"})
        assert resp.status_code == 200

    def test_from_package_file(self):
        with self._patch_install():
            with store_client() as client:
                resp = client.post("/install", json={"package_file": "my-mod:2.0"})
        assert resp.status_code == 200

    def test_install_request_cannot_disable_signature_verification(self):
        with self._patch_install() as mock_install:
            with store_client() as client:
                resp = client.post(
                    "/install",
                    json={
                        "pkg_id": "my-mod",
                        "version": "1.0",
                        "verify_signature": False,
                    },
                )
        assert resp.status_code == 200
        assert "verify_signature" not in mock_install.await_args.kwargs


class TestFromCatalogSignature:
    @pytest.mark.asyncio
    async def test_from_catalog_always_verifies_signature(self):
        from app.fastapi_routes.mod_store.packages import PackageInstaller

        installer = PackageInstaller(
            get_json=AsyncMock(return_value={}),
            download=AsyncMock(),
            normalize_catalog=lambda path: path,
            normalize_upload=lambda path: path,
            artifact=lambda path: "employee_pack",
            mods=MagicMock,
            employees=MagicMock,
            foundation=AsyncMock(),
            logger=MagicMock(),
        )
        installer._install = MagicMock(
            return_value=store_routes.ModStoreInstallResult(success=True, message="ok")
        )
        await installer.from_catalog("office-pack", "1.0")
        assert installer._install.call_args.kwargs["verify_signature"] is True


class TestReloadEmployeesRoute:
    def test_returns_success(self):
        old = sys.modules["app.mod_sdk.employee_runtime"].refresh_employee_pack_runtime
        sys.modules["app.mod_sdk.employee_runtime"].refresh_employee_pack_runtime = MagicMock(
            return_value={"refreshed": True}
        )
        try:
            with store_client() as client:
                resp = client.post("/reload-employees", json={"pack_id": "p1"})
        finally:
            sys.modules["app.mod_sdk.employee_runtime"].refresh_employee_pack_runtime = old
        assert resp.status_code == 200
        assert resp.json()["success"] is True


class TestUninstallRoute:
    def test_missing_mod_id_returns_400(self):
        with store_client() as client:
            resp = client.post("/uninstall", json={})
        assert resp.status_code == 400

    def test_success_json(self):
        with patch(
            "app.application.mod_uninstall.uninstall_mod_for_request",
            return_value=(True, "uninstalled"),
        ):
            with store_client() as client:
                resp = client.post("/uninstall", json={"mod_id": "m1"})
        assert resp.status_code == 200
        assert resp.json()["success"] is True


class TestUpdateRoute:
    def test_calls_install_from_catalog(self, update_catalog):
        rows, headers = update_catalog
        install_mock = AsyncMock(
            return_value=store_routes.ModStoreInstallResult(success=True, message="updated")
        )
        with patch.object(store_routes, "_install_from_catalog", install_mock):
            with store_client() as client:
                resp = client.post(
                    "/update", json={"pkg_id": "m1", "version": "2.0.0"}, headers=headers
                )
        assert resp.status_code == 200
        assert resp.json()["success"] is True
        install_mock.assert_awaited_once_with(
            "m1", "2.0.0", activate=True, expected_sha256=rows[0]["sha256"]
        )

    def test_from_package_file(self, update_catalog):
        rows, headers = update_catalog
        install_mock = AsyncMock(
            return_value=store_routes.ModStoreInstallResult(success=True, message="updated")
        )
        with patch.object(store_routes, "_install_from_catalog", install_mock):
            with store_client() as client:
                resp = client.post("/update", json={"package_file": "m1:2.0.0"}, headers=headers)
        assert resp.status_code == 200
        install_mock.assert_awaited_once_with(
            "m1", "2.0.0", activate=True, expected_sha256=rows[0]["sha256"]
        )

    def test_anonymous_cannot_install_catalog_update(self, update_catalog):
        install_mock = AsyncMock()
        with patch.object(store_routes, "_install_from_catalog", install_mock):
            with store_client() as client:
                resp = client.post("/update", json={"pkg_id": "m1", "version": "2.0.0"})
        assert resp.status_code == 401
        install_mock.assert_not_awaited()

    def test_requested_version_must_be_available_to_current_caller(self, update_catalog):
        _, headers = update_catalog
        install_mock = AsyncMock()
        with patch.object(store_routes, "_install_from_catalog", install_mock):
            with store_client() as client:
                resp = client.post(
                    "/update", json={"pkg_id": "m1", "version": "99.0.0"}, headers=headers
                )
        assert resp.status_code == 409
        install_mock.assert_not_awaited()


class TestDeletePackageRoute:
    def test_returns_not_implemented(self):
        with store_client() as client:
            resp = client.delete("/package/some-mod:1.0")
        assert resp.status_code == 200
        assert resp.json()["success"] is False


class TestRebuildIndexRoute:
    def test_returns_message(self):
        with store_client() as client:
            resp = client.post("/index/rebuild")
        assert resp.status_code == 200
        assert resp.json()["success"] is True
        assert "无需重建" in resp.json()["message"]


class TestSyncModstoreLibraryRoute:
    def _patch_sync(self, value):
        """Return a context manager that patches sync_modstore_library_to_local on _mod."""
        return patch.object(store_routes, "sync_modstore_library_to_local", value)

    def test_non_json_body_returns_400(self):
        with store_client() as client:
            resp = client.post(
                "/sync-modstore-library",
                content=b"not json",
                headers={"content-type": "application/json"},
            )
        assert resp.status_code == 400

    def test_non_dict_json_returns_400(self):
        with store_client() as client:
            resp = client.post("/sync-modstore-library", json=["list"])
        assert resp.status_code == 400

    def test_missing_token_returns_400(self):
        with store_client() as client:
            resp = client.post("/sync-modstore-library", json={"base_url": "https://x.com"})
        assert resp.status_code == 400

    def test_no_mod_ids_and_no_all_returns_400(self):
        with store_client() as client:
            resp = client.post("/sync-modstore-library", json={"token": "tok123"})
        assert resp.status_code == 400

    def test_mod_ids_as_list(self):
        sync_mock = AsyncMock(return_value={"success": True, "message": "ok", "data": {"count": 2}})
        with self._patch_sync(sync_mock):
            with store_client() as client:
                resp = client.post(
                    "/sync-modstore-library",
                    json={"token": "tok", "mod_ids": ["a", "b"]},
                )
        assert resp.status_code == 200
        assert resp.json()["success"] is True

    def test_mod_ids_as_comma_string(self):
        sync_mock = AsyncMock(return_value={"success": True, "message": "ok", "data": {}})
        with self._patch_sync(sync_mock):
            with store_client() as client:
                resp = client.post(
                    "/sync-modstore-library",
                    json={"token": "tok", "mod_ids": "a, b, c"},
                )
        assert resp.status_code == 200

    def test_all_true(self):
        sync_mock = AsyncMock(return_value={"success": True, "message": "ok", "data": None})
        with self._patch_sync(sync_mock):
            with store_client() as client:
                resp = client.post(
                    "/sync-modstore-library",
                    json={"token": "tok", "all": True},
                )
        assert resp.status_code == 200

    def test_value_error_from_sync_returns_400(self):
        with self._patch_sync(AsyncMock(side_effect=ValueError("bad value"))):
            with store_client() as client:
                resp = client.post(
                    "/sync-modstore-library",
                    json={"token": "tok", "all": True},
                )
        assert resp.status_code == 400

    def test_runtime_error_from_sync_returns_502(self):
        with self._patch_sync(AsyncMock(side_effect=RuntimeError("upstream down"))):
            with store_client() as client:
                resp = client.post(
                    "/sync-modstore-library",
                    json={"token": "tok", "all": True},
                )
        assert resp.status_code == 502

    def test_data_non_dict_becomes_none(self):
        """Branch: raw.get('data') is not dict → response data is None."""
        sync_mock = AsyncMock(return_value={"success": True, "message": "ok", "data": "string"})
        with self._patch_sync(sync_mock):
            with store_client() as client:
                resp = client.post(
                    "/sync-modstore-library",
                    json={"token": "tok", "all": True},
                )
        assert resp.status_code == 200
        assert resp.json()["data"] is None


class TestInstallFromCatalog:
    """Cover all branches of _install_from_catalog."""

    def test_host_foundation_pack_delegates_to_internal(self):
        """Branch: is_host_foundation_employee_pack=True → _install_host_foundation_internal."""
        old = sys.modules["app.mod_sdk.host_foundation"].is_host_foundation_employee_pack
        sys.modules["app.mod_sdk.host_foundation"].is_host_foundation_employee_pack = MagicMock(
            return_value=True
        )
        try:
            with patch.object(
                store_routes,
                "_install_host_foundation_internal",
                AsyncMock(
                    return_value=store_routes.ModStoreInstallResult(success=True, message="hf installed")
                ),
            ) as mock_internal:
                result = run_sync(store_routes._install_from_catalog("hf-pack", "1.0"))
            mock_internal.assert_called_once_with(edition=None)
            assert result.success is True
        finally:
            sys.modules["app.mod_sdk.host_foundation"].is_host_foundation_employee_pack = old

    def test_aux_employee_pack_ok_returns_success(self):
        """Branch: is_aux_employee_pack_mod_id=True, ok=True → return success."""
        old_aux = sys.modules["app.mod_sdk.host_foundation"].is_aux_employee_pack_mod_id
        old_seed = sys.modules[
            "app.mod_sdk.host_foundation"
        ].install_aux_employee_pack_from_repo_seed
        sys.modules["app.mod_sdk.host_foundation"].is_aux_employee_pack_mod_id = MagicMock(
            return_value=True
        )
        sys.modules[
            "app.mod_sdk.host_foundation"
        ].install_aux_employee_pack_from_repo_seed = MagicMock(return_value=(True, "aux seeded"))
        try:
            result = run_sync(store_routes._install_from_catalog("aux-pack", "1.0", activate=False))
        finally:
            sys.modules["app.mod_sdk.host_foundation"].is_aux_employee_pack_mod_id = old_aux
            sys.modules[
                "app.mod_sdk.host_foundation"
            ].install_aux_employee_pack_from_repo_seed = old_seed
        assert result.success is True
        assert result.message == "aux seeded"
        assert result.data == {"id": "aux-pack"}

    def test_aux_employee_pack_fail_falls_through_to_catalog(self):
        """Branch: is_aux_employee_pack_mod_id=True, ok=False → falls through."""
        old_aux = sys.modules["app.mod_sdk.host_foundation"].is_aux_employee_pack_mod_id
        old_seed = sys.modules[
            "app.mod_sdk.host_foundation"
        ].install_aux_employee_pack_from_repo_seed
        sys.modules["app.mod_sdk.host_foundation"].is_aux_employee_pack_mod_id = MagicMock(
            return_value=True
        )
        sys.modules[
            "app.mod_sdk.host_foundation"
        ].install_aux_employee_pack_from_repo_seed = MagicMock(return_value=(False, "seed failed"))
        try:
            with patch.object(
                store_routes, "catalog_get_json", AsyncMock(return_value={"versions": [{"version": "2.0"}]})
            ):
                with patch.object(store_routes, "catalog_download_to", AsyncMock()):
                    with patch(
                        "app.infrastructure.mods.artifact_package.peek_artifact",
                        return_value="mod",
                    ):
                        with patch(
                            "app.infrastructure.mods.mod_manager.get_mod_manager"
                        ) as mock_mgr:
                            mock_mgr.return_value.install_mod_package.return_value = (
                                True,
                                "ok",
                                None,
                            )
                            result = run_sync(
                                store_routes._install_from_catalog("aux-pack", "", activate=True)
                            )
        finally:
            sys.modules["app.mod_sdk.host_foundation"].is_aux_employee_pack_mod_id = old_aux
            sys.modules[
                "app.mod_sdk.host_foundation"
            ].install_aux_employee_pack_from_repo_seed = old_seed
        assert result.success is True

    def test_empty_pkg_id_raises_400(self):
        """Branch: not pkg_id → raise HTTPException 400."""
        with pytest.raises(HTTPException) as exc_info:
            run_sync(store_routes._install_from_catalog("", "1.0"))
        assert exc_info.value.status_code == 400
        assert "pkg_id" in exc_info.value.detail

    def test_empty_version_fetches_from_catalog_dict_row(self):
        """Branch: not version → fetch versions, rows[0] is dict."""
        with (
            patch.object(
                store_routes,
                "catalog_get_json",
                AsyncMock(return_value={"versions": [{"version": "3.5"}]}),
            ),
            patch.object(store_routes, "catalog_download_to", AsyncMock()),
            patch(
                "app.infrastructure.mods.artifact_package.peek_artifact",
                return_value="mod",
            ),
            patch("app.infrastructure.mods.mod_manager.get_mod_manager") as mock_mgr,
        ):
            mock_mgr.return_value.install_mod_package.return_value = (True, "ok", None)
            result = run_sync(store_routes._install_from_catalog("my-mod", "", activate=True))
        assert result.success is True

    def test_empty_version_fetches_from_catalog_string_row(self):
        """Branch: not version → fetch versions, rows[0] is string (not dict)."""
        with (
            patch.object(
                store_routes,
                "catalog_get_json",
                AsyncMock(return_value={"versions": ["4.0"]}),
            ),
            patch.object(store_routes, "catalog_download_to", AsyncMock()),
            patch(
                "app.infrastructure.mods.artifact_package.peek_artifact",
                return_value="mod",
            ),
            patch("app.infrastructure.mods.mod_manager.get_mod_manager") as mock_mgr,
        ):
            mock_mgr.return_value.install_mod_package.return_value = (True, "ok", None)
            result = run_sync(store_routes._install_from_catalog("my-mod", "", activate=True))
        assert result.success is True

    def test_empty_version_after_fetch_raises_400(self):
        """Branch: version still empty after fetch → raise 400."""
        with patch.object(
            store_routes,
            "catalog_get_json",
            AsyncMock(return_value={"versions": []}),
        ):
            with pytest.raises(HTTPException) as exc_info:
                run_sync(store_routes._install_from_catalog("my-mod", "", activate=True))
        assert exc_info.value.status_code == 400
        assert "version" in exc_info.value.detail

    def test_employee_pack_artifact_installs_via_registry(self, bundle_library, tmp_path, monkeypatch):
        from app.infrastructure.mods.employee_registry import get_employee_registry
        from app.mod_sdk import tenant_employee_packs

        root, _, archive, _ = bundle_library
        package = archive("my-mod", version="1.0", artifact="employee_pack", employee={"id": "worker"})
        record = tmp_path / "tenant_employee_packs.json"
        monkeypatch.setenv("XCAGI_REQUIRE_SIGNED_MODS", "1")
        monkeypatch.setattr(tenant_employee_packs, "_record_path", lambda: record)
        monkeypatch.setattr(store_routes, "_employee_registry", lambda: get_employee_registry(str(root)))

        async def download(_url, destination, **kwargs):
            destination.write_bytes(package.read_bytes())

        monkeypatch.setattr(store_routes, "catalog_download_to", download)
        result = run_sync(store_routes._install_from_catalog("my-mod", "1.0", activate=True))
        assert result.success is True
        receipt = root / "_employees" / "my-mod" / ".xcagi-install-receipt.json"
        assert json.loads(receipt.read_bytes())["signature_verified"] is True
        assert tenant_employee_packs.tenant_owned_pack_ids() == {"my-mod"}

    def test_mod_artifact_installs_via_mod_manager_with_metadata(self):
        """Branch: mod artifact → install via mod_manager with dataclass metadata."""
        metadata = MagicMock()
        with (
            patch.object(store_routes, "catalog_download_to", AsyncMock()),
            patch(
                "app.infrastructure.mods.artifact_package.peek_artifact",
                return_value="mod",
            ),
            patch("app.infrastructure.mods.mod_manager.get_mod_manager") as mock_mgr,
            patch("dataclasses.is_dataclass", return_value=True),
            patch("dataclasses.asdict", return_value={"meta": "data"}),
        ):
            mock_mgr.return_value.install_mod_package.return_value = (True, "ok", metadata)
            result = run_sync(store_routes._install_from_catalog("my-mod", "1.0", activate=True))
        assert result.success is True
        assert result.data == {"meta": "data"}

    def test_mod_artifact_installs_via_mod_manager_without_metadata(self):
        """Branch: mod artifact → install via mod_manager, metadata is None."""
        with (
            patch.object(store_routes, "catalog_download_to", AsyncMock()),
            patch(
                "app.infrastructure.mods.artifact_package.peek_artifact",
                return_value="mod",
            ),
            patch("app.infrastructure.mods.mod_manager.get_mod_manager") as mock_mgr,
        ):
            mock_mgr.return_value.install_mod_package.return_value = (True, "ok", None)
            result = run_sync(store_routes._install_from_catalog("my-mod", "1.0", activate=False))
        assert result.success is True
        assert result.data is None

    def test_finally_cleans_up_temp_files(self):
        """Branch: finally block deletes temp files."""
        with (
            patch.object(store_routes, "catalog_download_to", AsyncMock()),
            patch(
                "app.infrastructure.mods.artifact_package.peek_artifact",
                return_value="mod",
            ),
            patch("app.infrastructure.mods.mod_manager.get_mod_manager") as mock_mgr,
            patch("tempfile.NamedTemporaryFile") as mock_tmp,
            patch("os.path.exists", return_value=True),
            patch("os.unlink") as mock_unlink,
        ):
            mock_tmp.return_value.name = "/tmp/fake.zip"
            mock_tmp.return_value.close = MagicMock()
            mock_mgr.return_value.install_mod_package.return_value = (True, "ok", None)
            result = run_sync(store_routes._install_from_catalog("my-mod", "1.0"))
        assert result.success is True
        mock_unlink.assert_called()

    def test_finally_swallows_oserror_on_cleanup(self):
        """Branch: finally block OSError on unlink is swallowed."""
        with (
            patch.object(store_routes, "catalog_download_to", AsyncMock()),
            patch(
                "app.infrastructure.mods.artifact_package.peek_artifact",
                return_value="mod",
            ),
            patch("app.infrastructure.mods.mod_manager.get_mod_manager") as mock_mgr,
            patch("tempfile.NamedTemporaryFile") as mock_tmp,
            patch("os.path.exists", return_value=True),
            patch("os.unlink", side_effect=OSError("permission denied")),
        ):
            mock_tmp.return_value.name = "/tmp/fake.zip"
            mock_tmp.return_value.close = MagicMock()
            mock_mgr.return_value.install_mod_package.return_value = (True, "ok", None)
            result = run_sync(store_routes._install_from_catalog("my-mod", "1.0"))
        # Should not raise despite OSError in cleanup
        assert result.success is True


class TestInstallRouteActivateFlag:
    """Cover the activate flag parsing in mod_store_install."""

    @pytest.mark.parametrize("activate", [False, 0, 0.0])
    def test_activate_false_json_value(self, activate):
        assert_install_activate_setting(activate)

    def test_activate_false_string(self):
        """Branch: activate='false' → activate=False."""
        return assert_install_activate_setting("false")

    def test_activate_zero_string(self):
        """Branch: activate='0' → activate=False."""
        return assert_install_activate_setting("0")

    def test_activate_no_string(self):
        """Branch: activate='no' → activate=False."""
        return assert_install_activate_setting("no")

    def test_activate_true_default(self):
        """Branch: activate not specified → default True."""
        with patch.object(
            store_routes,
            "_install_from_catalog",
            AsyncMock(return_value=store_routes.ModStoreInstallResult(success=True, message="ok")),
        ) as mock_install:
            with store_client() as client:
                resp = client.post("/install", json={"pkg_id": "m1", "version": "1.0"})
        assert resp.status_code == 200
        args, kwargs = mock_install.call_args
        assert kwargs.get("activate") is True

    def test_mod_id_alias_for_pkg_id(self):
        """Branch: mod_id used as alias for pkg_id."""
        with patch.object(
            store_routes,
            "_install_from_catalog",
            AsyncMock(return_value=store_routes.ModStoreInstallResult(success=True, message="ok")),
        ) as mock_install:
            with store_client() as client:
                resp = client.post("/install", json={"mod_id": "alias-mod", "version": "2.0"})
        assert resp.status_code == 200
        args, kwargs = mock_install.call_args
        assert args[0] == "alias-mod" or kwargs.get("pkg_id") == "alias-mod"


class TestInstallIndustrySeedRoute:
    def test_missing_industry_id_returns_400(self):
        with store_client() as client:
            resp = client.post("/install-industry-seed", json={})
        assert resp.status_code == 400

    def test_success(self):
        old = sys.modules["app.mod_sdk.industry_seed"].install_industry_seed_with_fallback
        sys.modules["app.mod_sdk.industry_seed"].install_industry_seed_with_fallback = AsyncMock(
            return_value={"success": True, "message": "seeded"}
        )
        try:
            with store_client() as client:
                resp = client.post("/install-industry-seed", json={"industry_id": "retail"})
        finally:
            sys.modules["app.mod_sdk.industry_seed"].install_industry_seed_with_fallback = old
        assert resp.status_code == 200
        assert resp.json()["success"] is True


class TestInstallCustomerDeliverySeedRoute:
    def test_missing_mod_id_returns_400(self):
        with store_client() as client:
            resp = client.post("/install-customer-delivery-seed", json={})
        assert resp.status_code == 400

    @pytest.mark.parametrize("status", [401, 403])
    def test_seed_service_rejection_is_preserved(self, monkeypatch, status):
        from fastapi import HTTPException

        monkeypatch.setattr(
            sys.modules["app.mod_sdk.customer_delivery_seed"],
            "install_customer_delivery_seed_package",
            AsyncMock(side_effect=HTTPException(status, "not authorized")),
        )
        with store_client() as client:
            resp = client.post("/install-customer-delivery-seed", json={"mod_id": "mod-x"})
        assert resp.status_code == status

    def test_session_market_token_passed_to_seed_installer(self, monkeypatch):
        from starlette.requests import Request

        import app.infrastructure.auth.dependencies as auth_dependencies

        install_mock = AsyncMock(return_value={"success": True, "message": "done"})
        # These may be real, already imported modules. Restore every replacement
        # before later route tests validate their own persisted sessions.
        with monkeypatch.context() as scoped:
            scoped.setattr(
                sys.modules["app.mod_sdk.customer_delivery_seed"],
                "install_customer_delivery_seed_package",
                install_mock,
            )
            scoped.setattr(
                sys.modules["app.application.market_account"],
                "resolve_valid_market_access_token",
                AsyncMock(return_value="market-tok"),
            )
            scoped.setattr(
                auth_dependencies, "session_id_from_request", MagicMock(return_value="sid")
            )

            with store_client() as client:
                resp = client.post(
                    "/install-customer-delivery-seed",
                    json={"mod_id": "mod-x", "industry_id": "attendance"},
                )

        assert resp.status_code == 200
        install_mock.assert_awaited_once()
        assert install_mock.await_args.kwargs["market_token"] == "market-tok"
        request = Request(
            {"type": "http", "headers": [(b"x-session-id", b"session-after-seed-test")]}
        )
        assert auth_dependencies.session_id_from_request(request) == "session-after-seed-test"
