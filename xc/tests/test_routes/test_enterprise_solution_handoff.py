from datetime import timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import db as host_db
from app.application import enterprise_login_flow as flow
from app.application.enterprise_solution_handoff import enterprise_solution_plans
from app.application.tenant_rbac_app_service import TenantIdentityError
from app.application.tenant_workspace_prefs import workspace_life_identity
from app.db.models import Tenant, User, UserPreference, UserSession
from app.fastapi_routes import market_account
from app.utils.time import utc_now_naive

CODE = "MXE1-" + "x" * 43
SID = "solution-test-session"


@pytest.fixture
def host(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'desktop.sqlite3'}")
    for model in (User, Tenant, UserSession, UserPreference):
        model.__table__.create(engine)
    factory = sessionmaker(engine)
    monkeypatch.setattr(host_db, "HostSessionLocal", factory)
    monkeypatch.setattr("app.db.session.SessionLocal", factory)
    monkeypatch.setattr("app.application.desktop_admin_gate.is_desktop_runtime", lambda: True)
    monkeypatch.setattr(flow, "_is_desktop_runtime", lambda: True)
    with factory.begin() as db:
        db.add(User(id=2, username="customer", password="unused", tier="enterprise",
                    market_user_id=17, tenant_id=4, account_tier="pro"))
        db.flush()
        db.add(Tenant(id=4, code="factory", owner_user_id=2))
        db.add(UserSession(session_id=SID, user_id=2, tenant_id=4, market_user_id=17,
                           market_access_token="market-test-account", market_is_enterprise=True,
                           expires_at=utc_now_naive() + timedelta(hours=1)))
    yield factory
    engine.dispose()


def market_plan():
    return {"market_user_id": 17, "workspace_life_id": workspace_life_identity(2)["life_id"],
            "work_order_no": "WO-test", "summary": "复核入库验收", "status": "redeemed",
            "delivery_scope": "导入样品，由库管复核。", "pricing_status": "pending_quote"}


@pytest.mark.asyncio
async def test_redeem_then_read_same_plan_in_original_workspace(host, workspace_prefs_app, monkeypatch):
    plan = market_plan()
    market = AsyncMock(side_effect=[{"ok": True, "plan": plan}, {"ok": True, "plans": [plan]}])
    monkeypatch.setattr(market_account, "_proxy_json", market)
    rows = await enterprise_solution_plans(2, SID, invitation=CODE)
    submitted = market.await_args
    assert submitted.args == ("POST", "/api/enterprise-solutions/redeem")
    assert submitted.kwargs["json_body"] == {"code": CODE, "workspace_life_id": plan["workspace_life_id"]}
    assert submitted.kwargs["authorization"] == "market-test-account"
    assert submitted.kwargs["sensitive"] and submitted.kwargs["retries"] == 1
    with TestClient(workspace_prefs_app) as client:
        response = client.get("/api/workspace/enterprise-solutions", headers={"X-Session-ID": SID})
    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "private, no-store"
    assert response.json()["plans"] == rows == [{"work_order_no": "WO-test", "summary": "复核入库验收",
                                                "delivery_scope": "导入样品，由库管复核。", "pricing_status": "pending_quote"}]
    assert market.await_args.args == ("GET", "/api/enterprise-solutions/mine?workspace_life_id=" + plan["workspace_life_id"])


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["foreign_account", "other_workspace", "unredeemed", "scope_revoked_in_flight"])
async def test_desktop_refuses_changed_plan_or_scope(host, monkeypatch, change):
    plan = market_plan()

    async def changed_response(*args, **kwargs):
        if change == "foreign_account":
            plan["market_user_id"] = 31
        elif change == "other_workspace":
            plan["workspace_life_id"] = str(uuid4())
        elif change == "unredeemed":
            plan["status"] = "confirmed"
        else:
            with host.begin() as db:
                db.query(UserSession).filter_by(session_id=SID).delete()
        return {"ok": True, "plans": [plan]}

    monkeypatch.setattr(market_account, "_proxy_json", changed_response)
    with pytest.raises(TenantIdentityError):
        await enterprise_solution_plans(2, SID)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["member", "impersonating", "wrong_tenant", "wrong_actor"])
