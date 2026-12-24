"""Regression coverage for proven mobile root causes (500s, IDOR, tenant isolation, CSRF)."""

from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.application import approval_workspace_app_service as approval_svc
from app.db.models import User
from app.db.models.approval import (
    ApprovalFlow,
    ApprovalFlowNode,
    ApprovalRecord,
    ApprovalRequest,
)
from app.db.models.inventory import InventoryLedger, Warehouse
from app.db.models.product import Product
from app.domain.shared_services.ai_action_audit_service import ensure_ai_action_audit_table
from app.fastapi_routes.mobile_extensions.read_models import (
    MobileReadModels,
    MobileReadModelsPorts,
)
from app.fastapi_routes.mobile_extensions.routes_payment import PaymentRoutes
from app.fastapi_routes.mobile_extensions.routes_worklists import (
    WorklistRoutes,
    WorklistRoutesPorts,
)
from app.fastapi_routes.mobile_extensions.routes_workspace import WorkspaceRoutes
from app.middleware.csrf import CSRFMiddleware, _csrf_exempt_public_auth


def test_mobile_register_csrf_exempt_but_cookie_web_register_keeps_csrf(monkeypatch):
    monkeypatch.delenv("XCAGI_CSRF_EXEMPT_AUTH", raising=False)
    for path, expected in (
        ("/api/mobile/v1/auth/register", True),
        ("/api/mobile/v1/auth/login", True),
        ("/api/auth/register", False),
    ):
        scope = {"type": "http", "method": "POST", "path": path, "headers": []}
        assert _csrf_exempt_public_auth(scope) is expected

    csrf_app = FastAPI()

    @csrf_app.post("/api/mobile/v1/auth/register")
    def csrf_mobile():
        return {"reached": True}

    @csrf_app.post("/api/auth/register")
    def csrf_web():
        return {"reached": True}

    csrf_app.add_middleware(CSRFMiddleware)
    client = TestClient(csrf_app)
    resp = client.post("/api/mobile/v1/auth/register", json={"username": "qa_reg_user"})
    assert resp.status_code == 200 and resp.json() == {"reached": True}
    assert client.post("/api/auth/register", json={"username": "qa_reg_user"}).status_code == 403


def test_payment_plans_proxy_failure_returns_jsonresponse_status_not_500():
    async def failing_proxy(*args, **kwargs):
        return {"__proxy_error__": True, "status_code": 503, "payload": {"message": "市场维护中"}}

    user = SimpleNamespace(id=11, tenant_id=2, is_active=True)
    ports = SimpleNamespace(
        mobile_market_authorization=lambda request, u: "Bearer market-token",
        mobile_unauthorized_response=lambda: {"success": False, "code": 401},
        market_base_url=lambda: "https://xiu-ci.com",
        market_proxy=failing_proxy,
        mobile_checkout_sign_body=lambda *a: {},
        normalize_mobile_payment_channel=lambda v: "mobile_h5",
        auth_header=lambda *a: "Bearer market-token",
        latest_market_token=lambda *a: "market-token",
        mobile_checkout_url=lambda *a: "",
    )
    app = FastAPI()
    app.include_router(PaymentRoutes(ports, lambda: user).router, prefix="/api/mobile/v1")
    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.get(
            "/api/mobile/v1/payment/plans", headers={"Authorization": "Bearer mobile"}
        )
    assert resp.status_code == 503, resp.text
    body = resp.json()
    assert body["success"] is False and "套餐" in body["message"]


def test_onboarding_json_response_error_keeps_422_not_500_serialization_error(monkeypatch):
    monkeypatch.setattr(
        "app.mod_sdk.industry_baseline.industry_choice_error",
        lambda industry_id, user: "该行业暂不开放",
    )
    user = SimpleNamespace(id=11, tenant_id=2, tier="enterprise", personal_plan=False)
    app = FastAPI()
    app.include_router(
        WorkspaceRoutes(SimpleNamespace(), lambda: user).router,
        prefix="/api/mobile/v1",
    )
    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.post(
            "/api/mobile/v1/onboarding/select-industry",
            json={"industry_id": "manufacturing"},
        )
    assert resp.status_code == 422, resp.text
    assert resp.json()["message"] == "该行业暂不开放"


