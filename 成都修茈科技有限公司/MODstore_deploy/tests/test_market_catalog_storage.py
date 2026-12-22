"""Market file and graph products use their actual delivery storage."""

import hashlib
import json
import uuid

import pytest

from modstore_server import catalog_store
from modstore_server.auth_service import decode_access_token
from modstore_server.models import CatalogItem, Purchase, User, get_session_factory


@pytest.fixture
def foundation_download_context(monkeypatch, request, tmp_path):
    """Isolate the fixed catalog identity while preserving the shared database."""
    from modstore_server import models
    from modstore_server.db import db_base

    with monkeypatch.context() as isolated:
        isolated.setenv("MODSTORE_DB_PATH", str(tmp_path / "foundation.db"))
        isolated.setenv("MODSTORE_PYTEST_USE_SQLITE", "1")
        isolated.setenv("MODSTORE_CATALOG_DIR", str(tmp_path / "catalog"))
        for module in (db_base, models):
            isolated.setattr(module, "_engine", None)
            isolated.setattr(module, "_SessionFactory", None)
        isolated.setattr(db_base, "_compatibility_engine_override", None)
        engine = models.get_engine()
        try:
            models.init_db()
            yield request.getfixturevalue("client"), request.getfixturevalue("auth_headers")
        finally:
            engine.dispose()


def test_named_host_foundation_download_precedes_item_id_route(foundation_download_context):
    from modstore_server.host_foundation_pack import (
        BUNDLE_ARCHIVE_NAME,
        HOST_FOUNDATION_EMPLOYEE_PACK_ID,
    )

    client, auth_headers = foundation_download_context
    raw = b"PK\x03\x04host-foundation-archive"
    archive = catalog_store.files_dir() / BUNDLE_ARCHIVE_NAME
    archive.write_bytes(raw)
    with get_session_factory()() as db:
        item = CatalogItem(
            pkg_id=HOST_FOUNDATION_EMPLOYEE_PACK_ID,
            version="1.0.0",
            name="Host foundation",
            artifact="employee_pack",
            stored_filename=archive.name,
            sha256=hashlib.sha256(raw).hexdigest(),
            is_public=True,
            compliance_status="approved",
            price=0,
        )
        db.add(item)
        db.commit()
        item_id = item.id
    named = "/api/market/catalog/host-foundation-employee-pack/download"
    assert client.get(named).status_code == 401
    response = client.get(named, headers=auth_headers)
    assert response.status_code == 200, response.text
    assert response.content == raw
    assert BUNDLE_ARCHIVE_NAME in response.headers["content-disposition"]
    numeric = client.get(f"/api/market/catalog/{item_id}/download", headers=auth_headers)
    assert numeric.status_code == 200 and numeric.content == raw
    assert (
        client.get("/api/market/catalog/not-an-id/download", headers=auth_headers).status_code
        == 422
    )
    archive.write_bytes(b"corrupted")
    assert client.get(named, headers=auth_headers).status_code == 404