async def test_requires_original_owner_session_before_network(host, monkeypatch, change):
    market = AsyncMock()
    monkeypatch.setattr(market_account, "_proxy_json", market)
    with host.begin() as db:
        row = db.query(UserSession).filter_by(session_id=SID).one()
        if change == "member":
            db.get(Tenant, 4).owner_user_id = None
        elif change == "impersonating":
            row.impersonating_market_user_id = 99
        elif change == "wrong_tenant":
            row.tenant_id = 9
    with pytest.raises(TenantIdentityError):
        await enterprise_solution_plans(8 if change == "wrong_actor" else 2, SID, invitation=CODE)
    market.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("entitled", [True, False])
async def test_enterprise_login_routes_only_verified_new_company_invitation(host, monkeypatch, entitled):
    from fastapi import BackgroundTasks

    from app.application import tenant_subscription_app_service
    from app.application.enterprise_login_finalize import finalize_enterprise_login
    from app.enterprise import mod_entitlements

    market = AsyncMock(return_value={"ok": True, "plan": market_plan()})
    monkeypatch.setattr(market_account, "_proxy_json", market)
    monkeypatch.setattr(mod_entitlements, "refresh_session_entitlements_from_market", AsyncMock(return_value=set()))
    monkeypatch.setattr(mod_entitlements, "reload_enterprise_mods_after_login", AsyncMock())
    monkeypatch.setattr(tenant_subscription_app_service, "apply_paid_plan_for_user", lambda **kw: entitled)
    market_result = {"success": True, "token": "market-test-account", "is_enterprise": True,
                     "account_state": "active", "desktop_access": True, "active_plan_id": "saas-permanent-standard",
                     "raw": {"user": {"id": 17, "username": "customer", "company": "customer"}}}
    result = await finalize_enterprise_login(
        result={"success": True, "user": {"id": 2}}, session_id=SID, market_result=market_result,
        account_kind="enterprise", username="customer", sku="enterprise", invitation_code=CODE,
        background_tasks=BackgroundTasks()
    )
    assert result["success"] is entitled
    assert CODE not in str(result)
    if entitled:
        assert result["enterprise_solution_work_order"] == "WO-test"
        assert market.await_args.args == ("POST", "/api/enterprise-solutions/redeem")
    else:
        market.assert_not_called()


def configured_plan():
    item = {"kind": "system", "status": "ready", "name": "入库", "package_id": "inventory",
            "version": "1.0", "sha256": "b" * 64}
    pending = {"kind": "custom", "status": "pending_custom", "name": "批次校验"}
    return dict(market_plan(), landing_contact_id=14, approval_digest="a" * 64,
                package_access={"inventory": True}, package_install_modes={"inventory": "workspace"},
                manifest={"steps": [{"action": "入库", "items": [item, pending]},
                                    {"action": "复核", "items": [item]}]})


