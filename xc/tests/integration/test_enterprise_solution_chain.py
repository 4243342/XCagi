"""One original contact and work order through XiaoX, two employee workers and XiaoC.

SQL, business routes, authentication and employee implementations are real. The
upstream XiaoX SDK/model and network transport between apps run in test fixtures.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_goal_review import cite_review_sources
from tests.fixtures.xiaox_http_runtime import dynamic_chat_runtime as dynamic_chat_runtime
from tests.fixtures.xiaox_http_runtime import fixture_goal_review
from tests.fixtures.xiaox_http_runtime import runtime_entry as runtime_entry
from tests.test_application.test_admin_duty_dispatch import _platform_account, drain_original
from tests.test_infrastructure.test_mod_bundle_lifecycle import bundle_library as bundle_library


def _ok(response):
    assert response.status_code == 200
    return response.json()


@pytest.mark.parametrize(("plan_id", "amount"), [("saas-trial-30", 99), ("saas-permanent-standard", 3000)])
def test_one_original_order_from_contact_to_desktop(
    plan_id, amount,
    dynamic_chat_runtime, local_tools, bundle_library, tmp_path, monkeypatch
):
    root = Path(__file__).resolve().parents[3]
    monkeypatch.syspath_prepend(str(root / "成都修茈科技有限公司" / "MODstore_deploy"))
    monkeypatch.setenv("MODSTORE_DB_PATH", str(tmp_path / "solution-market.sqlite"))
    monkeypatch.setenv("MODSTORE_PYTEST_USE_SQLITE", "1")
    monkeypatch.setenv("MODSTORE_JWT_SECRET", "solution-integration-test-only-local-signing-key")
    monkeypatch.setenv("XCAGI_MARKET_INTERNAL_API_KEY", "local-solution-integration")
    monkeypatch.setenv("MODSTORE_INTERNAL_API_KEY", "local-solution-integration")
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "personal")

    # In production the market and desktop have separate metrics registries.
    import importlib
    from functools import partial

    import prometheus_client as prom

    with monkeypatch.context() as m:
        registry = prom.CollectorRegistry()
        for key in ("Counter", "Histogram"):
            m.setattr(prom, key, partial(getattr(prom, key), registry=registry))
        importlib.import_module("modstore_server.metrics")
    from modstore_server import (
        agent_butler_api,
        customer_service_delivery_api,
        customer_service_delivery_create_api,
        enterprise_solution_api,
        market_auth_api,
        mod_sync_catalog_api,
        models,
    )
    from modstore_server.account_lifecycle import mark_pending_payment
    from modstore_server.api import catalog_public_routes, market_routes
    from modstore_server.api.csrf import CSRFMiddleware
    from modstore_server.api.health import router as health_router
    from modstore_server.auth_service import create_access_token, verified_email_digest
    from modstore_server.db.identity import User as MarketUser
    from modstore_server.payment_fulfilment import FulfilContext, PlanFulfilStrategy

    from app.application import market_account
    from app.application.enterprise_solution_handoff import enterprise_solution_plans
    from app.db.models import Tenant, User, UserSession
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
    from app.fastapi_routes import private_mod_delivery_routes, workspace_prefs_routes
    from app.fastapi_routes.admin_control import solution_reception as host_api
    from app.utils.time import utc_now_naive

    # Keep outbound incident notification outside the local acceptance database.
    monkeypatch.setattr(customer_service_delivery_create_api, "_schedule_customer_ticket_incident", lambda *_: None)
    market_app = FastAPI()
    market_app.include_router(mod_sync_catalog_api.router)
    for routes_module in (customer_service_delivery_api, customer_service_delivery_create_api):
        market_app.include_router(routes_module.router, prefix="/api/customer-service")
    market_app.include_router(market_routes.router)
    monkeypatch.delenv("MODSTORE_DISABLE_CSRF", raising=False)
    market_app.add_middleware(CSRFMiddleware)
    market_app.include_router(health_router)
    market_app.include_router(market_auth_api.router, prefix="/api")
    from modstore_server import account_api
    market_app.include_router(account_api.router)
    market_app.include_router(enterprise_solution_api.router)
    market_app.include_router(catalog_public_routes.router)
    market_app.include_router(agent_butler_api.router)
    monkeypatch.setattr(market_auth_api, "_notify_cs_intake_webhook", lambda _payload: None)
    models._engine = models._SessionFactory = None
    models.init_db()
    # The repository packages are signed with the fixture trust key and are installed
    # through the actual desktop package manager, using an isolated local Mod root.
    from app.infrastructure.mods.install_resolver import get_mod_manager

    mods_root, _, archive, _ = bundle_library
    manager = get_mod_manager()
    monkeypatch.setattr("app.infrastructure.mods.mod_manager.get_mod_manager", lambda: manager)
    catalog = tmp_path / "market-catalog"
    files = catalog / "files"
    files.mkdir(parents=True)
    monkeypatch.setenv("MODSTORE_CATALOG_DIR", str(catalog))
    packages = []
    with models.get_session_factory().begin() as db:
        for code_name in ("mes", "scm", "wms", "qms", "tms", "fms"):
            source = root / "xc" / "mods" / "system" / ("xcagi-" + code_name)
            meta = json.loads((source / "manifest.json").read_text())
            pid, name, version = meta.pop("id"), meta["name"], meta.pop("version")
            payload = {f.relative_to(source).as_posix(): f.read_bytes()
                       for folder in ("backend", "frontend/runtime") for f in (source / folder).rglob("*")
                       if f.is_file() and f.suffix in (".py", ".js", ".css", ".json", ".svg")}
            package = archive(pid, version=version, payload=payload, **meta)
            raw = package.read_bytes()
            digest = hashlib.sha256(raw).hexdigest()
            (files / package.name).write_bytes(raw)
            packages.append({"id": pid, "name": name, "version": version, "artifact": "mod",
                             "sha256": digest, "stored_filename": package.name, "public_listing": True})
            db.add(models.CatalogItem(pkg_id=pid, name=name, version=version, artifact="mod", price=0,
                                      stored_filename=package.name, sha256=digest, compliance_status="approved",
                                      is_public=True))
    (catalog / "packages.json").write_text(json.dumps({"packages": packages}))
    requirement = "饮料厂给超市供应一千箱橙汁，从接单到收款，请列出流程和模块清单：" + "、".join(
        p["name"] for p in packages
    ) + "、橙汁多层级BOM维护与版本控制"
    # The public advisor now always plans semantically, even when the customer
    # supplies explicit steps. Stub only the model; keep all real catalog,
    # contact, approval, installation and receipt paths exercised below.
    async def public_plan_model(*args, **kwargs):
        assert kwargs["response_format"] == {"type": "json_object"}
        return {"ok": True, "finish_reason": "stop", "content": json.dumps({
            "context_sources": [],
            "delivery": {"scope": "light", "days": [3, 5], "input_k": [100, 200], "output_k": [50, 100]},
            "steps": [
                {"action": name, "input": "橙汁订单", "output": name + "记录",
                 "acceptance": name + "可核对", "search_terms": [name], "sources": [1], "requires": []}
                for name in [p["name"] for p in packages] + ["橙汁多层级BOM维护与版本控制"]
            ],
        }, ensure_ascii=False)}
    monkeypatch.setattr(agent_butler_api, "_resolve_corp_credentials", lambda *_: ("test", "example", "", None))
    monkeypatch.setattr(agent_butler_api, "chat_dispatch", public_plan_model)
    operator_id = 15
    subject = "fixture-company-17"
    with models.get_session_factory()() as db:
        for uid, name in ((operator_id, "approver"),):
            mailbox = name + "@example.invalid"
            db.add(
                MarketUser(
                    id=uid,
                    username=name,
                    password_hash="fixture-only",
                    email=mailbox,
                    verified_email_sha256=verified_email_digest(mailbox),
                    enterprise_verified_at=datetime.now(UTC),
                    enterprise_subject_id=subject,
                    enterprise_verification_sha256="e" * 64,
                    is_enterprise=True,
                    is_admin=uid == operator_id,
                )
            )
        db.commit()
    admin = {"Authorization": "Bearer " + create_access_token(operator_id, "approver")}
    credentials = {"username": "xc_" + uuid4().hex[:12], "password": uuid4().hex}
    with TestClient(market_app) as client:
        registered = _ok(client.post("/api/auth/register", json=credentials))
        assert registered["desktop_access"] is False
        customer_id = registered["user"]["id"]
        customer = {"Authorization": "Bearer " + registered["access_token"]}
        assert not registered["user"].get("email")
        _ok(client.put(f"/api/admin/users/{customer_id}/enterprise-identity", headers=admin, json={
            "enterprise_subject_id": subject, "legal_name": "验收企业",
            "verification_sha256": hashlib.sha256(subject.encode()).hexdigest(),
        }))
        mark_pending_payment(customer_id, plan_id=plan_id)
        with models.get_session_factory().begin() as db:
            if not db.get(models.PlanTemplate, plan_id):
                db.add(models.PlanTemplate(id=plan_id, name="体验", price=amount, quotas_json="{}", is_active=True))
                db.flush()
            ctx = FulfilContext(out_trade_no="TEST-" + uuid4().hex, user_id=customer_id,
                                total_amount=amount, item_id=0, plan_id=plan_id, kind="plan", order={"subject":"体验"})
            PlanFulfilStrategy().fulfill(db, ctx, now=datetime.now(UTC), description="体验", txn_type="plan_purchase")
        assert _ok(client.get("/api/auth/me", headers=customer))["desktop_access"]
    state = dynamic_chat_runtime
    import logging

    from app.db.bootstrap.seeding import seed_rbac
    with state.actor.factory() as db:
        seed_rbac(db.get_bind(), logger=logging.getLogger(__name__))
    _platform_account(state)
    state.review = lambda prompt: fixture_goal_review(prompt, kind="read")
    # Keep the production bridge, CSRF handshake and bearer client. Replace only
    # the socket transport so every request enters the real market ASGI stack.
    transport = httpx.ASGITransport(app=market_app)
    original_client = httpx.AsyncClient
    dropped_receipts = set()

    async def lose_first_receipt_response(response):
        request = response.request
        if request.method != "POST" or not request.url.path.endswith("/progress"):
            return
        receipt = json.loads(request.content)
        employee = receipt.get("employee_id")
        key = (employee, "missing_fields" in receipt)
        if response.is_success and employee and key not in dropped_receipts:
            dropped_receipts.add(key)
            raise httpx.ReadError("test disconnect after the receipt committed", request=request)

    def local_client(**options):
        return original_client(
            transport=transport, event_hooks={"response": [lose_first_receipt_response]}, **options
        )

    monkeypatch.setattr(
        host_api, "httpx", SimpleNamespace(AsyncClient=local_client, HTTPError=httpx.HTTPError)
    )
    from modstore_server import customer_issue_api
    market_app.include_router(customer_issue_api.router, prefix="/api/customer-service")
    monkeypatch.setattr(httpx, "AsyncClient", local_client)
    desktop_http = market_account._http_transport()
    monkeypatch.setattr(
        market_account,
        "_http_transport",
        lambda: replace(desktop_http, client=lambda timeout: local_client(timeout=timeout)),
    )
    downloads = []
    async def catalog_download(path, target, *, headers=None):
        async with local_client(base_url="http://fixture-market") as http:
            response = await http.get("/v1" + path, headers=headers)
            response.raise_for_status()
            target.write_bytes(response.content)
            downloads.append(path)
            return dict(response.headers)

    monkeypatch.setattr("app.fastapi_routes.mod_store_routes.catalog_download_to", catalog_download)
    operator_app = FastAPI()
    operator_app.include_router(host_api.router)
    with (
        TestClient(market_app) as market,
        TestClient(operator_app, headers=state.actor.headers) as operator,
    ):
        _ok(market.get("/api/health"))
        draft = _ok(market.post("/api/agent/butler/corp-chat", json={
            "page_id": "solutions", "messages": [{"role": "user", "content": requirement}],
        }, headers={"X-CSRF-Token": market.cookies["csrf_token"]}))
        assert requirement in draft["manifest_requirements"]
        assert draft["answer_source"] == "semantic_solution"
        assert "软件与交付预估小计（新购）约" in draft["content"] and "项目预估总价" not in draft["content"] and "input_k" not in draft["content"]
        proposal = draft["manifest_draft"]
        proposed = [item for step in proposal["steps"] for item in step["items"]]
        assert [(i["kind"], i["status"]) for i in proposed] == [
            *([("system", "ready")] * len(packages)), ("custom", "pending_custom"),
        ]
        contact = _ok(
            market.post(
                "/api/public/contact",
                headers=customer,
                json={
                    "name": "验收客户",
                    "email": "",
                    "message": draft["manifest_requirements"],
                    "questionnaire": "【修茈科技 · 客户需求问卷】\n■ 时间与对接\n系统对接：需要（金蝶）",
                    "privacy_agreed": True,
                    "source": "solutions",
                    "request_id": str(uuid4()),
                },
            )
        )
        sid, order = contact["id"], contact["work_order_id"]
        assert sid > 0 and order.startswith("WO-")

        selected_task = host_api.selected_task
        tasks = {}

        def remember_original_task(original):
            assert original["work_order_id"] == order
            task = selected_task(original)
            tasks[original["status"]] = task
            return task

        def run_parent(parent_id, stage):
            state.receipts.clear()
            state.actions = [{"tool_id": "employee", "action": "execute",
                              "call_id": stage, "params": tasks[stage]}]
            drain_original(state, parent_id, monkeypatch)
            assert state.receipts, state.repository.get(parent_id).final_output
            pending = state.receipts[0]
            assert pending.get("pending_approval")
            return state.repository.get(pending["run_id"])

        def approve_employee(waiting, child):
            assert waiting["status"] == "awaiting_employee_approval"
            assert waiting["approval_run_id"] == child.run_id
            run_url = f"/api/agent/runs/{child.run_id}"
            approval = _ok(state.client.get(run_url))["approval"]
            assert approval["step_id"] == waiting["approval_step_id"]
            decision = state.client.post(
                run_url + "/continue", json={"approval_grant": approval["grant"]}
            )
            assert decision.status_code in (200, 202), decision.text
            completed = drain_original(state, child.run_id, monkeypatch)
            assert completed.tool_calls, completed.final_output
            call = completed.tool_calls[0]
            assert call.metadata["verification"]["accepted"]
            return call.output["data"]["result"]["outputs"][0]["output"]

        monkeypatch.setattr(host_api, "selected_task", remember_original_task)
        advance = f"/local/solution-receptions/{sid}/advance?parallel_intake=true"
        base = "/api/enterprise-solutions"
        followup = f"{base}/{sid}/followup"
        assert _ok(market.get(followup, headers=customer))["status"] == "waiting"
        ack = _ok(operator.post(advance))
        assert ack["work_order_id"] == ack["intake_review"]["work_order_id"] == order
        assert ack["parent_run_id"] != ack["intake_review"]["parent_run_id"]
        confirmed = {"系统对接": "需要（金蝶）"}
        assert tasks["service"]["input"]["ticket"]["confirmed_questionnaire"] == confirmed
        assert tasks["partner_intake"]["input"]["confirmed_questionnaire"] == confirmed
        # Both original parents exist before either worker is approved.
        service = run_parent(ack["parent_run_id"], "service")
        intake = run_parent(ack["intake_review"]["parent_run_id"], "partner_intake")
        waiting = _ok(operator.post(advance))
        assert waiting["approval_run_id"] == service.run_id
        approve_employee(waiting["intake_review"], intake)
        assert operator.post(advance).status_code == 503  # receipt committed, transport lost
        next_state = _ok(operator.post(advance))
        assert next_state["intake_review"]["child_run_id"] == intake.run_id
        assert next_state["approval_run_id"] == service.run_id

        answers = {"schedule": "下月试点"}
        questions = _ok(market.get(followup, headers=customer))
        assert questions["status"] == "questions" and set(questions["fields"]) == set(answers)
        answered = _ok(market.post(followup, json={"answers": answers}, headers=customer))
        assert answered["status"] == "answered" and answered["answers"] == answers
        assert _ok(market.post(followup, json={"answers": answers}, headers=customer)) == answered
        service_fact = approve_employee(next_state, service)
        assert service_fact["questionnaire_sha256"] == canonical_digest(confirmed)
        assert operator.post(advance).status_code == 503
        ready = _ok(operator.post(advance))
        assert ready["status"] == "awaiting_review" and ready["customer_answers"] == answers
        review = {
            "scope": "核对橙汁订单的六项系统配置与产品档案，跟进多层级 BOM 定制",
            "acceptance": "核对六项安装回执及橙汁 LEAD-X17 产品记录",
            "dependencies": "饮料厂提供橙汁配方版本和原料层级",
        }
        formal = _ok(operator.post(advance, json=review))
        assert tasks["partner"]["input"]["customer_answers"] == answers
        assert tasks["partner"]["input"]["confirmed_questionnaire"] == confirmed
        assert tasks["partner"]["input"]["customer_service_run_id"] == service.run_id
        partner = run_parent(formal["parent_run_id"], "partner")
        approve_employee(_ok(operator.post(advance)), partner)
        assert operator.post(advance).status_code == 503
        assessed = _ok(operator.post(advance))
        assert assessed["status"] == "assessed" and assessed["work_order_id"] == order
        assert len(dropped_receipts) == 3
        workers = [service.run_id, partner.run_id]
        assert len({*workers, intake.run_id}) == 3
        management = f"{base}/admin/{sid}"
        case = _ok(market.get(management, headers=admin))
        assert case["manifest_draft"] == proposal
        reception = case["reception"]
        assert [reception["customer_service_run_id"], reception["partner_run_id"]] == workers
        assert reception["review"] == review and review["scope"] in reception["assessment"]
        summary = "饮料厂橙汁订单交付"
        terms = {
            "approved": True,
            "manifest": case["manifest_draft"],
            "market_user_id": customer_id,
            "enterprise_subject_id": subject,
            "summary": summary,
            "delivery_scope": reception["review"]["scope"],
        }
        plan = _ok(market.post(management + "/approve", headers=admin, json=terms))["plan"]
        assert plan["work_order_no"] == order and plan["manifest"] == proposal
        _ok(market.post(management + "/invite", headers=admin))
        (offer,) = _ok(market.get(base + "/offers", headers=customer))["plans"]
        assert offer["manifest"] == proposal
        code = _ok(
            market.post(
                f"{base}/{sid}/accept",
                headers=customer,
                json={"accepted": True, "approval_digest": offer["approval_digest"]},
            )
        )["code"]

        rights_path = "/api/enterprise/entitled-mod-ids"
        assert _ok(market.get(rights_path, headers=customer))["mod_ids"] == []
        monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
        monkeypatch.setenv("XCAGI_DESKTOP_MODE", "1")
        monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
        from app.fastapi_routes.domains.auth import routes
        # WMS uses the ERP bridge shipped with the standard host.
        bridges = ("xcagi-erp-domain-bridge", "xcagi-neuro-bus-bridge", "xcagi-planner-bridge")
        for bridge in bridges:
            shutil.copytree(root / "xc/mods/bridge" / bridge, mods_root / bridge)
        manager.scan_mods(use_cache=False)
        for bridge in bridges:
            assert manager.load_mod(bridge)
        from app.fastapi_routes.mods_routes import get_mods_router
        desktop_app = FastAPI()
        monkeypatch.setattr("app.fastapi_app.factory._app_singleton", desktop_app)
        desktop_app.include_router(get_mods_router())
        desktop_app.include_router(private_mod_delivery_routes.router, prefix="/api/mod-store")
        desktop_app.include_router(routes.router)
        desktop_app.include_router(workspace_prefs_routes.router)
        with TestClient(desktop_app) as desktop:
            result = desktop.post("/api/auth/login", json={
                **credentials, "account_kind": "enterprise", "invitation_code": code,
            }).json()
            if not result.get("success"):
                raise AssertionError(str(result.get("message") or (result.get("error") or {}).get("code")))
            assert result["enterprise_solution_work_order"] == order
            assert result["market_user_id"] == customer_id
            assert result["enterprise_solution_digest"] == offer["approval_digest"]
            session_id = result["session_id"]
            uid = result["user"]["id"]
            with state.actor.factory() as db:
                tenant = db.get(User, uid).tenant_id
                assert db.get(Tenant, tenant).owner_user_id == uid
                assert db.get(User, uid).market_user_id == customer_id
            recovered = _ok(desktop.get("/api/workspace/enterprise-solutions",
                            headers={"X-Session-ID": session_id}))["plans"]
        assert set(_ok(market.get(rights_path, headers=customer))["mod_ids"]) == {p["id"] for p in packages}
        address = uuid4().hex + "@example.test"
        with models.get_session_factory().begin() as db:
            db.add(models.VerificationCode(email=address, code="742963",
                                           expires_at=datetime.now(UTC) + timedelta(minutes=5)))
        bind = "/api/account/bind-email"
        assert market.post(bind, headers=customer, json={"email": address, "verification_code": "000000"}).status_code == 400
        assert _ok(market.post(bind, headers=customer, json={"email": address, "verification_code": "742963"}))["email"] == address
        new_password = uuid4().hex
        _ok(market.post("/api/auth/change-password", headers=customer, json={
            "current_password": credentials["password"], "new_password": new_password,
        }))
        assert market.post("/api/auth/login", json=credentials).status_code == 401
        assert _ok(market.post("/api/auth/login", json={**credentials, "password": new_password}))["user"]["id"] == customer_id
        (handoff,) = recovered
        assert handoff["manifest"] == proposal and handoff["work_order_no"] == order
        assert handoff["acceptance_criteria"] == review["acceptance"] and handoff["pricing_status"] == "pending_quote"
        assert not downloads
        config_url = "/api/workspace/enterprise-solutions/" + order
        headers = {"X-Session-ID": session_id, "If-Match": f'"{handoff["approval_digest"]}"'}
        with TestClient(desktop_app, headers=headers) as desktop:
            from app.runtime_integrity import runtime_integrity_snapshot

            _ok(desktop.get("/api/mods/"))
            _ok(desktop.get("/api/mods/routes"))
            first = _ok(desktop.post(config_url + "/apply"))
            issues = {item["component"] for item in runtime_integrity_snapshot()["failures"]}
            assert issues.isdisjoint("industry_mod:" + p["id"] for p in packages), issues
            assert [item["status"] for item in first["items"]] == ["verified"] * len(packages) + ["pending_custom"], first
            assert first["reported"]
            observations = {}
            for package, route in zip(packages, ("orders", "plan", "warehouses", "inspections", "waybills", "dashboard"), strict=True):
                mid = package["id"]
                runtime = _ok(desktop.get(f"/api/mods/runtime/{mid}"))["data"]
                assert runtime["package_sha256"] == package["sha256"]
                asset = desktop.get(runtime["entry_url"])
                assert asset.status_code == 200 and asset.content == (mods_root / mid / "frontend/runtime/index.js").read_bytes()
                result = desktop.get(f"/api/mod/{mid}/{route}")
                observations[mid] = result.status_code
            assert set(observations.values()) == {200}, observations
            observed = _ok(desktop.get(config_url + "/verification"))
            assert observed["items"] == first["items"]
            assert observed["reported"] is True
            center = "/api/mod-store/private-delivery"
            pending_plan, = _ok(desktop.get(center))["data"]["pending_solutions"]
            assert pending_plan["order"] == order and pending_plan["landing_contact_id"] == sid
            assert pending_plan["items"] == [proposed[-1]["name"]]
            if plan_id == "saas-permanent-standard":
                payload = {"landing_contact_id": sid, "kind": "bundle", "title": summary,
                           "requirements": pending_plan["items"][0], "acceptance_criteria": pending_plan["acceptance"]}
                ticket = _ok(desktop.post(center + "/requests", json=payload))["data"]
                linked, = _ok(desktop.get(center))["data"]["requests"]
                assert linked["id"] == ticket["id"]
                assert linked["custom_delivery"]["landing_contact_id"] == sid
                assert linked["custom_delivery"]["stage"] == "commerce"
            retry = _ok(desktop.post(config_url + "/apply"))
            assert retry["items"] == first["items"] and retry["reported"]
        assert len(downloads) == len(packages)
        for package in packages:
            assert (mods_root / package["id"] / "manifest.json").is_file()
        receipt = _ok(market.get(management, headers=admin))["plan"]["configuration_receipt"]
        assert receipt["approval_digest"] == offer["approval_digest"] and receipt["items"] == observed["items"]

        # The owner explicitly submits the redeemed plan using the same chat route
        # used by the desktop composer. Neither redemption nor opening the card runs it.
        from app.application.ai_chat_app_service import AIChatApplicationService
        from app.db.models.product import Product
        from app.fastapi_routes.domains.conversation.chat_routes import router as chat_router

        with state.actor.factory.begin() as db:
            db.add(Product(tenant_id=tenant, name="橙汁", model_number="LEAD-X17", quantity=17))
            db.add(Product(tenant_id=tenant + 1, name="其他企业样品", model_number="LEAD-X17-private", quantity=64))
        source = recovered[0]
        state.receipts.clear()
        state.actions = [{
            "tool_id": "products",
            "action": "query",
            "params": {"keyword": "LEAD-X17"},
            "call_id": "sample-readback",
        }]
        service = AIChatApplicationService()
        monkeypatch.setattr("app.application.get_ai_chat_app_service", lambda: service)
        desktop_app.include_router(chat_router, prefix="/api")
        message = f"请按企业方案 {source['work_order_no']} {source['delivery_scope']}并{source['acceptance_criteria']}"
        state.review = lambda prompt: cite_review_sources(
            fixture_goal_review(prompt, kind="read"), prompt["source_batch"]
        )
        state.reply = "已核对当前企业的样品 LEAD-X17，数量为 17。"
        with TestClient(desktop_app, headers={"X-Session-ID": session_id}) as desktop:
            queued = _ok(desktop.post("/api/ai/chat", json={
                "message": message,
                "context": {"session_id": uuid4().hex, "turn_id": uuid4().hex},
            }))
        assert queued["execution_state"] == "queued", queued
        completed = drain_original(state, queued["run_id"], monkeypatch)
        assert state.receipts and completed.tool_calls, completed.final_output
        call = completed.tool_calls[0]
        child_call = state.repository.get(call.metadata["child_run_id"]).tool_calls[0]
        proof = child_call.metadata["verification"]
        assert proof["accepted"] and proof["checks"][0]["source"] == "business_readback"
        assert call.metadata["child_verification"]["report_sha256"] == proof["report_sha256"]
        assert str(proof["scope"]["tenant_id"]) == str(tenant)
        assert [(item["model_number"], item["quantity"]) for item in child_call.output["data"]] == [("LEAD-X17", 17)]
        assert completed.status == "completed", completed.metadata.get("runtime_failure_kind")


        with TestClient(desktop_app) as returning:
            second = _ok(returning.post("/api/auth/login", json={
                "username": credentials["username"], "password": new_password, "account_kind": "enterprise",
            }))
            assert second.get("success"), second.get("message")
            assert second["user"]["id"] == uid
            assert second["market_user_id"] == customer_id
            from app.utils.security.password_hash import check_password_hash
            with state.actor.factory() as db:
                owner = db.get(User, uid)
                assert owner.market_user_id == customer_id and owner.tenant_id == tenant
                assert check_password_hash(owner.password, new_password)
                assert not check_password_hash(owner.password, credentials["password"])
            returning.headers["X-Session-ID"] = second["session_id"]
            original, = _ok(returning.get("/api/workspace/enterprise-solutions"))["plans"]
            assert original["work_order_no"] == order and original["approval_digest"] == offer["approval_digest"]
            assert len(downloads) == len(packages)

@pytest.mark.parametrize("change", ["member", "mismatch", "missing", "post", "different_route", "restricted_role"])
def test_module_read_is_limited_to_owner_session_and_module(monkeypatch, change):
    from starlette.requests import Request

    from app.mod_sdk.owner_workspace import module_read_permissions

    request = Request({
        "type":"http", "method":"POST" if change=="post" else "GET",
        "path":"/api/mod/xcagi-mes/orders" if change=="different_route" else "/api/mod/xcagi-fms/dashboard",
        "headers":[(b"x-session-id", b"test")], "query_string":b"",
    })
    actor = SimpleNamespace(role="viewer" if change=="restricted_role" else "user", tier="enterprise", market_user_id=12)
    monkeypatch.setattr("app.application.tenant_rbac_policy.owner_permission_for_user",lambda _:change!="member")
    monkeypatch.setattr("app.enterprise.private_delivery_binding.load_session_private_delivery_binding",lambda _: {
        "market_user_id":13 if change=="mismatch" else 12, "mod_ids":set() if change=="missing" else {"xcagi-fms"}
    })
    assert module_read_permissions(request,actor,{"product.view"},"xcagi-fms")=={"product.view"}
