"""Install the public CRM packages and exercise sales through their mounted HTTP routes."""

import json
import subprocess
import sys
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db import models as m
from app.db.db_base import Base
from app.db.models.permission import Permission, Role
from app.db.models.user import Session as LoginSession
from app.enterprise.mod_entitlements import request_entitlement_scope, set_session_entitlements
from app.fastapi_routes.mods_routes import get_mods_router
from app.infrastructure.mods import mod_manager
from app.infrastructure.mods.package import ModPackage
from app.infrastructure.mods.registry import ModRegistry
from app.infrastructure.tenant_scope import owned_tenant_scope
from app.mod_sdk.host_profile import get_protected_client_mod_ids
from app.mod_sdk.industry_baseline import (
    build_industry_baseline_plan,
    is_new_industry_choice_allowed,
)
from app.mod_sdk.industry_seed import open_industry_seed_mod_ids, seed_industry_mod
from app.utils.time import utc_now_naive

ROOT = Path(__file__).resolve().parents[1]
CRM = "xcagi-crm"
SUPPORT = "xcagi-crm-after-sales"
PLANNING = "xcagi-crm-sales-planning"


def test_crm_is_an_optional_system_outside_the_offline_industry_pool():
    packages = {CRM, SUPPORT, PLANNING}
    assert packages <= set(get_protected_client_mod_ids())
    assert not is_new_industry_choice_allowed(CRM, None)
    assert packages.isdisjoint(open_industry_seed_mod_ids())
    stage = subprocess.check_output(
        [sys.executable, ROOT / "scripts/package/read-open-industry-seed-ids.py"]
    )
    assert packages.isdisjoint(json.loads(stage))
    for mid in packages:
        assert not seed_industry_mod(mid)["success"]
    baseline = build_industry_baseline_plan("通用")
    assert packages.isdisjoint(baseline["required_mod_ids"])


def test_signed_install_sale_optional_service_and_revocation(tmp_path, monkeypatch):
    """Use real session rows, RBAC, signed installation receipts and the ERP transaction."""
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    root = tmp_path / "mods"
    root.mkdir()
    manager = mod_manager.ModManager(str(root))
    monkeypatch.setattr(mod_manager, "get_mod_manager", lambda: manager)
    monkeypatch.setattr(ModRegistry, "_instance", ModRegistry())
    key = Ed25519PrivateKey.generate()
    key_path = tmp_path / "sign.pem"
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    monkeypatch.setattr(
        "app.infrastructure.mods.trusted_keys.load_trusted_public_keys", lambda: [key.public_key()]
    )
    engine = create_engine(f"sqlite:///{tmp_path / 'host.sqlite'}")
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr("app.db.HostSessionLocal", factory)
    monkeypatch.setattr("app.db.session.SessionLocal", factory)
    Base.metadata.create_all(engine)
    session_id = "test-crm-owner"
    tenant = 837
    with factory.begin() as db:
        permissions = [
            Permission(name=code, code=code)
            for code in ("customer.view", "customer.edit", "tool.sales.create_order")
        ]
        db.add(Role(name="crm-sales", permissions=permissions))
        db.add(
            m.User(
                username="crm-sales", password="unused", role="crm-sales", tenant_id=tenant, id=101
            )
        )
        db.add(m.Product(name="样品", tenant_id=tenant, model_number="TEST-CRM"))
        db.flush()
        db.add(
            LoginSession(
                session_id=session_id,
                user_id=101,
                tenant_id=tenant,
                market_user_id=73,
                expires_at=utc_now_naive() + timedelta(hours=1),
                entitled_mod_ids_json=json.dumps([CRM]),
            )
        )
    app = FastAPI()
    app.include_router(get_mods_router())
    client = TestClient(app, headers={"X-Session-ID": session_id})

    def grant(*ids):
        with factory.begin() as db:
            db.query(LoginSession).filter_by(
                session_id=session_id
            ).one().entitled_mod_ids_json = json.dumps(ids)

    def install(mid):
        package = ModPackage(str(ROOT / "mods" / "system" / mid)).create_package(
            str(tmp_path / "packages"), include_signature=True, private_key=str(key_path)
        )
        # The desktop loader sees the authenticated installer's requested rights.
        with request_entitlement_scope():
            set_session_entitlements(
                market_user_id=73, market_username="crm-sales", entitled_client_mod_ids={CRM, mid}
            )
            ok, message, _ = manager.install_mod_package(package, owner_scope=f"tenant:{tenant}")
            assert ok, message
            assert mod_manager._register_single_mod_http_routes(app, manager, mid)

    base = f"/api/mod/{CRM}"
    service = f"/api/mod/{SUPPORT}/tickets"
    try:
        assert client.get(base + "/summary").status_code == 404
        install(CRM)

        def post(path, payload):
            response = client.post(base + path, json=payload)
            assert response.status_code == 200, response.text
            return response.json()["data"]

        lead = post(
            "/leads", {"name": "样品咨询", "company": "验收公司", "contact_name": "销售联系人"}
        )
        converted = post(f"/leads/{lead['id']}/convert", {})
        oid = converted["opportunity"]["id"]
        cid = converted["customer"]["id"]
        grant(CRM, PLANNING)
        install(PLANNING)
        verify_forecast(client, oid)
        grant(CRM)
        assert client.get(f"/api/mod/{PLANNING}/months/2026-12").status_code == 403
        quote = {
            "base_version": 0,
            "items": [{"product_name": "样品", "quantity": 2, "unit_price": 15}],
        }
        version = post(f"/opportunities/{oid}/quote", quote)["quote"]
        assert post(f"/opportunities/{oid}/quote", quote)["quote"]["id"] == version["id"]
        assert post(f"/opportunities/{oid}/quotes/1/confirm", {})["opportunity"]["stage"] == "won"
        assert client.get(service).status_code == 404
        grant(CRM, SUPPORT)
        install(SUPPORT)
        new = client.post(
            service,
            json={
                "customer_id": cid,
                "request_id": str(uuid4()),
                "subject": "包装破损",
                "description": "申请补寄包装",
            },
        )
        assert new.status_code == 201, new.text
        grant(CRM)
        assert client.get(service).status_code == 403
        assert client.get(base + "/summary").status_code == 200
        grant(SUPPORT)
        assert client.get(service).status_code == 403
        assert client.get(base + "/summary").status_code == 403
        assert client.get(f"/api/mods/runtime/{SUPPORT}").status_code == 403
        grant(CRM, SUPPORT)
        runtime = client.get(f"/api/mods/runtime/{SUPPORT}")
        assert runtime.status_code == 200, runtime.text
        entry = runtime.json()["data"]["entry_url"]
        assert client.get(entry).status_code == 200
        grant(CRM)
        assert client.get(entry).status_code == 403
        grant(CRM, SUPPORT)
        removed = client.delete(f"/api/mods/{SUPPORT}")
        assert removed.status_code == 200 and removed.json()["success"], removed.text
        assert client.get(service).status_code == 404
        install(SUPPORT)
        assert client.get(service + f"/{new.json()['id']}").json()["subject"] == "包装破损"
        with owned_tenant_scope(tenant), factory() as db:
            assert db.query(m.SalesOrder).filter_by(tenant_id=tenant).count() == 1
    finally:
        client.close()
        manager.unload_mod(PLANNING)
        manager.unload_mod(SUPPORT)
        manager.unload_mod(CRM)
        engine.dispose()