def test_mobile_route_handlers_declare_no_strict_dict_response_model():
    import json
    import subprocess
    import sys

    expected = (
        "/auth/register",
        "/payment/plans",
        "/payment/checkout",
        "/payment/query/{out_trade_no}",
        "/onboarding/industries",
        "/onboarding/industry-baseline",
        "/onboarding/select-industry",
        "/mod-store/install-host-foundation",
        "/mod-store/install-industry-seed",
        "/mod-store/install",
        "/mod-store/install-customer-delivery-seed",
    )
    code = """
import json, sys
from app.http.route_inventory import iter_effective_routes
from app.fastapi_routes import mobile_api, mobile_api_extensions  # noqa: F401
expected = set(json.loads(sys.argv[1]))
by_path = {}
for r in iter_effective_routes(mobile_api.router.routes):
    path = r.path.removeprefix("/api/mobile/v1")
    if path in expected:
        model = getattr(r, "response_model", None)
        by_path[path] = None if model in (None, object) else str(model)
print(json.dumps(by_path))
"""
    out = subprocess.run(
        [sys.executable, "-c", code, json.dumps(list(expected))],
        capture_output=True,
        text=True,
        check=True,
    )
    by_path = json.loads(out.stdout.strip().splitlines()[-1])
    assert set(by_path) == set(expected)
    assert all(model is None for model in by_path.values()), by_path


def test_intelligence_snapshot_degrades_safely_when_owner_unverified(monkeypatch):
    import asyncio

    from app.application.tenant_workspace_prefs import (
        WorkspaceIdentityHostRequired,
        workspace_prefs_revision,
    )
    from app.fastapi_routes import workspace_prefs_routes as prefs_routes

    def unverified(actor_id):
        raise ValueError("life_enterprise_owner_unavailable")

    monkeypatch.setattr(prefs_routes, "workspace_life_identity", unverified)
    snapshot = prefs_routes._intelligence_snapshot(9, "tenant:3", True, {})
    enriched = asyncio.run(prefs_routes._with_subscription(9, snapshot))
    assert enriched["life_identity"] is None
    assert enriched["subscription_level"] is None
    assert enriched["level"] is None
    assert enriched["effective_autonomy_level"] is None
    assert isinstance(enriched["entitled_autonomy_level"], int)
    assert enriched["entitled_autonomy_level"] == 1

    def host_required(actor_id):
        raise WorkspaceIdentityHostRequired("passive")

    monkeypatch.setattr(prefs_routes, "workspace_life_identity", host_required)
    with pytest.raises(WorkspaceIdentityHostRequired):
        prefs_routes._intelligence_snapshot(9, "tenant:3", True, {})


