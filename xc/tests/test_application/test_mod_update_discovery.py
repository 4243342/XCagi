from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.application.mod_update_discovery import available_updates
from app.fastapi_routes import mod_store_routes


def test_versions_compare_numerically_and_do_not_offer_downgrades_or_prereleases():
    local = {"shared": {"version": "1.9.0"}, "same": {"version": "1.0.0.0"}}
    remote = [
        {"id": "shared", "version": "1.10.0"},
        {"id": "shared", "version": "1.8.0"},
        {"id": "shared", "version": "2.0.0-beta"},
        {"id": "same", "version": "1.0.0"},
        {"id": "absent", "version": "2.0.0"},
    ]
    assert [(r["mod_id"], r["new_version"]) for r in available_updates(local, remote, [])] == [
        ("shared", "1.10.0")
    ]


def test_malformed_version_does_not_hide_valid_updates():
    local = {"custom": {"version": "1.0.0"}}
    remote = [
        {"id": "custom", "version": "9" * 5000 + ".0"},
        {"id": "custom", "version": "1.1.0"},
    ]
    updates = available_updates(local, remote, [])
    assert [row["new_version"] for row in updates] == ["1.1.0"]


def test_private_identity_cannot_be_replaced_by_public_namesake():
    updates = available_updates(
        {"custom": {"version": "1.0.0"}},
        [{"id": "custom", "version": "99.0.0"}],
        [{"id": "custom", "version": "1.1.0", "sha256": "a" * 64}],
    )
    assert updates[0]["new_version"] == "1.1.0"
    assert updates[0]["source"] == "private_mod_sync"


@pytest.mark.parametrize(
    "metadata",
    [
        {},
        {"sha256": "bad"},
        {"installable": False, "sha256": "a" * 64},
        {"publication_status": "source_only", "sha256": "b" * 64},
    ],
)
def test_source_only_private_row_blocks_update_and_public_namesake(metadata):
    local = {"custom": {"version": "1.0.0"}}
    public = [{"id": "custom", "version": "9.0.0"}]
    private = [{"id": " custom ", "version": "1.1.0", **metadata}]
    assert available_updates(local, public, private) == []


@pytest.fixture
def api(monkeypatch):
    app = FastAPI()
    app.include_router(mod_store_routes.router, prefix="/api/mod-store")
    monkeypatch.setattr(
        "app.infrastructure.auth.dependencies.get_logged_in_user",
        lambda request: SimpleNamespace(id=1),
    )
    monkeypatch.setattr(
        "app.application.tenant_workspace_prefs.resolve_workspace_owner_id",
        lambda request, user: "tenant:1",
    )
    monkeypatch.setattr(
        "app.infrastructure.mods.install_receipts.read_verified_install", lambda mid: None
    )
    monkeypatch.setattr(
        mod_store_routes, "_installed_by_id", lambda: {"custom": {"version": "1.0.0"}}
    )

    async def token(request):
        return "caller-token"

    monkeypatch.setattr(
        "app.application.private_mod_delivery_context._private_delivery_market_token", token
    )
    return TestClient(app)


def test_offline_sources_are_reported_as_incomplete_not_no_updates(api, monkeypatch):
    async def public():
        raise HTTPException(502, "unavailable")
        yield

    async def private(token):
        assert token == "caller-token"
        raise HTTPException(502, "unavailable")

    monkeypatch.setattr(mod_store_routes, "iter_catalog_packages", public)
    monkeypatch.setattr(
        "app.application.private_mod_delivery_artifacts.fetch_private_mod_library", private
    )
    data = api.get("/api/mod-store/updates").json()["data"]
    assert data["complete"] is False
    assert set(data["source_errors"]) == {"public_catalog", "private_mod_sync"}