def verify_forecast(client, oid):
    month = f"/api/mod/{PLANNING}/months/2026-12"
    entry = {"amount": "150.50", "base_version": 0, "note": "客户确认预算"}
    path = f"{month}/opportunities/{oid}"
    assert client.post(path, json=entry).status_code == 409
    target = client.post(month + "/target", json={**entry, "amount": "200", "note": "团队月目标"})
    assert target.status_code == 200, target.text
    assert client.post(path, json=entry).json()["version"] == 1
    assert client.post(path, json=entry).json()["version"] == 1
    assert client.post(path, json={**entry, "amount": "175"}).status_code == 409
    revision = {**entry, "base_version": 1, "amount": "175", "note": "追加采购意向"}
    assert client.post(path, json=revision).json()["version"] == 2
    assert client.post(f"{month}/opportunities/{oid + 100}", json=entry).status_code == 404
    summary = client.get(month).json()
    assert (summary["forecast"], summary["gap"], summary["total"]) == ("175.00", "25.00", 1)
    history = client.get(f"{month}/history/{oid}").json()["records"]
    assert [row["amount"] for row in history] == ["175.00", "150.50"]
    assert client.get(f"/api/mod/{PLANNING}/months/2027-01").json()["target"] is None


def test_crm_requires_host_sdk_and_never_sells_the_api(tmp_path, monkeypatch):
    from app.infrastructure.mods.manifest import parse_manifest, validate_dependencies
    from app.mod_sdk import crm_workspace, industry_baseline

    folder = ROOT / "mods" / "system" / CRM
    raw = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    metadata = parse_manifest(str(folder))
    assert metadata is not None
    assert metadata.dependencies["host:crm-workspace"] == "==1"
    assert validate_dependencies(metadata, [])
    assert "host:crm-workspace" not in raw["required_entitlement_mod_ids"]

    # Same product version, absent API or incompatible API generation.
    with monkeypatch.context() as patch:
        patch.delattr(crm_workspace, "CRM_WORKSPACE_API_VERSION")
        assert not validate_dependencies(metadata, ["host:crm-workspace"])
    with monkeypatch.context() as patch:
        patch.setattr(crm_workspace, "CRM_WORKSPACE_API_VERSION", 2)
        assert not validate_dependencies(metadata, ["host:crm-workspace"])
    metadata.dependencies = {"host:future-crm": "==1"}
    assert not validate_dependencies(metadata, ["host:future-crm"])

    monkeypatch.setattr(industry_baseline, "_read_mod_manifest_json", lambda _: raw)
    assert industry_baseline._custom_line_spec(CRM)[1] == []