def test_apply_deduplicates_checks_entitlement_and_recovers_receipt(
    host, workspace_prefs_app, monkeypatch,
):
    from app.application import enterprise_solution_configuration as config
    from app.fastapi_routes import mod_store_routes

    plan = configured_plan()
    attempts = []
    receipt_writes = []
    available = False
    drop_reply = True

    async def market(method, path, **kw):
        nonlocal drop_reply
        if method == "GET":
            return {"ok": True, "plans": [plan]}
        body = kw["json_body"]
        assert path == "/api/enterprise-solutions/14/receipt"
        assert body["previous_receipt_id"] == (plan.get("configuration_receipt") or {}).get("receipt_id")
        receipt_writes.append(body)
        plan["configuration_receipt"] = body.copy()
        if drop_reply:
            drop_reply = False
            raise OSError("connection interrupted after commit")
        return {"ok": True, "receipt": body}

    async def install(item, authorization, authorize):
        nonlocal available
        assert await authorize({"id": item["package_id"], "scope": "global"}) == ""
        assert authorization == "Bearer market-test-account"
        attempts.append(item["package_id"])
        available = True
        return mod_store_routes.ModStoreInstallResult(success=True, message="ok")

    class Packages:
        from_solution = staticmethod(install)

    def proof(request, scope, item):
        return ("verified", "已核验") if available else ("pending", "待配置")

    monkeypatch.setattr(market_account, "_proxy_json", market)
    monkeypatch.setattr(mod_store_routes, "_packages", Packages)
    monkeypatch.setattr(config, "_proof", proof)
    base = "/api/workspace/enterprise-solutions/WO-test"
    with TestClient(workspace_prefs_app) as client:
        def call(method, verb):
            response = client.request(
                method, base + "/" + verb,
                headers={"X-Session-ID": SID, "If-Match": f'"{plan["approval_digest"]}"'},
            )
            assert response.status_code == 200, response.text
            return response.json()

        initial = call("GET", "verification")
        assert [x["status"] for x in initial["items"]] == ["pending", "pending_custom", "pending"]
        assert not receipt_writes and not attempts
        first = call("POST", "apply")
        assert [x["status"] for x in first["items"]] == ["verified", "pending_custom", "verified"]
        assert first["reported"] is False
        checked = call("GET", "verification")
        assert checked["reported"] is True and checked["items"] == first["items"]
        assert len(receipt_writes) == 1 and attempts == ["inventory"]
        saved = plan["configuration_receipt"]
        for changes in [
            {"approval_digest": "b" * 64}, {"workspace_life_id": str(uuid4())},
            {"receipt_id": ""}, {"items": [{**saved["items"][0], "step_index": False}, *saved["items"][1:]]},
        ]:
            plan["configuration_receipt"] = {**saved, **changes}
            assert call("GET", "verification")["reported"] is False
        plan["configuration_receipt"] = saved
        assert call("POST", "apply")["reported"] is True
        assert attempts == ["inventory"]
        plan["package_access"]["inventory"] = False
        revoked = call("GET", "verification")
        assert revoked["reported"] is False
        assert [x["status"] for x in revoked["items"]] == ["failed", "pending_custom", "failed"]
        assert len(receipt_writes) == 1
        call("POST", "apply")
        assert attempts == ["inventory"]


@pytest.mark.parametrize("corrupt", ["duplicate", "unsafe_id", "pending_with_package", "bad_digest"])
def test_invalid_manifest_never_reaches_installer(host, workspace_prefs_app, monkeypatch, corrupt):
    from copy import deepcopy

    from app.fastapi_routes import mod_store_routes

    plan = configured_plan()
    steps = deepcopy(plan["manifest"]["steps"])
    plan["manifest"]["steps"] = steps
    if corrupt == "duplicate":
        steps[-1]["items"] = [dict(steps[0]["items"][0], version="2.0")]
    elif corrupt == "unsafe_id":
        steps[0]["items"][0]["package_id"] = "../other"
    elif corrupt == "bad_digest":
        steps[0]["items"][0]["sha256"] = "unverified"
    else:
        steps[0]["items"][1]["package_id"] = "forged"
    monkeypatch.setattr(market_account, "_proxy_json", AsyncMock(return_value={"ok": True, "plans": [plan]}))
    monkeypatch.setattr(mod_store_routes, "_packages", lambda: pytest.fail("invalid plan reached installer"))
    with TestClient(workspace_prefs_app) as client:
        response = client.post("/api/workspace/enterprise-solutions/WO-test/apply", headers={"X-Session-ID": SID})
        assert response.status_code == 403


