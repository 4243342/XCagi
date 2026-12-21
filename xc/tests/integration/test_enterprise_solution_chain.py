"""One original contact and work order through XiaoX, two employee workers and XiaoC.

SQL, business routes, authentication and employee implementations are real. The
upstream XiaoX SDK/model and network transport between apps run in test fixtures.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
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
    assert response.status_code == 200, (response.status_code, response.text)
    return response.json()


def test_one_original_order_from_contact_to_desktop(
    dynamic_chat_runtime, trusted_actor, local_tools, bundle_library, tmp_path, monkeypatch
):
    root = Path(__file__).resolve().parents[3]
    monkeypatch.syspath_prepend(str(root / "成都修茈科技有限公司" / "MODstore_deploy"))
    monkeypatch.setenv("MODSTORE_DB_PATH", str(tmp_path / "solution-market.sqlite"))
    monkeypatch.setenv("MODSTORE_PYTEST_USE_SQLITE", "1")
    monkeypatch.setenv("MODSTORE_JWT_SECRET", "solution-integration-test-only-local-signing-key")
    monkeypatch.setenv("XCAGI_MARKET_INTERNAL_API_KEY", "local-solution-integration")
    monkeypatch.setenv("MODSTORE_INTERNAL_API_KEY", "local-solution-integration")
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "personal")

    from modstore_server import agent_butler_api, enterprise_solution_api, market_auth_api, models
    from modstore_server.api import catalog_public_routes
    from modstore_server.api.csrf import CSRFMiddleware
    from modstore_server.api.health import router as health_router
    from modstore_server.auth_service import create_access_token, verified_email_digest
    from modstore_server.db.identity import User as MarketUser

    from app.application import market_account
    from app.application.enterprise_solution_handoff import enterprise_solution_plans
    from app.db.models import Tenant, User, UserSession
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
    from app.fastapi_routes import workspace_prefs_routes
    from app.fastapi_routes.admin_control import solution_reception as host_api
    from app.utils.time import utc_now_naive

    market_app = FastAPI()
    monkeypatch.delenv("MODSTORE_DISABLE_CSRF", raising=False)
    market_app.add_middleware(CSRFMiddleware)
    market_app.include_router(health_router)
    market_app.include_router(market_auth_api.router, prefix="/api")
    market_app.include_router(enterprise_solution_api.router)
    market_app.include_router(catalog_public_routes.router)
    market_app.include_router(agent_butler_api.router)
    monkeypatch.setattr(market_auth_api, "_notify_cs_intake_webhook", lambda _payload: None)
    models._engine = models._SessionFactory = None
    models.init_db()
    # Both published packages are signed with the fixture trust key and are installed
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
        for pid, name, kind in (("sample-receiving", "入库核对", "system"), ("sample-lots", "批次追溯", "industry")):
            package = archive(pid, version="1.0.0", name=name, mod_category=kind,
                              public_listing=True, scope="global", artifact="mod")
            raw = package.read_bytes()
            digest = hashlib.sha256(raw).hexdigest()
            (files / package.name).write_bytes(raw)
            packages.append({"id": pid, "name": name, "version": "1.0.0", "artifact": "mod",
                             "sha256": digest, "stored_filename": package.name, "public_listing": True})
            db.add(models.CatalogItem(pkg_id=pid, name=name, version="1.0.0", artifact="mod", price=0,
                                      stored_filename=package.name, sha256=digest, compliance_status="approved",
                                      is_public=True))
    (catalog / "packages.json").write_text(json.dumps({"packages": packages}))
    requirement = "请列出流程和模块清单：入库核对，然后批次追溯，最后按客户专属模板生成标签"
    # The public advisor now always plans semantically, even when the customer
    # supplies explicit steps. Stub only the model; keep all real catalog,
    # contact, approval, installation and receipt paths exercised below.
    async def public_plan_model(*args, **kwargs):
        assert kwargs["response_format"] == {"type": "json_object"}
        return {"ok": True, "finish_reason": "stop", "content": json.dumps({
            "context_sources": [],
            "delivery": {"scope": "light", "days": [3, 5], "input_k": [100, 200], "output_k": [50, 100]},
            "steps": [
                {"action": "入库核对", "input": "入库单", "output": "核对记录",
                 "acceptance": "单据一致", "search_terms": ["入库核对"], "sources": [1], "requires": []},
                {"action": "批次追溯", "input": "核对记录", "output": "批次记录",
                 "acceptance": "批次可追溯", "search_terms": ["批次追溯"], "sources": [1], "requires": [1]},
                {"action": "按客户专属模板生成标签", "input": "批次记录", "output": "标签",
                 "acceptance": "符合客户模板", "search_terms": ["标签生成"], "sources": [1], "requires": [2]},
            ],
        }, ensure_ascii=False)}
    monkeypatch.setattr(agent_butler_api, "_resolve_corp_credentials", lambda *_: ("test", "example", "", None))
    monkeypatch.setattr(agent_butler_api, "chat_dispatch", public_plan_model)
    operator_id, customer_id = 15, 17
    subject = "fixture-company-17"
    with models.get_session_factory()() as db:
        for uid, name in ((operator_id, "approver"), (customer_id, "customer")):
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
    customer_token = create_access_token(customer_id, "customer")
    customer = {"Authorization": "Bearer " + customer_token}
    admin = {"Authorization": "Bearer " + create_access_token(operator_id, "approver")}
    state = dynamic_chat_runtime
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
        assert "项目预估总价（新购）约" in draft["content"] and "input_k" not in draft["content"]
        proposal = draft["manifest_draft"]
        proposed = [item for step in proposal["steps"] for item in step["items"]]
        assert [(i["kind"], i["status"]) for i in proposed] == [
            ("system", "ready"), ("industry", "ready"), ("custom", "pending_custom"),
        ]
        contact = _ok(
            market.post(
                "/api/public/contact",
                headers={"X-CSRF-Token": market.cookies["csrf_token"]},
                json={
                    "name": "验收客户",
                    "email": "customer@example.invalid",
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

        answers = {"schedule": "下月试点", "sample": "入库样例 LEAD-X17"}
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
            "scope": "查询入库样品的产品型号",
            "acceptance": "给出样品 LEAD-X17 的产品记录",
            "dependencies": "库管提供样品编号",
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
        summary = "入库凭证核对试点"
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

        monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
        monkeypatch.setattr("app.application.desktop_admin_gate.is_desktop_runtime", lambda: True)
        session_id = uuid4().hex
        uid, tenant = 77, 431
        with state.actor.factory.begin() as db:
            db.add(
                User(
                    id=uid,
                    username="desktop-owner",
                    password="unused",
                    tier="enterprise",
                    market_user_id=customer_id,
                    tenant_id=tenant,
                    account_tier="pro",
                )
            )
            db.flush()
            db.add(Tenant(id=tenant, code="solution-workspace", owner_user_id=uid))
            db.add(
                UserSession(
                    session_id=session_id,
                    user_id=uid,
                    tenant_id=tenant,
                    market_user_id=customer_id,
                    market_access_token=customer_token,
                    market_is_enterprise=True,
                    expires_at=utc_now_naive() + timedelta(hours=1),
                )
            )

        redeemed = asyncio.run(enterprise_solution_plans(uid, session_id, invitation=code))
        desktop_app = FastAPI()
        desktop_app.include_router(workspace_prefs_routes.router)
        with TestClient(desktop_app) as desktop:
            recovered = _ok(
                desktop.get(
                    "/api/workspace/enterprise-solutions", headers={"X-Session-ID": session_id}
                )
            )["plans"]
        assert redeemed == recovered
        (handoff,) = recovered
        assert handoff["manifest"] == proposal and handoff["work_order_no"] == order
        assert handoff["acceptance_criteria"] == review["acceptance"] and handoff["pricing_status"] == "pending_quote"
        assert not downloads
        config_url = "/api/workspace/enterprise-solutions/" + order
        headers = {"X-Session-ID": session_id, "If-Match": f'"{handoff["approval_digest"]}"'}
        with TestClient(desktop_app, headers=headers) as desktop:
            first = _ok(desktop.post(config_url + "/apply"))
            assert [item["status"] for item in first["items"]] == ["verified", "verified", "pending_custom"], first
            assert first["reported"]
            observed = _ok(desktop.get(config_url + "/verification"))
            assert observed["items"] == first["items"]
            assert observed["reported"] is True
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

        trusted_actor(user_id=uid, tenant_id=tenant, role="user", permissions=["product.view"])
        with state.actor.factory.begin() as db:
            db.add(Product(tenant_id=tenant, name="入库样品", model_number="LEAD-X17", quantity=17))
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
