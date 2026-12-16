"""Functional authorization checks for mounted Windows knowledge and ETL routes."""

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.application.dataset_rag_app_service import DatasetRagApplicationService
from app.fastapi_routes import dataset_access, knowledge_v1
from app.fastapi_routes.domains.excel.excel_extract import router as excel_router
from app.fastapi_routes.knowledge_v1 import router as knowledge_router
from app.infrastructure.auth import dependencies
from app.infrastructure.auth import shipment_elt_access_gate as shipment_gate


def _client(router, prefix: str = "") -> TestClient:
    app = FastAPI()
    app.include_router(router, prefix=prefix)
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture
def enterprise_desktop(monkeypatch):
    monkeypatch.setattr(dataset_access, "is_desktop_mode", lambda: True)
    monkeypatch.setattr(dataset_access, "resolve_product_sku", lambda: "enterprise")
    monkeypatch.setattr(shipment_gate, "resolve_product_sku", lambda: "enterprise")
    monkeypatch.setenv("XCAGI_TRUST_DATASET_ACCESS_HEADERS", "1")


def test_desktop_forged_dataset_admin_headers_cannot_list_datasets(
    enterprise_desktop, monkeypatch
) -> None:
    monkeypatch.setattr(dependencies, "resolve_session_user", lambda _request: None)
    response = _client(knowledge_router).get(
        "/api/knowledge/v1/datasets",
        headers={
            "X-Dataset-Actor-ID": "attacker",
            "X-Dataset-Tenant-ID": "victim",
            "X-Dataset-Admin": "true",
        },
    )
    assert response.status_code == 401


def test_desktop_role_without_dataset_permission_cannot_list_datasets(
    enterprise_desktop, monkeypatch
) -> None:
    user = SimpleNamespace(id=8, tenant_id=23, role="tenant:23:restricted", is_active=True)
    monkeypatch.setattr(dataset_access, "get_logged_in_user", lambda _request: user)
    monkeypatch.setattr(
        "app.application.facades.session_facade.get_auth_service",
        lambda: SimpleNamespace(has_permission=lambda *_args: False),
    )
    response = _client(knowledge_router).get("/api/knowledge/v1/datasets")
    assert response.status_code == 403


def test_desktop_read_only_role_cannot_ingest_dataset_document(
    enterprise_desktop, monkeypatch
) -> None:
    user = SimpleNamespace(id=8, tenant_id=23, role="tenant:23:reader", is_active=True)
    monkeypatch.setattr(dataset_access, "get_logged_in_user", lambda _request: user)
    monkeypatch.setattr(
        "app.application.facades.session_facade.get_auth_service",
        lambda: SimpleNamespace(has_permission=lambda _user, code: code == "dataset.read"),
    )
    response = _client(knowledge_router).post(
        "/api/knowledge/v1/datasets/private/documents",
        json={"source": "private.txt", "text": "should not ingest"},
    )
    assert response.status_code == 403


@pytest.mark.parametrize("tenant_id", [None, 23])
def test_desktop_dataset_status_uses_session_tenant(
    enterprise_desktop, monkeypatch, tmp_path, tenant_id
):
    user = SimpleNamespace(id=8, tenant_id=tenant_id, role="user", is_active=True)
    monkeypatch.setattr(dataset_access, "get_logged_in_user", lambda _request: user)
    monkeypatch.setattr("app.infrastructure.auth.dataset_access.resolve_session_user", lambda _request: user)
    monkeypatch.setattr(
        "app.application.facades.session_facade.get_auth_service",
        lambda: SimpleNamespace(
            has_permission=lambda _user, code: code == "dataset.read",
            get_user_permissions=lambda _user: ["dataset.read"],
        ),
    )
    service = DatasetRagApplicationService(
        storage_path=tmp_path / "datasets.json",
        rebuild_workers_enabled=False,
        vector_index_backend_name="none",
    )
    for tenant in ("23", "24"):
        assert service.ingest_document(
            dataset_id="docs",
            text=f"private {tenant}",
            source=f"tenant-{tenant}",
            tenant_id=tenant,
        )["success"]
    monkeypatch.setattr(knowledge_v1, "_dataset_service", lambda: service)
    response = _client(knowledge_router).get(
        "/api/knowledge/v1/datasets/docs/status",
        headers={"X-Dataset-Tenant-ID": "24", "X-Dataset-Admin": "true"},
    )
    result = response.json()
    if tenant_id is None:
        assert result["success"] is False and result["error_code"] == "dataset_permission_denied"
        assert not result.get("documents")
    else:
        assert response.status_code == 200 and result["success"]
        assert [doc["source"] for doc in result["documents"]] == ["tenant-23"]