@pytest.mark.asyncio
async def test_employee_archive_checked_against_real_installed_tree(tmp_path, monkeypatch):
    import hashlib
    import json
    import logging

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from app.fastapi_routes.mod_store.packages import PackageInstaller
    from app.infrastructure.mods import solution_employee_proof
    from app.infrastructure.mods.artifact_package import peek_artifact
    from app.infrastructure.mods.employee_registry import EmployeeRegistry
    from app.infrastructure.mods.package import ModPackage
    from app.mod_sdk import tenant_employee_packs

    registry = EmployeeRegistry(str(tmp_path / "mods"))
    monkeypatch.setattr(solution_employee_proof, "get_employee_registry", lambda: registry)
    monkeypatch.setattr(tenant_employee_packs, "_record_path", lambda: tmp_path / "employee-owners.json")
    monkeypatch.setattr("app.mod_sdk.employee_runtime.refresh_employee_pack_runtime", lambda pid: {})
    key = Ed25519PrivateKey.generate()
    private = tmp_path / "key.pem"
    private.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    monkeypatch.setattr("app.infrastructure.mods.trusted_keys.load_trusted_public_keys", lambda: [key.public_key()])
    source = tmp_path / "source"
    source.mkdir()
    manifest = {"id": "inventory-worker", "name": "库管", "version": "1.0", "artifact": "employee_pack",
                "scope": "global", "employee": {"id": "inventory-worker"}}
    (source / "manifest.json").write_text(json.dumps(manifest))
    from pathlib import Path
    archive = ModPackage(str(source)).create_package(str(tmp_path), private_key=str(private))
    raw = Path(archive).read_bytes()
    item = {"kind": "employee", "package_id": manifest["id"], "version": "1.0",
            "sha256": hashlib.sha256(raw).hexdigest()}

    async def download(path, target, *, headers):
        assert path.startswith("/packages/inventory-worker/")
        target.write_bytes(raw)
        return {}

    async def authorize(received):
        assert received == manifest
        return ""

    packages = PackageInstaller(get_json=AsyncMock(), download=download, normalize_catalog=str,
                                normalize_upload=str, artifact=peek_artifact, mods=lambda: None,
                                employees=lambda: registry, foundation=AsyncMock(), logger=logging.getLogger(__name__))
    with pytest.raises(ValueError):
        await packages.from_solution(dict(item, version="2.0"), "Bearer test", authorize)
    assert not registry.list_packs()
    assert (await packages.from_solution(item, "Bearer test", authorize)).success
    assert solution_employee_proof.verified_employee_manifest(item) == manifest
    (tmp_path / "mods/_employees/inventory-worker/manifest.json").write_text("{}")
    assert solution_employee_proof.verified_employee_manifest(item) is None


def test_entitlement_revoked_during_download_prevents_public_install(host, workspace_prefs_app, monkeypatch):
    from app.application import enterprise_solution_configuration as config
    from app.fastapi_routes import mod_store_routes

    plan = configured_plan()
    events = []

    async def market(method, path, **kw):
        if method == "GET":
            return {"ok": True, "plans": [plan]}
        events.extend(kw["json_body"]["items"])
        return {"ok": True, "receipt": kw["json_body"]}

    class Packages:
        async def from_solution(self, item, token, authorize):
            plan["package_access"] = {}
            await authorize({"id": item["package_id"], "scope": "global"})
            pytest.fail("installer mutated storage after entitlement disappeared")

    monkeypatch.setattr(market_account, "_proxy_json", market)
    monkeypatch.setattr(mod_store_routes, "_packages", Packages)
    monkeypatch.setattr(config, "_proof", lambda *args: ("pending", "尚未安装"))
    with TestClient(workspace_prefs_app) as client:
        res = client.post("/api/workspace/enterprise-solutions/WO-test/apply", headers={"X-Session-ID": SID})
        assert res.status_code == 200
        assert [row["status"] for row in events] == ["failed", "pending_custom", "failed"]