def test_admin_market_upload_download_and_corruption(client, auth_headers, monkeypatch, tmp_path):
    monkeypatch.setenv("MODSTORE_CATALOG_DIR", str(tmp_path / "catalog"))
    token = auth_headers["Authorization"].split()[-1]
    user_id = int(decode_access_token(token)["sub"])
    with get_session_factory()() as db:
        db.query(User).filter(User.id == user_id).one().is_admin = True
        db.commit()
    pkg_id = f"market-storage-{uuid.uuid4().hex[:10]}"
    raw = b"PK\x03\x04market-test-archive"
    uploaded = client.post(
        "/api/admin/catalog",
        headers=auth_headers,
        data={
            "pkg_id": pkg_id,
            "version": "1.0.0",
            "name": pkg_id,
            "industry": pkg_id,
            "is_public": "true",
        },
        files={"file": ("test.xcmod", raw, "application/zip")},
    )
    assert uploaded.status_code == 200, uploaded.text
    item_id = uploaded.json()["id"]
    archive = tmp_path / "catalog" / "files" / uploaded.json()["stored_filename"]
    assert archive.read_bytes() == raw
    listing = client.get("/api/market/catalog", params={"q": pkg_id}).json()
    assert listing["total"] == 1
    assert pkg_id in client.get("/api/market/facets").json()["industries"]
    assert client.get(f"/api/market/catalog/{item_id}").status_code == 200
    download = client.get(f"/api/market/catalog/{item_id}/download", headers=auth_headers)
    assert download.status_code == 200 and download.content == raw
    assert catalog_store.get_package(pkg_id, "1.0.0") is None
    for action in ("delist", "restore"):
        response = client.post(
            f"/api/admin/catalog/{item_id}/review", headers=auth_headers, json={"action": action}
        )
        assert response.status_code == 200, response.text
    download = client.get(f"/api/market/catalog/{item_id}/download", headers=auth_headers)
    assert download.status_code == 200 and download.content == raw
    archive.write_bytes(b"corrupted")
    assert (
        client.post(
            f"/api/admin/catalog/{item_id}/review", headers=auth_headers, json={"action": "restore"}
        ).status_code
        == 409
    )
    assert client.get("/api/market/catalog", params={"q": pkg_id}).json()["total"] == 0
    assert pkg_id not in client.get("/api/market/facets").json()["industries"]
    assert client.get(f"/api/market/catalog/{item_id}").status_code == 404
    assert (
        client.post(f"/api/market/catalog/{item_id}/buy", headers=auth_headers).status_code == 404
    )
    assert (
        client.get(f"/api/market/catalog/{item_id}/download", headers=auth_headers).status_code
        == 404
    )


def test_legacy_template_hidden_but_historical_purchase_still_installs(client, auth_headers):
    pkg_id = f"graph-template-{uuid.uuid4().hex[:10]}"
    user_id = int(decode_access_token(auth_headers["Authorization"].split()[-1])["sub"])
    with get_session_factory()() as db:
        item = CatalogItem(
            pkg_id=pkg_id,
            version="1.0.0",
            name=pkg_id,
            artifact="workflow_template",
            material_category="workflow_template",
            is_public=True,
            compliance_status="approved",
            price=0,
            graph_snapshot=json.dumps({"nodes": [{"local_id": 1}], "edges": []}),
        )
        db.add(item)
        db.commit()
        item_id = item.id
    assert client.get("/api/market/catalog", params={"q": pkg_id}).json()["total"] == 0
    assert client.get(f"/api/market/catalog/{item_id}").status_code == 404
    assert client.get(f"/api/templates/{item_id}").status_code == 404
    assert (
        client.post(f"/api/market/catalog/{item_id}/buy", headers=auth_headers).status_code == 404
    )
    assert client.post(f"/api/templates/{item_id}/install", headers=auth_headers).status_code == 404
    with get_session_factory()() as db:
        db.add(Purchase(user_id=user_id, catalog_id=item_id, amount=0))
        db.commit()
    assert client.get(f"/api/market/catalog/{item_id}", headers=auth_headers).status_code == 200
    assert client.get(f"/api/templates/{item_id}", headers=auth_headers).status_code == 200
    assert client.post(f"/api/templates/{item_id}/install", headers=auth_headers).status_code == 200
    assert "workflow_template" not in client.get("/api/market/facets").json()["material_categories"]
    with get_session_factory()() as db:
        db.get(User, user_id).is_admin = True
        db.commit()
    response = client.post(
        f"/api/admin/catalog/{item_id}/review", headers=auth_headers, json={"action": "restore"}
    )
    assert response.status_code == 409, response.text
    with get_session_factory()() as db:
        assert db.query(Purchase).filter(Purchase.catalog_id == item_id).count() == 1


def test_market_product_type_is_consistent_with_legacy_employee_mod():
    from modstore_server.market_shared import _normalize_material_category, market_product_type

    assert market_product_type("employee_pack", "worker", "page_style") == "employee"
    assert market_product_type("mod", "chart-pie-employee") == "employee"
    assert market_product_type("mod", "inventory") == "module"
    assert market_product_type("bundle", "inventory") == "module"
    assert market_product_type("surface", "layout", "ai_employee") is None
    assert market_product_type("workflow_template", "template", "ai_employee") is None
    assert _normalize_material_category("page_style", "mod", "inventory") == "mod_asset"
    assert _normalize_material_category("", "mod", "chart-pie-employee") == "ai_employee"