@pytest.mark.parametrize(
    "path",
    [
        "/api/excel/data/shipment-elt/preview",
        "/api/excel/data/shipment-elt/execute",
        "/api/excel/data/shipment-elt/batch-execute",
    ],
)
def test_desktop_tenant_cannot_run_unscoped_shipment_elt(
    enterprise_desktop, monkeypatch, path: str
) -> None:
    user = SimpleNamespace(id=8, tenant_id=23, role="user", is_active=True)
    monkeypatch.setattr(dependencies, "get_logged_in_user", lambda _request: user)
    monkeypatch.setattr(
        "app.application.facades.session_facade.get_auth_service",
        lambda: SimpleNamespace(has_permission=lambda *_args: True),
    )
    response = _client(excel_router).post(path, data={"file_path": "other-user.xlsx"})
    assert response.status_code == 403


def test_desktop_tenant_ocr_preview_is_not_blocked_as_unscoped(
    enterprise_desktop, monkeypatch
) -> None:
    user = SimpleNamespace(id=8, tenant_id=23, role="user", is_active=True)
    monkeypatch.setattr(dependencies, "get_logged_in_user", lambda _request: user)
    monkeypatch.setattr(
        "app.application.facades.session_facade.get_auth_service",
        lambda: SimpleNamespace(has_permission=lambda *_args: True),
    )
    preview = _client(excel_router).post(
        "/api/excel/data/shipment-elt/ocr-preview", data={"file_path": "missing.png"}
    )
    assert preview.status_code != 403
    execute = _client(excel_router).post(
        "/api/excel/data/shipment-elt/execute", data={"file_path": "other-user.xlsx"}
    )
    assert execute.status_code == 403


def test_desktop_shipment_elt_requires_session_even_with_user_header(
    enterprise_desktop, monkeypatch
) -> None:
    monkeypatch.setattr(dependencies, "resolve_session_user", lambda _request: None)
    response = _client(excel_router).post(
        "/api/excel/data/shipment-elt/execute",
        data={"notes_json": "[]"},
        headers={"X-User-ID": "8"},
    )
    assert response.status_code == 401


@pytest.mark.parametrize(
    "tenant,allowed,status", [(None, True, 403), (23, False, 403), (23, True, 200)]
)
def test_mod_shipment_routes_keep_permission_and_file_tenant_scope(
    tmp_path, monkeypatch, tenant, allowed, status
):
    from pathlib import Path

    from app.fastapi_routes import shipment_orders
    from app.infrastructure.mods.mod_manager import import_mod_backend_py
    from app.infrastructure.tenant_scope import current_tenant_id

    user = SimpleNamespace(id=8, tenant_id=tenant, role="user", is_active=True)
    monkeypatch.setattr(dependencies, "resolve_session_user", lambda _request: user)
    monkeypatch.setattr(
        "app.application.facades.session_facade.get_auth_service",
        lambda: SimpleNamespace(has_permission=lambda *_args: allowed),
    )
    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path))
    for tid in (23, 24):
        folder = tmp_path / "tenants" / str(tid) / "shipment_outputs"
        folder.mkdir(parents=True)
        (folder / "note.xlsx").write_bytes(str(tid).encode())
    (tmp_path / "tenants" / "24" / "shipment_outputs" / "private.xlsx").write_bytes(b"other tenant")
    calls = []
    monkeypatch.setattr(
        shipment_orders,
        "shipment_generate",
        lambda request, body: calls.append(current_tenant_id()) or {"success": True},
    )
    mod = import_mod_backend_py(
        str(Path(__file__).resolve().parents[2] / "mods" / "bridge" / "xcagi-erp-domain-bridge"),
        "xcagi-erp-domain-bridge",
        "blueprints",
    )
    app = FastAPI()
    mod.register_fastapi_routes(app, "xcagi-erp-domain-bridge")
    client = TestClient(app)
    base = "/api/mod/xcagi-erp-domain-bridge/shipment"
    generated = client.post(
        base + "/generate", json={"user_id": 999, "tenant_id": 24}, headers={"X-User-ID": "999"}
    )
    assert generated.status_code == status
    download = client.get(base + "/download/note.xlsx", headers={"X-Tenant-ID": "24"})
    assert download.status_code == status
    if status == 200:
        assert calls == [23] and download.content == b"23"
        assert client.get(base + "/download/private.xlsx").status_code == 404
        assert client.get(base + "/download/%2e%2e%5cprivate.xlsx").status_code == 400
    else:
        assert calls == []
    monkeypatch.setattr(dependencies, "resolve_session_user", lambda _request: None)
    assert client.get(base + "/download/note.xlsx").status_code == 401