@pytest.fixture
def worklist_env(tmp_path, monkeypatch):
    engine = create_engine(
        f"sqlite+pysqlite:///{tmp_path / 'mobile.db'}",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    from app.db.db_base import Base

    Base.metadata.create_all(engine, checkfirst=True)
    ensure_ai_action_audit_table(engine)

    @contextmanager
    def open_db():
        db = Session(engine, expire_on_commit=False)
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    from app.mod_sdk import wms_workspace

    monkeypatch.setattr(approval_svc, "get_db", open_db)
    monkeypatch.setattr(wms_workspace, "get_db", open_db)
    monkeypatch.setattr(approval_svc, "notify_mobile_user", lambda *a, **k: None)

    from app.application.auth_app_service import get_auth_app_service

    allowed_permissions: dict[int, set[str]] = {}
    monkeypatch.setattr(
        type(get_auth_app_service()),
        "has_permission",
        lambda self, u, code: code in allowed_permissions.get(u.id, set()),
    )

    session_users = {"sess-a": 1, "sess-b": 2, "sess-c": 3, "sess-d": 4}
    monkeypatch.setattr(
        approval_svc,
        "_resolve_actor",
        lambda *a, **k: session_users.get(a[0].headers.get("x-session-id") or ""),
    )

    def test_worklist_scope(user, permission=None):
        tenant = getattr(user, "tenant_id", None)
        uid = getattr(user, "id", None)
        if type(tenant) is not int or tenant <= 0 or type(uid) is not int or uid <= 0:
            return None
        with open_db() as host:
            actor = host.get(User, uid)
            if actor is None or not actor.is_active or actor.tenant_id != tenant:
                return None
        if permission and permission not in allowed_permissions.get(uid, set()):
            return None
        return uid, tenant

    class _TestReadModels(MobileReadModels):
        def worklist_scope(self, user, permission=None):
            return test_worklist_scope(user, permission)

    current: dict[str, object] = {"user": None}
    read_models = _TestReadModels(MobileReadModelsPorts(database=open_db))
    app = FastAPI()
    app.include_router(
        WorklistRoutes(
            WorklistRoutesPorts(
                read_models=read_models,
                employee_ssot_payload=lambda *a: {},
                session_owner=lambda sid: session_users.get(sid),
                session_id=lambda req: req.headers.get("x-session-id", ""),
            ),
            lambda: current["user"],
        ).router,
        prefix="/api/mobile/v1",
    )
    client = TestClient(app)

    with open_db() as db:
        for uid, tid, name in (
            (1, 1, "approver"),
            (2, 1, "applicant"),
            (3, 1, "outsider"),
            (4, 2, "cross-tenant"),
        ):
            db.add(User(id=uid, tenant_id=tid, username=name, password="fixture", is_active=True))
        db.add(
            ApprovalFlow(
                id=1,
                flow_key="purchase_review",
                flow_name="采购审批",
                business_type="purchase",
                allow_transfer=False,
                allow_delegate=False,
            )
        )
        db.add(
            ApprovalFlowNode(
                id=1,
                flow_id=1,
                node_order=1,
                node_name="主管审批",
                approver_type="user",
                approver_ids="[1]",
            )
        )
        db.add(
            ApprovalRequest(
                id=100,
                request_no="APR-100",
                flow_id=1,
                business_type="purchase",
                tenant_id=1,
                applicant_id=2,
                title="采购申请",
                current_node_id=1,
                current_node_order=1,
                status="pending",
            )
        )

    from app.domain.context.current_request import owned_tenant_scope

    for tenant, prefix, qty in ((1, "T1", 5), (2, "T2", 99)):
        with owned_tenant_scope(tenant), open_db() as db:
            product = Product(
                model_number=f"{prefix}-P", name=f"{prefix}-螺丝", unit="盒", tenant_id=tenant
            )
            warehouse = Warehouse(
                code=f"{prefix}-W", name=f"{prefix}仓", status="active", tenant_id=tenant
            )
            db.add_all([product, warehouse])
            db.flush()
            db.add(
                InventoryLedger(
                    tenant_id=tenant,
                    product_id=product.id,
                    warehouse_id=warehouse.id,
                    quantity=qty,
                    available_quantity=qty,
                    reserved_quantity=0,
                    unit="盒",
                )
            )

    def as_user(uid, sid, tenant_id):
        current["user"] = (
            None if uid is None else SimpleNamespace(id=uid, tenant_id=tenant_id, is_active=True)
        )

    return SimpleNamespace(
        client=client,
        as_user=as_user,
        open_db=open_db,
        allowed_permissions=allowed_permissions,
    )


def test_mobile_approval_detail_and_decision_participant_and_session_scoped(worklist_env):
    env = worklist_env
    url = "/api/mobile/v1/approval/requests/100"

    # Unauthenticated
    env.as_user(None, "", 1)
    env_client = env.client
    assert env_client.get(url).status_code == 401

    # Applicant (id=2) may view own detail
    env.as_user(2, "sess-b", 1)
    detail = env_client.get(url, headers={"X-Session-ID": "sess-b"})
    assert detail.status_code == 200, detail.text
    assert detail.json()["data"]["id"] == 100

    # Same-tenant outsider (id=3) must NOT read detail (legacy get_request_detail had no check)
    env.as_user(3, "sess-c", 1)
    assert env_client.get(url, headers={"X-Session-ID": "sess-c"}).status_code == 404

    # Cross-tenant user (id=4, tenant 2) cannot read or approve
    env.as_user(4, "sess-d", 2)
    assert env_client.get(url, headers={"X-Session-ID": "sess-d"}).status_code == 404
    cross_decide = env_client.post(
        f"{url}/approve", json={"opinion": "越权"}, headers={"X-Session-ID": "sess-d"}
    )
    assert (
        cross_decide.status_code in {401, 403, 404}
        or cross_decide.json().get("success") is not True
    )

    # Reviewer (id=1) presenting applicant's session must be rejected (401 session mismatch)
    env.as_user(1, "sess-b", 1)
    stolen = env_client.post(
        f"{url}/approve", json={"opinion": "盗用"}, headers={"X-Session-ID": "sess-b"}
    )
    assert stolen.status_code == 401

    # Reviewer with own verified session approves successfully
    env.as_user(1, "sess-a", 1)
    ok = env_client.post(
        f"{url}/approve", json={"opinion": "同意采购"}, headers={"X-Session-ID": "sess-a"}
    )
    assert ok.status_code == 200 and ok.json()["success"] is True, ok.text
    with env.open_db() as db:
        record = db.query(ApprovalRecord).filter_by(request_id=100).first()
        assert record is not None and record.approver_id == 1
        req = db.get(ApprovalRequest, 100)
        assert req.status != "pending"

    # Approver re-reads detail immediately after approving (emulator regression).
    after_detail = env_client.get(url, headers={"X-Session-ID": "sess-a"})
    assert after_detail.status_code == 200, after_detail.text
    assert after_detail.json()["data"]["status"] == "approved"


def test_mobile_inventory_endpoint_is_tenant_scoped(worklist_env):
    env = worklist_env
    env.allowed_permissions[1] = {"shipment.view"}
    env.allowed_permissions[4] = {"shipment.view"}

    env.as_user(1, "sess-a", 1)
    r1 = env.client.get("/api/mobile/v1/inventory", headers={"X-Session-ID": "sess-a"})
    assert r1.status_code == 200, r1.text
    items1 = r1.json()["data"]["items"]
    assert [i["title"] for i in items1] == ["T1-螺丝"]
    assert float(items1[0]["quantity"]) == 5
    assert "现存 5 盒" in items1[0]["subtitle"]

    env.as_user(4, "sess-d", 2)
    r2 = env.client.get("/api/mobile/v1/inventory", headers={"X-Session-ID": "sess-d"})
    items2 = r2.json()["data"]["items"]
    assert [i["title"] for i in items2] == ["T2-螺丝"]
    assert float(items2[0]["quantity"]) == 99

    # Missing permission -> 403
    env.as_user(1, "sess-a", 1)
    env.allowed_permissions[1] = set()
    assert (
        env.client.get("/api/mobile/v1/inventory", headers={"X-Session-ID": "sess-a"}).status_code
        == 403
    )


def test_mobile_approval_list_boxes_separate_todo_and_mine(worklist_env):
    env = worklist_env
    with env.open_db() as db:
        db.add(
            ApprovalFlowNode(
                id=2,
                flow_id=1,
                node_order=1,
                node_name="他人审批",
                approver_type="user",
                approver_ids="[3]",
            )
        )
        db.add(
            ApprovalRequest(
                id=101,
                request_no="APR-101",
                flow_id=1,
                business_type="purchase",
                tenant_id=1,
                applicant_id=1,
                title="我发起的申请",
                current_node_id=2,
                current_node_order=1,
                status="pending",
            )
        )

    env.as_user(1, "sess-a", 1)
    todo = env.client.get(
        "/api/mobile/v1/approval/requests?box=todo",
        headers={"X-Session-ID": "sess-a"},
    )
    assert todo.status_code == 200, todo.text
    todo_items = todo.json()["data"]["items"]
    assert [i["id"] for i in todo_items] == [100]
    assert todo_items[0]["business_type"] == "purchase"
    assert todo.json()["data"]["pagination"]["total"] == 1

    mine = env.client.get(
        "/api/mobile/v1/approval/requests?box=mine",
        headers={"X-Session-ID": "sess-a"},
    )
    assert [i["id"] for i in mine.json()["data"]["items"]] == [101]

    # Applicant who is not a reviewer must not see the item in todo.
    env.as_user(2, "sess-b", 1)
    todo2 = env.client.get(
        "/api/mobile/v1/approval/requests?box=todo",
        headers={"X-Session-ID": "sess-b"},
    ).json()["data"]["items"]
    assert [i["id"] for i in todo2] == []
    mine2 = env.client.get(
        "/api/mobile/v1/approval/requests?box=mine",
        headers={"X-Session-ID": "sess-b"},
    ).json()["data"]["items"]
    assert [i["id"] for i in mine2] == [100]

    # Cross-tenant user sees neither.
    env.as_user(4, "sess-d", 2)
    todo4 = env.client.get(
        "/api/mobile/v1/approval/requests?box=todo",
        headers={"X-Session-ID": "sess-d"},
    ).json()["data"]["items"]
    assert todo4 == []
    assert (
        env.client.get(
            "/api/mobile/v1/approval/requests?box=invalid",
            headers={"X-Session-ID": "sess-d"},
        ).status_code
        == 422
    )
