"""Catalog, discovery, downloads, ratings and read-only HTTP routes."""

from __future__ import annotations

import importlib
import types
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from tests.fixtures.mod_store_routes import catalog_rows, load_store_routes, store_client

store_routes = load_store_routes(market_session=True)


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


class TestCatalogRoute:
    def test_returns_success_true(self):
        with catalog_rows(available=[{"id": "m1"}]):
            with store_client() as client:
                resp = client.get("/catalog")
        assert resp.status_code == 200
        assert resp.json()["success"] is True

    def test_returns_installed_and_available(self):
        with catalog_rows(
            available=[{"id": "m1"}, {"id": "m2"}],
            installed=[{"id": "m1"}],
        ):
            with store_client() as client:
                resp = client.get("/catalog")
        data = resp.json()["data"]
        assert data["indexed_count"] == 2
        assert len(data["installed"]) == 1

    def test_empty_catalog(self):
        with catalog_rows():
            with store_client() as client:
                resp = client.get("/catalog")
        assert resp.json()["data"]["indexed_count"] == 0


class TestMarketCatalogRoute:
    def test_returns_success(self):
        # fetch_market_catalog_page is imported directly into _mod at module level
        with patch.object(
            store_routes, "fetch_market_catalog_page", AsyncMock(return_value={"items": [], "total": 0})
        ):
            with patch.object(store_routes, "_map_market_catalog_page", AsyncMock(return_value=([], 0))):
                with store_client() as client:
                    resp = client.get("/market-catalog")
        assert resp.status_code == 200
        assert resp.json()["success"] is True

    def test_query_params_forwarded(self):
        # fetch_market_catalog_page is imported directly into _mod at module level
        fetch_mock = AsyncMock(return_value={"items": [], "total": 0})
        with patch.object(store_routes, "fetch_market_catalog_page", fetch_mock):
            with patch.object(store_routes, "_map_market_catalog_page", AsyncMock(return_value=([], 0))):
                with store_client() as client:
                    client.get("/market-catalog?q=hello&collection=premium&limit=10")
        fetch_mock.assert_called_once()
        _, kwargs = fetch_mock.call_args
        assert kwargs.get("q") == "hello"
        assert kwargs.get("collection") == "premium"


class TestSearchRoute:
    def test_no_params_returns_all(self):
        rows = [{"id": "a", "name": "Alpha"}, {"id": "b", "name": "Beta"}]
        with catalog_rows(available=rows):
            with store_client() as client:
                resp = client.get("/search")
        assert resp.status_code == 200
        assert resp.json()["success"] is True

    def test_q_filter(self):
        rows = [
            {"id": "a", "name": "Alpha", "description": "", "author": "x", "is_installed": False},
            {"id": "b", "name": "Beta", "description": "", "author": "y", "is_installed": False},
        ]
        with catalog_rows(available=rows):
            with store_client() as client:
                resp = client.get("/search?q=alpha")
        data = resp.json()["data"]
        assert len(data) == 1
        assert data[0]["id"] == "a"

    def test_installed_filter_true(self):
        rows = [
            {"id": "a", "name": "A", "description": "", "author": "", "is_installed": True},
            {"id": "b", "name": "B", "description": "", "author": "", "is_installed": False},
        ]
        with catalog_rows(available=rows):
            with store_client() as client:
                resp = client.get("/search?installed=true")
        data = resp.json()["data"]
        assert all(r["is_installed"] for r in data)

    def test_installed_filter_false(self):
        rows = [
            {"id": "a", "name": "A", "description": "", "author": "", "is_installed": True},
            {"id": "b", "name": "B", "description": "", "author": "", "is_installed": False},
        ]
        with catalog_rows(available=rows):
            with store_client() as client:
                resp = client.get("/search?installed=false")
        data = resp.json()["data"]
        assert all(not r["is_installed"] for r in data)

    def test_author_filter(self):
        rows = [
            {"id": "a", "name": "A", "description": "", "author": "Alice", "is_installed": False},
            {"id": "b", "name": "B", "description": "", "author": "Bob", "is_installed": False},
        ]
        with catalog_rows(available=rows):
            with store_client() as client:
                resp = client.get("/search?author=alice")
        data = resp.json()["data"]
        assert len(data) == 1
        assert data[0]["author"] == "Alice"


class TestPopularAndRecentRoutes:
    def test_popular_returns_sorted_by_downloads(self):
        rows = [
            {"id": "a", "total_downloads": 5, "download_count": 5},
            {"id": "b", "total_downloads": 100, "download_count": 100},
        ]
        with catalog_rows(available=rows):
            with store_client() as client:
                resp = client.get("/popular?limit=10")
        data = resp.json()["data"]
        assert data[0]["id"] == "b"

    def test_recent_returns_200(self):
        rows = [
            {"id": "a", "created_at": "2024-01-01"},
            {"id": "b", "created_at": "2025-06-01"},
        ]
        with catalog_rows(available=rows):
            with store_client() as client:
                resp = client.get("/recent?limit=5")
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data[0]["id"] == "b"