@pytest.mark.parametrize(
    "tenant,allowed,status", [(None, True, 403), (23, False, 403), (23, True, 200)]
)
def test_mod_shipment_order_delete_uses_session_tenant(monkeypatch, tenant, allowed, status):
    from pathlib import Path

    from app.fastapi_routes import shipment_orders
    from app.infrastructure.mods.mod_manager import import_mod_backend_py
    from app.infrastructure.tenant_scope import current_tenant_id

    user = SimpleNamespace(id=8, tenant_id=tenant, role="user", is_active=True)
    monkeypatch.setattr(dependencies, "resolve_session_user", lambda _request: user)
    monkeypatch.setattr(
        "app.application.facades.session_facade.get_auth_service",
        lambda: SimpleNamespace(has_permission=lambda *_args: allowed),
    )
    calls = []
    monkeypatch.setattr(
        shipment_orders,
        "shipment_orders_delete",
        lambda request, number: calls.append((current_tenant_id(), number)) or {"success": True},
    )
    mod = import_mod_backend_py(
        str(Path(__file__).resolve().parents[2] / "mods" / "bridge" / "xcagi-erp-domain-bridge"),
        "xcagi-erp-domain-bridge",
        "blueprints",
    )
    app = FastAPI()
    mod.register_fastapi_routes(app, "xcagi-erp-domain-bridge")
    response = TestClient(app).delete(
        "/api/mod/xcagi-erp-domain-bridge/shipment/orders/74", headers={"X-Tenant-ID": "24"}
    )
    assert response.status_code == status
    assert calls == ([(23, "74")] if status == 200 else [])


def test_mod_order_crud_routes_share_authenticated_tenant(monkeypatch):
    from pathlib import Path

    from app.fastapi_routes import shipment_orders
    from app.infrastructure.mods.mod_manager import import_mod_backend_py
    from app.infrastructure.tenant_scope import current_tenant_id

    user = SimpleNamespace(id=8, tenant_id=23, role="user", is_active=True)
    monkeypatch.setattr(dependencies, "resolve_session_user", lambda _request: user)
    monkeypatch.setattr(
        "app.application.facades.session_facade.get_auth_service",
        lambda: SimpleNamespace(has_permission=lambda *_args: True),
    )
    calls = []

    def fake(name):
        return lambda *args: calls.append((name, current_tenant_id())) or {"success": True}

    for name in (
        "api_orders_create",
        "api_orders_get",
        "api_orders_update",
        "api_orders_latest",
        "api_orders_search",
    ):
        monkeypatch.setattr(shipment_orders, name, fake(name))
    mod = import_mod_backend_py(
        str(Path(__file__).resolve().parents[2] / "mods" / "bridge" / "xcagi-erp-domain-bridge"),
        "xcagi-erp-domain-bridge",
        "blueprints",
    )
    app = FastAPI()
    mod.register_fastapi_routes(app, "xcagi-erp-domain-bridge")
    client = TestClient(app)
    base = "/api/mod/xcagi-erp-domain-bridge/orders"
    assert client.post(base, json={"tenant_id": 24}).status_code == 201
    assert client.get(base + "/74").status_code == 200
    assert client.patch(base + "/74", json={"tenant_id": 24}).status_code == 200
    assert client.get(base + "/latest").status_code == 200
    assert client.get(base + "/search?q=test").status_code == 200
    assert len(calls) == 5 and all(tenant == 23 for _, tenant in calls)


@pytest.mark.parametrize(
    "tenant,allowed,status", [(None, True, 403), (23, False, 403), (23, True, 200)]
)
def test_mod_shipment_print_resolves_files_only_inside_the_session_tenant(
    tmp_path, monkeypatch, tenant, allowed, status
):
    """租户发货单打印走门面 Mod：文件只在本租户目录下解析，旧 /api/shipment/print 仍 403。"""
    from pathlib import Path

    from app.fastapi_routes import shipment_orders
    from app.infrastructure.mods.mod_manager import import_mod_backend_py
    from app.infrastructure.tenant_scope import current_tenant_id

    user = SimpleNamespace(id=8, tenant_id=tenant, role="user", is_active=True)
    monkeypatch.setattr(dependencies, "resolve_session_user", lambda _request: user)
    monkeypatch.setattr(
        "app.application.facades.session_facade.get_auth_service",
        lambda: SimpleNamespace(has_permission=lambda *_args: allowed),
    )
    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path))
    for tid in (23, 24):
        folder = tmp_path / "tenants" / str(tid) / "shipment_outputs"
        folder.mkdir(parents=True)
        (folder / f"t{tid}.xlsx").write_bytes(str(tid).encode())
    calls = []

    def fake_agent(**kwargs):
        calls.append((current_tenant_id(), kwargs["params"]["file_path"]))
        return {"success": True}, 200

    monkeypatch.setattr(shipment_orders, "_run_shipment_orders_agent", fake_agent)
    mod = import_mod_backend_py(
        str(Path(__file__).resolve().parents[2] / "mods" / "bridge" / "xcagi-erp-domain-bridge"),
        "xcagi-erp-domain-bridge",
        "blueprints",
    )
    app = FastAPI()
    mod.register_fastapi_routes(app, "xcagi-erp-domain-bridge")
    client = TestClient(app, raise_server_exceptions=False)
    base = "/api/mod/xcagi-erp-domain-bridge/shipment/print"
    own = client.post(base, json={"file_path": "t23.xlsx", "tenant_id": 24})
    assert own.status_code == status
    if status != 200:
        assert calls == []
        return
    assert len(calls) == 1 and calls[0][0] == 23
    assert Path(calls[0][1]).parent == (tmp_path / "tenants" / "23" / "shipment_outputs").resolve()
    other = str(tmp_path / "tenants" / "24" / "shipment_outputs" / "t24.xlsx")
    for probe in ("t24.xlsx", other, "../24/shipment_outputs/t24.xlsx", "..\\24\\t24.xlsx"):
        assert client.post(base, json={"file_path": probe}).status_code == 404, probe
    assert len(calls) == 1