def test_semantic_market_search_rejects_stale_or_unlisted_versions():
    from modstore_server.api.catalog_public_routes import _public_semantic_results

    def hit(pkg_id, version):
        return {"metadata": {"pkg_id": pkg_id, "version": version}}

    public = [
        {"id": "inventory", "version": "1.0.0"},
        {"id": "accountant", "version": "1.0.1"},
    ]
    rows = [
        hit("template", "1.0.0"),
        hit("inventory", "0.9.0"),
        hit("inventory", "1.0.0"),
        hit("accountant", "1.0.1"),
    ]
    assert _public_semantic_results(rows, public, 2) == rows[2:]
    assert _public_semantic_results(rows, [], 2) == []
    assert _public_semantic_results(rows, public, 1) == [rows[2]]


def test_admin_catalog_review_lists_statuses_and_updates_listing(
    client, auth_headers, monkeypatch, tmp_path
):
    monkeypatch.setenv("MODSTORE_CATALOG_DIR", str(tmp_path / "catalog"))
    token = auth_headers["Authorization"].split()[-1]
    user_id = int(decode_access_token(token)["sub"])
    with get_session_factory()() as db:
        db.query(User).filter(User.id == user_id).one().is_admin = True
        db.commit()
        pending = CatalogItem(
            pkg_id=f"review-pending-{uuid.uuid4().hex[:10]}",
            version="1.0.0",
            name="待审核员工",
            artifact="employee_pack",
            is_public=False,
            compliance_status="under_review",
            price=199,
        )
        listed = CatalogItem(
            pkg_id=f"review-listed-{uuid.uuid4().hex[:10]}",
            version="1.0.0",
            name="在架员工",
            artifact="employee_pack",
            is_public=True,
            compliance_status="approved",
            price=0,
        )
        db.add_all([pending, listed])
        db.commit()
        pending_id, listed_id = pending.id, listed.id

    filtered = client.get(
        "/api/admin/catalog", params={"status": "pending"}, headers=auth_headers
    ).json()
    ids = [row["id"] for row in filtered["items"]]
    assert pending_id in ids
    assert all(row["compliance_status"] == "under_review" for row in filtered["items"])
    assert filtered["counts"]["pending"] >= 1
    assert filtered["counts"]["listed"] >= 1
    row = next(item for item in filtered["items"] if item["id"] == pending_id)
    assert row["compliance_status"] == "under_review"
    assert row["author_name"] == ""

    approved = client.post(
        f"/api/admin/catalog/{pending_id}/review",
        headers=auth_headers,
        json={"action": "approve", "note": "材料齐全"},
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["compliance_status"] == "approved"
    assert approved.json()["is_public"] is True

    delisted = client.post(
        f"/api/admin/catalog/{pending_id}/review",
        headers=auth_headers,
        json={"action": "delist", "note": "质量证据不足"},
    )
    assert delisted.status_code == 200, delisted.text
    assert delisted.json()["compliance_status"] == "delisted"
    assert delisted.json()["is_public"] is False
    assert delisted.json()["delist_reason"] == "质量证据不足"

    restored = client.post(
        f"/api/admin/catalog/{pending_id}/review",
        headers=auth_headers,
        json={"action": "restore", "note": "复核通过"},
    )
    assert restored.status_code == 409, restored.text
    with get_session_factory()() as db:
        current = db.get(CatalogItem, pending_id)
        assert current.compliance_status == "delisted" and current.is_public is False
        pkg_id, version = current.pkg_id, current.version
    raw = b"retained-package"
    archive = catalog_store.files_dir() / "retained.zip"
    archive.write_bytes(raw)
    catalog_store.save_store(
        {
            "packages": [
                {
                    "id": pkg_id,
                    "version": version,
                    "stored_filename": archive.name,
                    "sha256": hashlib.sha256(raw).hexdigest(),
                }
            ]
        }
    )
    with get_session_factory()() as db:
        item = db.get(CatalogItem, pending_id)
        item.stored_filename = archive.name
        item.sha256 = hashlib.sha256(raw).hexdigest()
        db.commit()
    # A removed public record must not break the actual market download route.
    catalog_store.save_store({"packages": []})
    restored = client.post(
        f"/api/admin/catalog/{pending_id}/review",
        headers=auth_headers,
        json={"action": "restore", "note": "复核通过"},
    )
    assert restored.status_code == 200, restored.text
    assert restored.json()["compliance_status"] == "approved"
    assert restored.json()["is_public"] is True

    restricted = client.post(
        f"/api/admin/catalog/{listed_id}/review",
        headers=auth_headers,
        json={"action": "restrict", "note": "投诉处理中"},
    )
    assert restricted.status_code == 200, restricted.text
    assert restricted.json()["compliance_status"] == "restricted"

    invalid = client.post(
        f"/api/admin/catalog/{listed_id}/review",
        headers=auth_headers,
        json={"action": "publish"},
    )
    assert invalid.status_code == 400
    assert (
        client.get(
            "/api/admin/catalog", params={"status": "unknown"}, headers=auth_headers
        ).status_code
        == 422
    )


def test_legacy_market_file_is_read_until_controlled_migration(monkeypatch, tmp_path):
    monkeypatch.setenv("MODSTORE_CATALOG_DIR", str(tmp_path / "persistent"))
    monkeypatch.setattr(catalog_store, "__file__", str(tmp_path / "legacy" / "catalog_store.py"))
    old_dir = tmp_path / "legacy" / "market_files"
    old_dir.mkdir(parents=True)
    old_file = old_dir / "original.xcmod"
    old_file.write_bytes(b"original published bytes")
    digest = hashlib.sha256(old_file.read_bytes()).hexdigest()
    assert catalog_store.market_archive_path(old_file.name, digest) == old_file
    migrated = tmp_path / "persistent" / "market_files" / old_file.name
    migrated.parent.mkdir(parents=True)
    migrated.write_bytes(old_file.read_bytes())
    canonical = tmp_path / "persistent" / "files" / old_file.name
    canonical.parent.mkdir(parents=True, exist_ok=True)
    canonical.write_bytes(b"same name, different package")
    monkeypatch.setattr(catalog_store, "__file__", str(tmp_path / "new" / "catalog_store.py"))
    assert catalog_store.market_archive_path(old_file.name, digest) == migrated
    stat = migrated.lstat()
    lstat = type(migrated).lstat
    monkeypatch.setattr(type(migrated), "lstat", lambda p: stat if p == migrated else lstat(p))
    migrated.write_bytes(b"modified published bytes")
    assert catalog_store.market_archive_path(old_file.name, digest) is None


def test_hidden_and_delisted_id_routes_require_prior_purchase(
    client, auth_headers, monkeypatch, tmp_path
):
    monkeypatch.setenv("MODSTORE_CATALOG_DIR", str(tmp_path / "catalog"))
    user_id = int(decode_access_token(auth_headers["Authorization"].split()[-1])["sub"])
    pkg_id = f"hidden-market-{uuid.uuid4().hex[:10]}"
    data = b"PK\x03\x04historical-purchase"
    filename = f"{pkg_id}.xcmod"
    (catalog_store.files_dir() / filename).write_bytes(data)
    with get_session_factory()() as db:
        item = CatalogItem(
            pkg_id=pkg_id,
            version="1.0.0",
            name=pkg_id,
            artifact="mod",
            stored_filename=filename,
            sha256=hashlib.sha256(data).hexdigest(),
            is_public=False,
            compliance_status="approved",
            price=0,
        )
        db.add(item)
        db.commit()
        item_id = item.id
    detail = f"/api/market/catalog/{item_id}"
    download = detail + "/download"
    buy = detail + "/buy"
    assert client.get(detail).status_code == 404
    assert client.get(detail, headers=auth_headers).status_code == 404
    assert client.get(download, headers=auth_headers).status_code == 404
    assert client.post(buy, headers=auth_headers).status_code == 404
    with get_session_factory()() as db:
        item = db.get(CatalogItem, item_id)
        item.is_public = True
        item.compliance_status = "delisted"
        db.commit()
    assert client.get(detail, headers=auth_headers).status_code == 404
    with get_session_factory()() as db:
        db.add(Purchase(user_id=user_id, catalog_id=item_id, amount=0))
        db.commit()
    assert client.get(detail, headers=auth_headers).status_code == 200
    result = client.get(download, headers=auth_headers)
    assert result.status_code == 200 and result.content == data
    assert client.post(buy, headers=auth_headers).status_code == 404


def test_admin_status_filter_and_counts_match_display_for_unpublished(client, auth_headers):
    user_id = int(decode_access_token(auth_headers["Authorization"].split()[-1])["sub"])
    prefix = f"status-{uuid.uuid4().hex[:10]}"
    with get_session_factory()() as db:
        db.get(User, user_id).is_admin = True
        for state, public in (
            ("approved", False),
            ("delisted", False),
            ("under_review", False),
            ("reviewing", True),
            ("restricted", False),
            ("approved", True),
        ):
            db.add(
                CatalogItem(
                    pkg_id=f"{prefix}-{state}-{public}",
                    version="1",
                    name=prefix,
                    compliance_status=state,
                    is_public=public,
                )
            )
        db.commit()
    for status, expected in (("delisted", 2), ("listed", 1), ("pending", 2), ("restricted", 1)):
        response = client.get(
            "/api/admin/catalog", headers=auth_headers, params={"status": status, "search": prefix}
        )
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["total"] == expected
        assert data["counts"][status] >= expected
        unfiltered = client.get(
            "/api/admin/catalog", headers=auth_headers, params={"status": status, "limit": 200}
        ).json()
        assert data["counts"][status] == unfiltered["total"]


def test_employee_listing_preserves_price_across_sync_and_save(
    client, auth_headers, tmp_path, monkeypatch
):
    from unittest.mock import AsyncMock

    from modstore_server import employee_asset_pipeline, employee_bench, workbench_api
    from modstore_server.services import llm

    monkeypatch.setenv("MODSTORE_CATALOG_DIR", str(tmp_path / "catalog"))
    monkeypatch.setattr(workbench_api, "modstore_library_path", lambda: tmp_path)
    monkeypatch.setattr(workbench_api, "materialize_employee_pack_if_missing", lambda *_: False)
    monkeypatch.setattr(
        employee_asset_pipeline, "mirror_catalog_file_to_market_files", lambda *_: None
    )
    monkeypatch.setattr(llm, "resolve_platform_bench_llm", lambda: ("fixture", "demo"))
    monkeypatch.setattr(employee_bench, "generate_bench_tasks", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        employee_bench, "run_and_score_bench", AsyncMock(return_value={"passed": True})
    )
    package = f"stock-{uuid.uuid4().hex[:10]}"
    folder = tmp_path / package
    folder.mkdir()
    manifest = dict(id=package, name="库存核对", version="1.0.0", artifact="employee_pack")
    (folder / "manifest.json").write_text(json.dumps(manifest))

    def submit(action, **params):
        r = client.post(
            "/api/workbench/employee-" + action,
            headers=auth_headers,
            json=dict(employee_id=package, **params),
        )
        assert r.status_code == 200 and r.json()["ok"], r.text
        with get_session_factory()() as db:
            item = db.query(CatalogItem).filter_by(pkg_id=package).one()
            assert item.compliance_status == "under_review" and not item.is_public
            return float(item.price)

    assert submit("publish", price=99.90) == 99.90
    assert submit("sync-test") == 99.90
    assert submit("save", manifest=dict(manifest, version="1.0.1"), register_skills=False) == 99.90
    assert submit("publish") == 99.90
    assert submit("publish", price=0) == 0