class TestModDetailsRoute:
    # catalog_get_json is imported directly into _mod at module level
    def test_remote_success(self):
        mock = AsyncMock(
            side_effect=[
                {"versions": [{"version": "1.2.0"}]},
                {
                    "id": "my-mod",
                    "name": "My Mod",
                    "version": "1.2.0",
                    "author": "Author",
                    "description": "Desc",
                },
            ]
        )
        with patch.object(store_routes, "catalog_get_json", mock):
            with store_client() as client:
                resp = client.get("/mod/my-mod/details")
        assert resp.status_code == 200
        assert resp.json()["data"]["id"] == "my-mod"

    def test_remote_404_fallback_to_local(self):
        from fastapi import HTTPException as FE

        rows = [
            {
                "id": "local-mod",
                "name": "Local",
                "version": "1.0",
                "author": "A",
                "description": "D",
                "source": "local",
                "catalog_base_url": "",
            }
        ]
        with patch.object(
            store_routes, "catalog_get_json", AsyncMock(side_effect=FE(status_code=404, detail="not found"))
        ):
            with catalog_rows(available=rows):
                with store_client() as client:
                    resp = client.get("/mod/local-mod/details")
        assert resp.status_code == 200
        assert resp.json()["data"]["source"] == "local"

    def test_full_404_when_not_found(self):
        from fastapi import HTTPException as FE

        with patch.object(
            store_routes, "catalog_get_json", AsyncMock(side_effect=FE(status_code=404, detail="not found"))
        ):
            with catalog_rows(available=[]):
                with store_client() as client:
                    resp = client.get("/mod/no-such-mod/details")
        assert resp.status_code == 404

    def test_versions_list_with_string_entries(self):
        """Branch: versions[0] is a plain string, not a dict."""
        mock = AsyncMock(
            side_effect=[
                {"versions": ["1.5.0"]},
                {"id": "m", "name": "M", "version": "1.5.0", "author": "A", "description": "D"},
            ]
        )
        with patch.object(store_routes, "catalog_get_json", mock):
            with store_client() as client:
                resp = client.get("/mod/m/details")
        assert resp.status_code == 200
        assert resp.json()["data"]["version"] == "1.5.0"


class TestSimpleGetRoutes:
    def test_validate_unknown_mod_is_rejected(self):
        with store_client() as client:
            resp = client.get("/validate")
        assert resp.status_code == 200
        assert resp.json()["success"] is False

    def test_validate_loaded_mod_checks_manifest_and_dependencies(self, tmp_path):
        import json as _json

        deps = {"base": ">=1.0"}
        manifest = {"id": "demo", "name": "Demo", "version": "1.2.0", "dependencies": deps}
        (tmp_path / "manifest.json").write_text(_json.dumps(manifest), encoding="utf-8")
        manager = MagicMock()
        manager.get_mod.return_value = types.SimpleNamespace(id="demo", mod_path=str(tmp_path))
        manager.list_loaded_mods.return_value = [types.SimpleNamespace(id="demo")]
        with patch("app.infrastructure.mods.mod_manager.get_mod_manager", return_value=manager):
            with store_client() as client:
                missing = client.get("/validate", params={"mod_id": "demo"}).json()
            manager.list_loaded_mods.return_value.append(types.SimpleNamespace(id="base"))
            with store_client() as client:
                ok = client.get("/validate", params={"mod_id": "demo"}).json()
        assert missing["success"] is False and missing["data"]["dependencies_satisfied"] is False
        assert (ok["success"], ok["message"]) == (True, "清单校验通过")
        expected = {"mod_id": "demo", "version": "1.2.0", "dependencies": deps}
        assert ok["data"] == {**expected, "dependencies_satisfied": True}

    def test_updates_returns_empty_list_only_after_all_sources_checked(self, update_catalog):
        rows, headers = update_catalog
        rows[0]["version"] = "1.0.0"
        with store_client() as client:
            resp = client.get("/updates", headers=headers)
        assert resp.status_code == 200
        assert resp.json()["data"] == {
            "updates_available": [],
            "count": 0,
            "complete": True,
            "source_errors": {},
        }

    def test_dependencies_returns_structure(self):
        with store_client() as client:
            resp = client.get("/dependencies")
        assert resp.status_code == 200
        assert resp.json()["data"]["can_install"] is True


class TestRateRoute:
    def test_returns_not_implemented(self):
        with store_client() as client:
            resp = client.post("/mod/some-mod/rate")
        assert resp.status_code == 200
        assert resp.json()["success"] is False


class TestDownloadRoute:
    def test_returns_404(self):
        with store_client() as client:
            resp = client.get("/package/some-mod:1.0/download")
        assert resp.status_code == 404

    def test_deep_path_returns_404(self):
        with store_client() as client:
            resp = client.get("/package/a/b/c/download")
        assert resp.status_code == 404