def test_other_owner_local_mod_is_not_offered(api, monkeypatch):
    monkeypatch.setattr(
        "app.infrastructure.mods.install_receipts.read_verified_install",
        lambda mid: {"owner_scope": "tenant:2"},
    )

    async def public():
        yield {"id": "custom", "version": "2.0.0"}

    async def private(token):
        return [{"id": "custom", "version": "1.1.0"}]

    monkeypatch.setattr(mod_store_routes, "iter_catalog_packages", public)
    monkeypatch.setattr(
        "app.application.private_mod_delivery_artifacts.fetch_private_mod_library", private
    )
    data = api.get("/api/mod-store/updates").json()["data"]
    assert data["complete"] is True
    assert data["updates_available"] == []


@pytest.mark.parametrize("id_key", ["id", "pkg_id"])
def test_private_install_blocks_public_namesake_even_if_private_source_offline(
    api, monkeypatch, id_key
):
    monkeypatch.setattr(
        "app.infrastructure.mods.install_receipts.read_verified_install",
        lambda mid: {"owner_scope": "tenant:1"},
    )

    async def public():
        yield {id_key: " custom ", "version": "2.0.0"}

    async def private(token):
        raise HTTPException(502, "unavailable")

    monkeypatch.setattr(mod_store_routes, "iter_catalog_packages", public)
    monkeypatch.setattr(
        "app.application.private_mod_delivery_artifacts.fetch_private_mod_library", private
    )
    data = api.get("/api/mod-store/updates").json()["data"]
    assert data["complete"] is False
    assert data["updates_available"] == []


def test_update_requires_current_session(api, monkeypatch):
    def logged_out(request):
        raise HTTPException(401, "login required")

    monkeypatch.setattr("app.infrastructure.auth.dependencies.get_logged_in_user", logged_out)
    assert api.get("/api/mod-store/updates").status_code == 401
    assert api.post("/api/mod-store/update", json={"mod_id": "custom"}).status_code == 401


@pytest.mark.parametrize("mode", ["tail", "empty", "drift", "budget", "zero"])
def test_public_catalog_completeness_preserves_private_updates(api, monkeypatch, mode):
    from unittest.mock import AsyncMock
    from urllib.parse import parse_qs, urlsplit

    from app.infrastructure.mods import catalog_client

    total = {"tail": 2400, "empty": 401, "drift": 401, "budget": 4001, "zero": 0}[mode]

    async def get_page(url, *, client):
        offset = int(parse_qs(urlsplit(url).query)["offset"][0])
        items = [
            {"pkg_id": f"public-probe-{i}", "version": "2.0.0"}
            for i in range(offset, min(total, offset + 200))
        ]
        if mode == "empty" and offset:
            items = []
        return {"items": items, "total": total + (mode == "drift" and offset > 0)}

    async def private(token):
        assert token == "caller-token"
        return [{"id": "custom", "version": "1.1.0", "sha256": "a" * 64}]

    monkeypatch.setenv("XCAGI_CATALOG_USE_MARKET", "1")
    monkeypatch.setattr(catalog_client, "_http_get_json", get_page)
    fallback = AsyncMock(return_value={"packages": []})
    monkeypatch.setattr(catalog_client, "catalog_get_json", fallback)
    monkeypatch.setattr(mod_store_routes, "iter_catalog_packages", catalog_client.iter_catalog_packages)
    monkeypatch.setattr(
        mod_store_routes, "_installed_by_id",
        lambda: {"custom": {"version": "1.0.0"}, "public-probe-2399": {"version": "1.0.0"}},
    )
    monkeypatch.setattr(
        "app.application.private_mod_delivery_artifacts.fetch_private_mod_library", private
    )
    data = api.get("/api/mod-store/updates").json()["data"]
    assert data["complete"] is (mode in {"tail", "zero"})
    assert set(data["source_errors"]) == (set() if mode in {"tail", "zero"} else {"public_catalog"})
    assert {row["mod_id"] for row in data["updates_available"]} == (
        {"custom", "public-probe-2399"} if mode == "tail" else {"custom"}
    )
    fallback.assert_not_awaited()
