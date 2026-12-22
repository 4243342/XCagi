"""Verify the audit pack with actual signed installations and scoped host sessions."""

import json
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.db.models.user import Session as LoginSession
from app.enterprise.mod_entitlements import request_entitlement_scope, set_session_entitlements
from app.fastapi_routes.domains.agent.route_support import request_runtime_context
from app.fastapi_routes.mods_routes import get_mods_router
from app.infrastructure.mods import mod_manager
from app.infrastructure.mods.employee_registry import EmployeeRegistry
from app.infrastructure.mods.install_receipts import read_verified_install
from app.infrastructure.mods.package import ModPackage
from app.infrastructure.mods.registry import ModRegistry
from app.mod_sdk.data_key_audit import EMPLOYEE_ID, MODULE_ID, employee_audit_runner
from scripts.build_mod import build_xcemp
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor


def test_signed_audit_pair_rechecks_installation_and_current_session(
    tmp_path, monkeypatch, trusted_actor
):
    root = tmp_path / "mods"
    root.mkdir()
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    manager = mod_manager.ModManager(str(root))
    monkeypatch.setattr(mod_manager, "get_mod_manager", lambda: manager)
    monkeypatch.setattr(ModRegistry, "_instance", ModRegistry())
    signing_key = Ed25519PrivateKey.generate()
    key_file = tmp_path / "test-signing-key.pem"
    key_file.write_bytes(
        signing_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    monkeypatch.setattr(
        "app.infrastructure.mods.trusted_keys.load_trusted_public_keys",
        lambda: [signing_key.public_key()],
    )
    owner = trusted_actor(tenant_id=71, mod_id=MODULE_ID)
    worker = trusted_actor(tenant_id=71, mod_id=EMPLOYEE_ID)
    outsider = trusted_actor(tenant_id=72, mod_id=MODULE_ID)

    def grant(actor, products):
        with actor.factory.begin() as db:
            row = db.get(LoginSession, actor.session_row_id)
            row.market_user_id = 73
            row.entitled_mod_ids_json = json.dumps(products)

    grant(owner, [MODULE_ID])
    grant(worker, [EMPLOYEE_ID, MODULE_ID])
    grant(outsider, [MODULE_ID])
    host = FastAPI()
    host.include_router(get_mods_router())
    client = TestClient(host)
    mods = Path(__file__).resolve().parents[1] / "mods"
    with request_entitlement_scope():
        set_session_entitlements(
            market_user_id=73,
            market_username="audit-test",
            entitled_client_mod_ids={MODULE_ID, EMPLOYEE_ID},
        )

        package = ModPackage(str(mods / "tools" / MODULE_ID)).create_package(
            str(tmp_path / "packages"), include_signature=True, private_key=str(key_file)
        )
        ok, detail, _ = manager.install_mod_package(package, owner_scope="tenant:71")
        assert ok, detail
        assert read_verified_install(MODULE_ID, mods_root=str(root))["owner_scope"] == "tenant:71"
        assert mod_manager._register_single_mod_http_routes(host, manager, MODULE_ID)
        employees = EmployeeRegistry(str(root))
        employee_archive, _ = build_xcemp(
            mods / "_employees" / EMPLOYEE_ID,
            tmp_path / "packages",
            sign=True,
            private_key=key_file,
        )
        ok, detail = employees.install_from_package(str(employee_archive))
        assert ok, detail
    endpoint = f"/api/mod/{MODULE_ID}/audit"
    payload = {"csv_text": "id,qty\nA,1\nA,2\n,3", "key_columns": ["id"]}
    response = client.post(endpoint, headers=owner.headers, json=payload)
    assert response.status_code == 200, response.text
    original = response.json()["data"]
    assert original["duplicate_groups"] == [[1, 2]]
    assert original["missing_key_records"] == [3]
    run = employee_audit_runner(request_runtime_context(worker.request))
    assert run(payload) == original
    for remaining in ([MODULE_ID], [EMPLOYEE_ID]):
        grant(worker, remaining)
        with pytest.raises(PermissionError):
            run(payload)
    grant(worker, [MODULE_ID, EMPLOYEE_ID])
    assert run(payload) == original
    ok, detail = employees.uninstall_pack(EMPLOYEE_ID)
    assert ok, detail
    with pytest.raises(PermissionError):
        run(payload)
    assert client.post(endpoint, headers=owner.headers, json=payload).json()["data"] == original
    ok, detail = employees.install_from_package(str(employee_archive))
    assert ok, detail
    assert run(payload) == original
    assert client.post(endpoint, headers=outsider.headers, json=payload).status_code == 403
    grant(owner, [])
    assert client.post(endpoint, headers=owner.headers, json=payload).status_code == 403
    grant(owner, [MODULE_ID])
    assert client.post(endpoint, headers=owner.headers, json=payload).json()["data"] == original
    ok, detail = manager.uninstall_mod(MODULE_ID)
    assert ok, detail
    assert client.post(endpoint, headers=owner.headers, json=payload).status_code in (403, 404)
