from io import BytesIO
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook
from sqlalchemy import text

from app.fastapi_routes.domains.excel import excel_extract
from app.infrastructure.mods.mod_manager import import_mod_backend_py
from app.infrastructure.repositories.product_repository_export_mixin import ProductExportMixin
from app.infrastructure.tenant_scope import owned_tenant_scope
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor

MOD_ID = "xcagi-erp-domain-bridge"
MOD_DIR = Path(__file__).resolve().parents[2] / "mods" / "bridge" / MOD_ID
IMPORT_ROUTE = f"/api/mod/{MOD_ID}/products/import-sheet"


def test_product_sheet_persists_chinese_price_and_preserves_tenant_scope(
    trusted_actor, monkeypatch, tmp_path,
):
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    monkeypatch.setenv("XCAGI_TENANT_ALLOW_LEGACY_NULL_VISIBLE", "1")
    monkeypatch.setattr(excel_extract, "TEMP_EXCEL_DIR", str(tmp_path))
    monkeypatch.setattr("app.utils.path_io.path_utils.get_data_dir", lambda: str(tmp_path))
    owner = trusted_actor(tenant_id=7, role="user", permissions=["product.edit", "product.view"])
    other = trusted_actor(tenant_id=8, role="user", permissions=["product.edit", "product.view"])
    read_only = trusted_actor(tenant_id=7, role="read-only", permissions=["product.view"])
    engine = owner.factory.kw["bind"]
    monkeypatch.setattr(
        "app.infrastructure.persistence.compat_db.compat_db_base.get_sync_engine", lambda: engine,
    )
    blueprints = import_mod_backend_py(str(MOD_DIR), MOD_ID, "blueprints")
    app = FastAPI()
    app.include_router(excel_extract.router)
    blueprints.register_fastapi_routes(app, MOD_ID)
    with TestClient(app) as client:
        duplicate = Workbook()
        duplicate.active.append(["product_code", "product_name", "单价", " 单价 "])
        duplicate.active.append(["wrong-price", "防锈灰", 48, 0])
        duplicate_stream = BytesIO()
        duplicate.save(duplicate_stream)
        resp = client.post(
            "/api/excel/data/extract/upload?strict_headers=true",
            files={"excel_file": ("duplicate.xlsx", duplicate_stream.getvalue())},
            headers=owner.headers,
        )
        assert resp.status_code == 422, resp.text
        assert "C、D" in resp.json()["message"]
        assert "rows" not in resp.json()

        legacy_file = client.post(
            "/api/excel/data/extract/upload?strict_headers=true",
            files={"excel_file": ("legacy.xls", b"legacy-format")},
            headers=owner.headers,
        )
        assert legacy_file.status_code == 422
        assert "另存为 .xlsx" in legacy_file.json()["message"]

        workbook = Workbook()
        sheet = workbook.active
        sheet.append(["product_code", "product_name", "单价"])
        sheet.append(["0008", "防锈灰", 48])
        sheet.append(["0009", "试用品", 0])
        stream = BytesIO()
        workbook.save(stream)
        reply = client.post(
            "/api/excel/data/extract/upload?strict_headers=true",
            files={"excel_file": ("prices.xlsx", stream.getvalue())},
            headers=owner.headers,
        )
        assert reply.status_code == 200, reply.text
        extracted = reply.json()
        payload = {
            "file_name": "prices.xlsx",
            "data": extracted["rows"],
            "field_mapping": {header["value"]: header["value"] for header in extracted["headers"]},
            "options": {"skip_duplicates": True, "validate_before_import": True, "clean_data": True},
        }
        assert extracted["rows"][0]["单价"] == 48
        assert client.post(IMPORT_ROUTE, json=payload).status_code == 401
        assert client.post(IMPORT_ROUTE, json=payload, headers=read_only.headers).status_code == 403
        assert client.post(
            "/api/excel/data/import/products", json=payload, headers=owner.headers,
        ).status_code == 403

        conflict = {"data": [{"product_code": "no-write", "product_name": "冲突", "单价": 0,
                              "unit_price": 48}]}
        assert client.post(IMPORT_ROUTE, json=conflict, headers=owner.headers).status_code == 422
        contradiction = {**payload, "field_mapping": {"单价": "product_code"}}
        assert client.post(IMPORT_ROUTE, json=contradiction, headers=owner.headers).status_code == 422
        foreign = {"data": [{"product_code": "0008", "product_name": "防锈灰", "单价": 99}]}
        reply = client.post(IMPORT_ROUTE, json=foreign, headers=other.headers)
        assert (reply.status_code, reply.json()["imported"]) == (200, 1), reply.text

        reply = client.post(
            IMPORT_ROUTE, json={**payload, "tenant_id": 8}, headers=owner.headers,
        )
        assert reply.status_code == 200, reply.text
        assert reply.json() == {
            "success": True, "message": "", "imported": 2, "skipped": 0, "failed": 0,
        }
        reply = client.post(IMPORT_ROUTE, json=payload, headers=owner.headers)
        assert reply.json()["imported"] == 0 and reply.json()["skipped"] == 2

    with engine.connect() as independent:
        rows = independent.execute(text(
            "SELECT tenant_id, model_number, price FROM products ORDER BY tenant_id, model_number"
        )).all()
    assert rows == [(7, "0008", 48), (7, "0009", 0), (8, "0008", 99)]
    for tenant, expected in ((7, {"0008": 48, "0009": 0}), (8, {"0008": 99})):
        with owned_tenant_scope(tenant):
            exported = ProductExportMixin().export_to_excel()
        assert exported["success"], exported
        workbook = load_workbook(exported["file_path"], read_only=True)
        try:
            assert {r[0]: r[2] for r in list(workbook.active.values)[1:]} == expected
        finally:
            workbook.close()