def test_live_verification_detects_unload_and_does_not_create_missing_receipts(
    tmp_path, monkeypatch,
):
    import hashlib
    from types import SimpleNamespace

    from app.application.enterprise_solution_configuration import _proof
    from app.application.enterprise_solution_handoff import _Scope
    from app.infrastructure.mods import install_receipts, mod_manager

    root = tmp_path / "mods"
    pid = "sample-system"
    installed = root / pid
    receipt_dir = root / ".install-receipts" / pid
    item = {"package_id": pid, "kind": "system", "version": "1.0", "sha256": "a" * 64}
    scope = _Scope(1, "life", "tenant:1", "token")
    active = SimpleNamespace(version=item["version"], mod_path=str(installed))
    manager = SimpleNamespace(mods_root=str(root), get_mod=lambda _: active)
    monkeypatch.setattr(mod_manager, "get_mod_manager", lambda: manager)
    assert _proof(None, scope, item)[0] == "pending"
    assert not receipt_dir.exists()
    receipt_dir.mkdir(parents=True)
    (receipt_dir / "receipt.json").write_text("{}")
    installed.mkdir()
    manifest = b'{"id":"sample-system","scope":"global"}'
    (installed / "manifest.json").write_bytes(manifest)
    proof = {"package_version": item["version"], "package_sha256": item["sha256"], "requires_restart": False,
             "owner_scope": "", "runtime_process_id": install_receipts.PROCESS_ID, "runtime_status": "backend_loaded",
             "file_sha256": {"manifest.json": hashlib.sha256(manifest).hexdigest()}, "installed_root": str(installed)}
    monkeypatch.setattr(install_receipts, "read_verified_install", lambda *args, **kwargs: proof)
    assert _proof(None, scope, item)[0] == "verified"
    runtime_ui = b'{"id":"sample-system","scope":"global","frontend":{"runtime":{"sdk_version":1}},"backend":{"entry":"http_api"}}'
    (installed / "manifest.json").write_bytes(runtime_ui)
    proof["file_sha256"]["manifest.json"] = hashlib.sha256(runtime_ui).hexdigest()
    assert _proof(None, scope, item)[0] == "http_pending"
    proof["runtime_status"] = "running"
    assert _proof(None, scope, item)[0] == "verified"
    active = None
    assert _proof(None, scope, item)[0] == "pending"



@pytest.mark.parametrize("kind", ["system", "employee"])
@pytest.mark.parametrize("mode", ["market_managed", None])
def test_shared_paid_or_unclassified_preinstall_stays_pending(
    host, workspace_prefs_app, monkeypatch, kind, mode
):
    from app.application import enterprise_solution_configuration as config
    from app.fastapi_routes import mod_store_routes

    plan = configured_plan()
    plan["manifest"]["steps"][0]["items"][0]["kind"] = kind
    plan["package_install_modes"] = {"inventory": mode} if mode else {}
    assert plan["package_access"]["inventory"] is True
    def must_not_run(*args, **kwargs):
        pytest.fail("a host-global installation cannot confer this workspace's paid rights")
    monkeypatch.setattr(config, "_proof", must_not_run)
    monkeypatch.setattr(mod_store_routes, "_packages", must_not_run)
    async def market(method, path, **kwargs):
        if method == "GET":
            return {"ok": True, "plans": [plan]}
        return {"ok": True, "receipt": kwargs["json_body"]}
    monkeypatch.setattr(market_account, "_proxy_json", market)
    with TestClient(workspace_prefs_app, headers={"X-Session-ID": SID}) as client:
        base = "/api/workspace/enterprise-solutions/WO-test"
        for response in (client.get(base + "/verification"), client.post(base + "/apply")):
            assert response.status_code == 200
            rows = response.json()["items"]
            assert [row["status"] for row in rows] == ["pending", "pending_custom", "pending"]
            assert ("已购资产" if mode else "尚未确认") in rows[0]["detail"]


@pytest.mark.asyncio
async def test_conversion_to_paid_while_downloading_defers_before_install(
    host, workspace_prefs_app, monkeypatch
):
    from app.application import enterprise_solution_configuration as config
    from app.fastapi_routes import mod_store_routes

    plan = configured_plan()
    async def market(method, path, **kwargs):
        return {"ok": True, "plans": [plan]} if method == "GET" else {"ok": True, "receipt": kwargs["json_body"]}
    class Packages:
        async def from_solution(self, item, token, authorize):
            plan["package_install_modes"]["inventory"] = "market_managed"
            await authorize({"id": item["package_id"], "scope": "global"})
            pytest.fail("changed market delivery policy must stop local publication")
    monkeypatch.setattr(market_account, "_proxy_json", market)
    monkeypatch.setattr(mod_store_routes, "_packages", Packages)
    monkeypatch.setattr(config, "_proof", lambda *args: ("pending", "尚未安装"))
    with TestClient(workspace_prefs_app, headers={"X-Session-ID": SID}) as client:
        result = client.post("/api/workspace/enterprise-solutions/WO-test/apply").json()
    assert result["items"][0]["status"] == "pending" and "已购资产" in result["items"][0]["detail"]