def test_legacy_shipment_generate_still_fails_closed_for_tenant_sessions(monkeypatch, tmp_path):
    """旧的生成和打印接口没有租户隔离，企业租户会话继续 403。

    下载只读取当前租户自己的输出目录：自己的文件是 200，别人的文件和缺失文件是 404。
    """
    from app.fastapi_routes import shipment_orders
    from app.infrastructure.auth import business_scope_gate

    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path))
    user = SimpleNamespace(id=8, tenant_id=23, role="user", tier="user", is_active=True)
    monkeypatch.setattr(business_scope_gate, "resolve_session_user", lambda _request: user)
    monkeypatch.setattr(business_scope_gate, "get_logged_in_user", lambda _request: user)
    monkeypatch.setattr(
        "app.infrastructure.auth.dependencies.resolve_session_user",
        lambda _request: user,
    )
    monkeypatch.setattr(
        "app.application.facades.session_facade.get_auth_service",
        lambda: SimpleNamespace(has_permission=lambda *_args: True),
    )
    own = tmp_path / "tenants" / "23" / "shipment_outputs"
    other = tmp_path / "tenants" / "24" / "shipment_outputs"
    own.mkdir(parents=True)
    other.mkdir(parents=True)
    (own / "mine.xlsx").write_bytes(b"PK mine")
    (other / "theirs.xlsx").write_bytes(b"PK theirs")
    client = _client(shipment_orders.router)
    for sku in ("enterprise", "personal"):
        monkeypatch.setattr(business_scope_gate, "resolve_product_sku", lambda sku=sku: sku)
        for method, path, body in (
            ("post", "/api/shipment/generate", {"unit_name": "客户B", "products": [{"name": "A"}]}),
            ("post", "/api/shipment/print", {"file_path": "x.xlsx"}),
        ):
            response = getattr(client, method)(path, **({"json": body} if body else {}))
            assert response.status_code == 403, (sku, path)
            assert "尚未提供安全的租户数据隔离" in response.text
        assert client.get("/api/shipment/download/mine.xlsx").status_code == 200
        assert client.get("/api/shipment/download/theirs.xlsx").status_code == 404
        assert client.get("/api/shipment/download/missing.xlsx").status_code == 404


def test_anonymous_shipment_export_and_download_require_login(monkeypatch):
    from app.fastapi_routes import shipment_orders
    from app.infrastructure.auth import business_scope_gate

    monkeypatch.setattr(business_scope_gate, "resolve_session_user", lambda _request: None)
    monkeypatch.setattr(business_scope_gate, "resolve_product_sku", lambda: "enterprise")
    client = _client(shipment_orders.router)
    assert client.get("/api/shipment/shipment-records/export").status_code == 401
    assert client.get("/api/shipment/download/mine.xlsx").status_code == 401


def test_platform_admin_cannot_download_tenant_shipment_export(monkeypatch):
    from app.fastapi_routes import shipment_orders
    from app.infrastructure.auth import business_scope_gate

    admin = SimpleNamespace(id=1, tenant_id=None, role="admin", tier="admin", is_active=True)
    monkeypatch.setattr(business_scope_gate, "resolve_session_user", lambda _request: admin)
    monkeypatch.setattr(business_scope_gate, "resolve_product_sku", lambda: "enterprise")
    client = _client(shipment_orders.router)
    export = client.get("/api/shipment/shipment-records/export")
    download = client.get("/api/shipment/download/mine.xlsx")
    assert export.status_code == 403
    assert download.status_code == 403
    assert export.content[:2] != b"PK"
    assert download.content[:2] != b"PK"