def test_apply_registers_required_http_api_and_verify_is_read_only(host, workspace_prefs_app, monkeypatch):
    from app.application import enterprise_solution_configuration as config
    from app.fastapi_routes import mod_store_routes
    from app.infrastructure.mods import mod_manager

    plan = configured_plan()
    calls = []
    ready = False
    def mount(pid, sid):
        calls.append((pid, sid))
        # A mount-attempt result alone cannot be reported as runtime proof.
        return True
    def proof(*args):
        return ("verified", "后端已注册") if ready else ("http_pending", "后端接口尚未就绪")
    async def market(method, path, **kwargs):
        return {"ok": True, "plans": [plan]} if method == "GET" else {"ok": True, "receipt": kwargs["json_body"]}
    monkeypatch.setattr(market_account, "_proxy_json", market)
    monkeypatch.setattr(config, "_proof", proof)
    monkeypatch.setattr(mod_manager, "ensure_mod_api_ready", mount)
    monkeypatch.setattr(mod_store_routes, "_packages", lambda: pytest.fail("published package must not download again"))
    with TestClient(workspace_prefs_app, headers={"X-Session-ID": SID}) as client:
        base = "/api/workspace/enterprise-solutions/WO-test"
        assert client.get(base + "/verification").json()["items"][0]["status"] == "pending"
        assert not calls
        assert client.post(base + "/apply").json()["items"][0]["status"] == "pending"
        assert calls == [("inventory", SID)]
        ready = True
        assert client.get(base + "/verification").json()["items"][0]["status"] == "verified"
        assert calls == [("inventory", SID)]


@pytest.mark.parametrize("method,action", [("POST", "apply"), ("GET", "verification")])
def test_changed_approval_stops_before_desktop_configuration(
    host, workspace_prefs_app, monkeypatch, method, action
):
    from app.application import enterprise_solution_configuration as config

    plan = configured_plan()

    async def market(verb, path, **kwargs):
        assert verb == "GET"
        return {"ok": True, "plans": [plan]}

    monkeypatch.setattr(market_account, "_proxy_json", market)
    touched = []

    async def check(self, item, apply):
        touched.append("configure")
        return "verified", "original"

    async def report(self, items):
        touched.append("report")
        return True

    monkeypatch.setattr(config._DesktopPlan, "check_item", check)
    monkeypatch.setattr(config._DesktopPlan, "report", report)
    with TestClient(workspace_prefs_app) as client:
        response = client.request(
            method,
            "/api/workspace/enterprise-solutions/WO-test/" + action,
            headers={"X-Session-ID": SID, "If-Match": '"' + "b" * 64 + '"'},
        )
    assert not touched
    assert response.status_code == 412


def test_apply_does_not_confirm_another_receipt_id(host, workspace_prefs_app, monkeypatch):
    from app.application import enterprise_solution_configuration as config

    plan = configured_plan()
    writes = []

    async def market(method, path, **kw):
        if method == "GET":
            return {"ok": True, "plans": [plan]}
        writes.append(kw["json_body"])
        return {"ok": True, "receipt": {**writes[-1], "receipt_id": str(uuid4())}}

    monkeypatch.setattr(market_account, "_proxy_json", market)
    monkeypatch.setattr(config, "_proof", lambda *args: ("verified", "已核验"))
    with TestClient(workspace_prefs_app) as client:
        response = client.post(
            "/api/workspace/enterprise-solutions/WO-test/apply", headers={"X-Session-ID": SID}
        )
        assert response.status_code == 200
        assert response.json()["reported"] is False
        assert len(writes) == 1
