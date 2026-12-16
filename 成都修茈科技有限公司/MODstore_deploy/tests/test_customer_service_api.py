from __future__ import annotations

import uuid
from contextlib import contextmanager
from threading import enumerate as live_threads
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("fastapi")

from modstore_server import customer_service_api  # noqa: E402
from modstore_server.app import app  # noqa: E402
from modstore_server.models import get_session_factory  # noqa: E402


@pytest.fixture(autouse=True)
def isolate_customer_ticket_workers(monkeypatch, approved_support_assessment):
    """Keep API workers inside their fixture and never invoke real repair employees."""
    from modstore_server import incident_bus

    monkeypatch.setenv("MODSTORE_INCIDENT_SYNC_DISPATCH", "1")
    monkeypatch.setattr(incident_bus, "_dispatch_incident", lambda _event_id: None)
    yield
    for worker in live_threads():
        if worker.name == "cs-ticket-incident":
            worker.join(timeout=5)
            assert not worker.is_alive(), "customer ticket worker escaped its test fixture"


def _make_user(username: str, *, admin: bool = False):
    from modstore_server.models import User

    username = f"{username}_{uuid.uuid4().hex[:8]}"
    sf = get_session_factory()
    with sf() as session:
        user = User(
            username=username,
            email=f"{username}@pytest.local",
            password_hash="x",
            is_admin=admin,
        )
        session.add(user)
        session.commit()
        session.refresh(user)
        return user


@contextmanager
def _as_user(user):
    previous = app.dependency_overrides.copy()
    app.dependency_overrides[customer_service_api._get_current_user] = lambda: user
    if user.is_admin:
        app.dependency_overrides[customer_service_api._require_admin] = lambda: user
    try:
        yield user
    finally:
        app.dependency_overrides = previous


def _make_ticket(db, user, **values):
    from modstore_server.models_cs import CustomerServiceSession, CustomerServiceTicket

    session = CustomerServiceSession(user_id=user.id)
    db.add(session)
    db.flush()
    ticket = CustomerServiceTicket(user_id=user.id, session_id=session.id, **values)
    db.add(ticket)
    db.flush()
    return ticket


def _grant_permanent_purchase(user_id: int, plan_id: str = "saas-permanent-growth") -> str:
    from modstore_server.models import Entitlement, UserPlan

    order_no = f"ACCOUNT-PYTEST-{uuid.uuid4().hex[:10]}"
    sf = get_session_factory()
    with sf() as session:
        session.add(UserPlan(user_id=user_id, plan_id=plan_id, is_active=True))
        session.add(
            Entitlement(
                user_id=user_id,
                entitlement_type="plan",
                source_order_id=order_no,
                metadata_json=f'{{"plan_id":"{plan_id}"}}',
                is_active=True,
            )
        )
        session.commit()
    return order_no


def _paid_order(tmp_path, monkeypatch, user_id: int) -> str:
    monkeypatch.setenv("MODSTORE_PAYMENT_ORDERS_DIR", str(tmp_path / "orders"))
    from modstore_server import payment_orders

    order_no = f"CS-PYTEST-{uuid.uuid4().hex[:10]}"
    payment_orders.create(
        out_trade_no=order_no,
        subject="customer service order",
        total_amount="19.90",
        user_id=user_id,
        order_kind="plan",
        plan_id="plan_basic",
    )
    payment_orders.update_status(
        out_trade_no=order_no,
        status="paid",
        trade_no="TRADE1",
        paid_at="2026-01-01T00:00:00Z",
    )
    return order_no


@pytest.mark.parametrize("order_owner", ["self", "missing", "other"])
def test_customer_service_refund_chat_reports_real_submission(
    client, tmp_path, monkeypatch, order_owner
):
    from modstore_server import webhook_dispatcher
    from modstore_server.models import RefundRequest
    from modstore_server.models_cs import CustomerServiceTicket

    monkeypatch.setenv("MODSTORE_CS_LLM_INTENT", "0")
    monkeypatch.setenv("PAYMENT_BACKEND", "python")
    monkeypatch.setenv("MODSTORE_PAYMENT_ORDERS_DIR", str(tmp_path / "orders"))
    user = _make_user("cs_user")
    owner = user if order_owner == "self" else _make_user("other_owner")
    order_no = "RF999" if order_owner == "missing" else _paid_order(tmp_path, monkeypatch, owner.id)
    monkeypatch.setattr(
        webhook_dispatcher, "dispatch_event", lambda event: {"ok": True, "event": event}
    )
    with _as_user(user):
        r = client.post(
            "/api/customer-service/chat",
            json={
                "message": f"订单号：{order_no} 我想退款，重复购买了",
                "context": {"channel": "web"},
            },
        )
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["ok"] is True
        assert data["ticket"]["intent"] == "refund"
        assert data["decision"]["decision"] == "approved"
        assert data["actions"][0]["action_type"] == "refund.apply"
        valid = order_owner == "self"
        assert data["actions"][0]["status"] == ("completed" if valid else "failed")
        if not valid:
            assert data["ticket"]["status"] == "open"
            assert "未确认提交成功" in data["message"]["content"]
            assert "不能视为已退款" in data["message"]["content"]

        sf = get_session_factory()
        with sf() as session:
            assert (
                session.query(CustomerServiceTicket)
                .filter(CustomerServiceTicket.ticket_no == data["ticket"]["ticket_no"])
                .first()
            )
            refund = session.query(RefundRequest).filter(RefundRequest.order_no == order_no).first()
            assert (refund is not None) is valid
            if refund:
                assert refund.status == "pending"


def test_customer_service_incomplete_refund_chats_without_ticket(client, monkeypatch):
    """材料不齐的退款诉求只聊天引导，不立刻建单。"""

    monkeypatch.setenv("MODSTORE_CS_LLM_INTENT", "0")
    user = _make_user("cs_missing")
    with _as_user(user):
        r = client.post("/api/customer-service/chat", json={"message": "我要退款", "context": {}})
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["ticket"] is None
        assert data["intent"]["intent"] == "refund"
        assert data["intent"]["need_ticket"] is False
        assert "提交工单" in data["message"]["content"]


@pytest.mark.parametrize("context", [{}, {"scene": "refund", "complaint_type": "refund"}])
def test_product_report_does_not_continue_waiting_refund(client, monkeypatch, context):
    monkeypatch.setenv("MODSTORE_CS_LLM_INTENT", "0")
    user = _make_user("onsite_new_topic")
    with _as_user(user):
        refund = client.post(
            "/api/customer-service/chat", json={"message": "我要退款，请提交工单"}
        ).json()
        sid = refund["session"]["id"]
        assert refund["ticket"]["status"] == "waiting_user"
        report = client.post(
            "/api/customer-service/chat",
            json={
                "message": "window思考时间长时间后会500卡死",
                "context": context,
                "session_id": sid,
            },
        )
        assert report.status_code == 200, report.text
        assert report.json()["ticket"] is None
        assert report.json()["intent"]["intent"] == "product_issue"
        submitted = client.post(
            "/api/customer-service/chat",
            json={
                "message": "提交工单",
                "session_id": sid,
            },
        )
        assert submitted.status_code == 200, submitted.text
        ticket = submitted.json()["ticket"]
        assert ticket["intent"] == "product_issue"
        assert ticket["id"] != refund["ticket"]["id"]
        assert "500" in ticket["summary"]


def test_distinct_tickets_in_one_second_have_unique_numbers(client, monkeypatch):
    from datetime import datetime, timezone

    from modstore_server import customer_service_orchestrator as orchestrator
    from modstore_server.models_cs import CustomerServiceSession

    class FixedTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 10, 26, 9, 40, 0, tzinfo=timezone.utc)

    monkeypatch.setattr(orchestrator, "datetime", FixedTime)
    user = _make_user("onsite_ticket_number")
    with get_session_factory()() as db:
        session = CustomerServiceSession(user_id=user.id)
        db.add(session)
        db.flush()
        first = orchestrator.ensure_ticket(
            db, user=user, session=session, intent="refund", extracted={}
        )
        second = orchestrator.ensure_ticket(
            db, user=user, session=session, intent="product_issue", extracted={}
        )
        assert first.ticket_no != second.ticket_no
        replay = orchestrator.ensure_ticket(
            db, user=user, session=session, intent="product_issue", extracted={}
        )
        assert replay.id == second.id


def _assert_customer_service_chat_does_not_block_on_incident_publish(client, monkeypatch):
    """建单后的 incident 派发若同步执行会卡死「处理中…」；必须异步。"""
    import time
    from threading import Event

    monkeypatch.setenv("MODSTORE_CS_LLM_INTENT", "0")
    user = _make_user("cs_async_inc")
    started = {"ok": False}
    started_event = Event()

    def slow_publish(payload):
        started["ok"] = True
        started_event.set()

    monkeypatch.setattr(
        "modstore_server.customer_service_api_helpers._publish_customer_ticket_incident",
        slow_publish,
    )
    with _as_user(user):
        t0 = time.time()
        r = client.post(
            "/api/customer-service/chat",
            json={
                "message": "订单号 RF123456 想退款，原因是重复购买",
                "context": {"channel": "web"},
            },
        )
        elapsed = time.time() - t0
        assert r.status_code == 200, r.text
        assert r.json().get("ticket")
        assert elapsed < 4.0, f"chat unexpectedly slow on async incident publish: {elapsed:.2f}s"
        assert started_event.wait(1.0)
        assert started["ok"] is True


def test_customer_service_chat_does_not_block_on_incident_publish(client, monkeypatch):
    _assert_customer_service_chat_does_not_block_on_incident_publish(client, monkeypatch)


def test_customer_service_chat_does_not_block_on_incident_publish_async(client, monkeypatch):
    _assert_customer_service_chat_does_not_block_on_incident_publish(client, monkeypatch)


def test_customer_service_greeting_does_not_create_ticket(client, monkeypatch):
    from modstore_server.models_cs import CustomerServiceTicket

    monkeypatch.setenv("MODSTORE_CS_LLM_INTENT", "0")
    user = _make_user("cs_hi")
    with _as_user(user):
        r = client.post("/api/customer-service/chat", json={"message": "你好", "context": {}})
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["ok"] is True
        assert data["ticket"] is None
        assert data["intent"]["intent"] == "greeting"
        assert data["intent"]["need_ticket"] is False
        assert data["cards"] == []
        assert "小C" in data["message"]["content"]
        assert "intent" not in data["message"]["content"]
        assert "{" not in data["message"]["content"]

        sf = get_session_factory()
        with sf() as session:
            n = (
                session.query(CustomerServiceTicket)
                .filter(CustomerServiceTicket.user_id == user.id)
                .count()
            )
            assert n == 0


def test_customer_service_escalate_phrase_creates_ticket(client, monkeypatch):
    monkeypatch.setenv("MODSTORE_CS_LLM_INTENT", "0")
    user = _make_user("cs_esc")
    with _as_user(user):
        r = client.post(
            "/api/customer-service/chat",
            json={"message": "这个问题处理不了，请提交工单", "context": {}},
        )
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["ticket"] is not None
        assert data["ticket"]["intent"] == "general"
        assert data["intent"]["need_ticket"] is True
        # 功能/咨询类无自动动作：应保持待受理，不能冒充已开始处理
        assert data["ticket"]["status"] == "open"
        assert data["ticket"]["status"] != "resolved"
        assert (data.get("decision") or {}).get("decision") == "accepted"
        assert "已处理完成" not in str(data.get("message", {}).get("content") or "")


def test_customer_service_ui_bug_escalate_waits_for_acceptance(client, monkeypatch):
    monkeypatch.setenv("MODSTORE_CS_LLM_INTENT", "0")
    user = _make_user("cs_ui_bug")
    with _as_user(user):
        r1 = client.post(
            "/api/customer-service/chat",
            json={"message": "浅色模式/自选模型文字看不见", "context": {}},
        )
        assert r1.status_code == 200, r1.text
        d1 = r1.json()
        assert d1["ticket"] is None
        assert d1["intent"]["intent"] == "product_issue"
        sid = d1["session"]["id"]
        r2 = client.post(
            "/api/customer-service/chat",
            json={"message": "提交工单", "session_id": sid, "context": {}},
        )
        assert r2.status_code == 200, r2.text
        data = r2.json()
        assert data["ticket"] is not None
        assert data["ticket"]["intent"] == "product_issue"
        assert data["ticket"]["status"] == "open"
        assert data["ticket"]["title"] == "平台功能问题"
        assert data["ticket"].get("issue_domain") == "platform"
        assert data["ticket"].get("issue_domain_label") == "平台"
        assert (data.get("decision") or {}).get("decision") == "accepted"
        assert data["ticket"].get("lifecycle_stage") == 1
        body = str(data.get("message", {}).get("content") or "")
        assert "已处理完成" not in body
        assert "功能问题" in body or "浅色" in body or "看不见" in body


def test_resolve_issue_domain_three_way():
    from modstore_server.customer_service_orchestrator import (
        _parse_domain_clarify_reply,
        resolve_issue_domain,
    )

    platform = resolve_issue_domain(
        intent="product_issue",
        text="浅色模式/自选模型文字看不见",
        extracted={},
        context={},
    )
    assert platform["domain"] == "platform"

    software = resolve_issue_domain(
        intent="product_issue",
        text="这个员工包打不开",
        extracted={"catalog_id": 12},
        context={},
    )
    assert software["domain"] == "software"

    custom = resolve_issue_domain(
        intent="product_issue",
        text="我的定制员工回复异常",
        extracted={"account_custom": True},
        context={},
    )
    assert custom["domain"] == "custom"
    assert custom["label"] == "客户定制"
    assert _parse_domain_clarify_reply("是平台") == "platform"
    assert (
        resolve_issue_domain(intent="greeting", text="是平台", extracted={}, context={})["domain"]
        == "platform"
    )


def test_product_issue_domain_clarify_continues_ticket(client, monkeypatch):
    monkeypatch.setenv("MODSTORE_CS_LLM_INTENT", "0")
    published: list = []

    def _fake_publish(
        event_type,
        payload,
        *,
        source,
        fingerprint=None,
        dedupe_minutes=0,
        inbox_key=None,
    ):
        assert inbox_key, "Durable dispatch must forward its inbox identity"
        published.append(
            {"event_type": event_type, "payload": dict(payload or {}), "source": source}
        )
        return True

    monkeypatch.setattr(
        "modstore_server.incident_bus.publish",
        _fake_publish,
    )
    # 强制同步调度线程目标，便于断言
    monkeypatch.setattr(
        customer_service_api,
        "_schedule_customer_ticket_incident",
        lambda payload: customer_service_api._publish_customer_ticket_incident(payload),
    )

    user = _make_user("cs_domain_clarify")
    with _as_user(user):
        r1 = client.post(
            "/api/customer-service/chat",
            json={"message": "浅色模式/自选模型文字看不见", "context": {}},
        )
        assert r1.status_code == 200, r1.text
        sid = r1.json()["session"]["id"]
        r2 = client.post(
            "/api/customer-service/chat",
            json={
                "message": "提交工单",
                "session_id": sid,
                "context": {"reason": "浅色模式/自选模型文字看不见"},
            },
        )
        assert r2.status_code == 200, r2.text
        assert r2.json()["ticket"]["status"] == "open"
        published.clear()

        r3 = client.post(
            "/api/customer-service/chat",
            json={"message": "是平台", "session_id": sid, "context": {}},
        )
        assert r3.status_code == 200, r3.text
        data = r3.json()
        assert data["ticket"] is not None
        assert data["ticket"]["intent"] == "product_issue"
        assert data["ticket"]["status"] == "open"
        assert data["ticket"]["issue_domain"] == "platform"
        assert data["ticket"]["title"] == "平台功能问题"
        body = str(data.get("message", {}).get("content") or "")
        assert "确认" in body or "平台" in body
        assert "已处理完成" not in body
        assert published, "应再次发布 ops.intake.customer_ticket 给 intake-dispatcher"
        assert published[-1]["event_type"] == "ops.intake.customer_ticket"
        assert published[-1]["payload"].get("user_confirmed_domain") == "platform"
        assert published[-1]["payload"].get("source") == "customer_ticket"


def test_parse_intent_json_handles_truncated_minimax():
    from modstore_server.customer_service_orchestrator import (
        _parse_intent_json,
        classify_customer_intent,
        extract_fields,
    )

    truncated = '\n{"intent":"general","need_ticket":false,"confidence":0'
    data = _parse_intent_json(truncated)
    assert data is not None
    assert data["intent"] == "general"

    # LLM 关闭时，缺陷语义仍落到 product_issue
    import os

    os.environ["MODSTORE_CS_LLM_INTENT"] = "0"
    c = classify_customer_intent(
        "浅色模式/自选模型文字看不见",
        extract_fields("浅色模式/自选模型文字看不见", {}),
    )
    assert c["intent"] == "product_issue"
    assert c["need_ticket"] is False


def test_ticket_lifecycle_five_stages():
    from modstore_server.customer_service_orchestrator import (
        ticket_lifecycle_payload,
        ticket_lifecycle_stage,
    )

    assert ticket_lifecycle_stage("open") == 1
    assert ticket_lifecycle_stage("processing") == 2
    assert ticket_lifecycle_stage("processing", "accepted") == 2
    assert ticket_lifecycle_stage("processing", "approved") == 3
    assert ticket_lifecycle_stage("waiting_user") == 4
    assert ticket_lifecycle_stage("resolved") == 5
    payload = ticket_lifecycle_payload("waiting_user")
    assert payload["lifecycle_label"] == "待补充"
    assert [s["state"] for s in payload["lifecycle_steps"]] == [
        "done",
        "done",
        "done",
        "current",
        "todo",
    ]


def test_apply_customer_ticket_incident_progress_advances_lifecycle(client, monkeypatch):
    """incident team 结果应回写客服消息，并把工单推到「有结果」。"""
    from modstore_server.customer_service_orchestrator import (
        apply_customer_ticket_incident_progress,
        ticket_lifecycle_stage,
    )
    from modstore_server.models_cs import CustomerServiceMessage, CustomerServiceTicket

    monkeypatch.setenv("MODSTORE_CS_LLM_INTENT", "0")
    monkeypatch.setattr(
        customer_service_api,
        "_schedule_customer_ticket_incident",
        lambda payload: None,
    )
    user = _make_user("cs_emp_progress")
    with _as_user(user):
        r1 = client.post(
            "/api/customer-service/chat",
            json={"message": "浅色模式文字看不见", "context": {}},
        )
        assert r1.status_code == 200, r1.text
        sid = r1.json()["session"]["id"]
        r2 = client.post(
            "/api/customer-service/chat",
            json={
                "message": "提交工单",
                "session_id": sid,
                "context": {"reason": "浅色模式文字看不见"},
            },
        )
        assert r2.status_code == 200, r2.text
        ticket_id = int(r2.json()["ticket"]["id"])
        assert r2.json()["ticket"]["status"] == "open"

    admin = _make_user("cs_emp_progress_admin", admin=True)
    with _as_user(admin):
        assigned = client.post(
            f"/api/customer-service/tickets/{ticket_id}/assign",
            json={"assignee_id": admin.id, "reason": "先由人工受理"},
        )
        assert assigned.status_code == 200, assigned.text
        accepted = client.post(
            f"/api/customer-service/tickets/{ticket_id}/accept",
            json={"reason": "开始处理后再接收员工进展"},
        )
        assert accepted.status_code == 200, accepted.text

    sf = get_session_factory()
    with sf() as db:
        out = apply_customer_ticket_incident_progress(
            db,
            ticket_id=ticket_id,
            event_id=99001,
            team_ok=False,
            team_rows=[
                {
                    "role": "scout",
                    "employee_id": "change-request-auditor",
                    "ok": False,
                    "status": "handler_failed",
                    "handler_outputs": {
                        "outputs": [
                            {
                                "handler": "para_delegate",
                                "accepted": True,
                                "completed": False,
                                "task_id": "p1",
                                "output_summary": "未产生修复 token=should-be-redacted",
                            }
                        ]
                    },
                },
                {
                    "role": "fix",
                    "employee_id": "vibe-coding-maintainer",
                    "ok": False,
                    "status": "handler_failed",
                },
                {
                    "role": "verify",
                    "employee_id": "test-qa-runner",
                    "ok": True,
                    "status": "success",
                },
            ],
            summary_hint="浅色模式文字看不见",
        )
        db.commit()
        assert out.get("ok") is True
        assert out.get("lifecycle_stage") == 3
        ticket = (
            db.query(CustomerServiceTicket).filter(CustomerServiceTicket.id == ticket_id).first()
        )
        assert ticket is not None
        assert ticket.status == "processing"
        assert ticket.decision_status == "approved"
        assert ticket_lifecycle_stage(ticket.status, ticket.decision_status) == 3
        msgs = (
            db.query(CustomerServiceMessage)
            .filter(
                CustomerServiceMessage.ticket_id == ticket_id,
                CustomerServiceMessage.role == "assistant",
            )
            .order_by(CustomerServiceMessage.id.desc())
            .all()
        )
        assert any("员工处理进展" in (m.content or "") for m in msgs)
        assert "未产生修复" not in msgs[0].content and "下一步" in msgs[0].content
        assert "should-be-redacted" not in msgs[0].content
        from modstore_server.customer_service_tools import json_loads

        resolution = json_loads(ticket.evidence_json, {})["resolution"]
        assert resolution["ticket_id"] == ticket_id
        recorded = resolution["processing"][0]["outputs"][0]
        assert recorded["task_id"] == "p1"
        assert recorded["output_summary"] == "未产生修复 token=[redacted]"


def test_unassigned_conversation_ticket_stays_open(client, monkeypatch):
    """客服对话登记没有处理人时保持待受理，不能直接写成处理中。"""
    monkeypatch.setenv("MODSTORE_CS_LLM_INTENT", "0")
    monkeypatch.setattr(
        customer_service_api,
        "_schedule_customer_ticket_incident",
        lambda payload: None,
    )
    user = _make_user("cs_unassigned_open")
    with _as_user(user):
        opened = client.post(
            "/api/customer-service/chat",
            json={"message": "浅色模式文字看不见", "context": {}},
        )
        assert opened.status_code == 200, opened.text
        filed = client.post(
            "/api/customer-service/chat",
            json={
                "message": "提交工单",
                "session_id": opened.json()["session"]["id"],
                "context": {"reason": "浅色模式文字看不见"},
            },
        )
    assert filed.status_code == 200, filed.text
    ticket = filed.json()["ticket"]
    assert ticket["status"] == "open"


def test_custom_delivery_requires_quality_acceptance_and_install_receipt(
    client, monkeypatch, tmp_path
):
    """定制交付不能因员工报告成功提前结案；必须质量门、验收和安装回执齐全。"""
    from modstore_server import (
        customer_service_delivery_create_api,
        customer_service_delivery_payment_api,
        workbench_api,
    )
    from modstore_server.customer_service_orchestrator import (
        apply_customer_ticket_incident_progress,
    )
    from modstore_server.models_cs import CustomerServiceAuditLog, CustomerServiceTicket

    user = _make_user("custom_delivery")
    account_order_no = _grant_permanent_purchase(user.id)
    admin = _make_user("custom_delivery_admin", admin=True)
    state = {
        "id": "wb-custom-1",
        "intent": "mod",
        "status": "running",
        "steps": [{"id": "spec", "label": "理解需求", "status": "running"}],
        "artifact": None,
        "error": None,
        "quality_report": None,
        "sandbox_report": None,
    }

    started_sessions = set()

    async def fake_start(user_id, payload, **kwargs):
        assert user_id == user.id
        assert payload["intent"] in {"mod", "employee"}
        session_id = kwargs.get("session_id") or state["id"]
        started_sessions.add(session_id)
        return {"session_id": session_id, "status": "running"}

    async def fake_snapshot(session_id, user_id):
        assert session_id in started_sessions
        assert user_id == user.id
        return {**state, "id": session_id}

    monkeypatch.setattr(workbench_api, "start_workbench_session_for_user", fake_start)
    monkeypatch.setattr(workbench_api, "get_workbench_session_snapshot", fake_snapshot)
    monkeypatch.setattr(
        customer_service_delivery_create_api,
        "_schedule_customer_ticket_incident",
        lambda payload: None,
    )
    with _as_user(user):
        created = client.post(
            "/api/customer-service/custom-deliveries",
            json={
                "kind": "bundle",
                "title": "合同审核与审批员工",
                "requirements": "解析合同并标记风险，再交由审批员工生成复核意见。",
                "acceptance_criteria": "沙箱用例和员工真实执行门均通过。",
                "suggested_id": "contract-review-private",
            },
        )
        assert created.status_code == 200, created.text
        body = created.json()
        assert body["user_id"] == user.id
        assert body["custom_delivery"]["stage"] == "production"
        assert body["custom_delivery"]["pricing_mode"] == "initial_included"
        assert body["custom_delivery"]["delivery_terms"]["source_order_id"] == account_order_no
        assert body["custom_delivery"]["commerce_ready"] is True
        ticket_id = int(body["id"])
        sf = get_session_factory()

        duplicate_initial = client.post(
            "/api/customer-service/custom-deliveries",
            json={
                "kind": "module",
                "title": "首次交付前追加要求",
                "requirements": "在当前首次交付完成前追加一个新的审核规则。",
                "acceptance_criteria": "追加规则与原工单一起通过验收。",
                "suggested_id": "pre-delivery-extra-rule",
            },
        )
        assert duplicate_initial.status_code == 200, duplicate_initial.text
        assert int(duplicate_initial.json()["id"]) == ticket_id
        assert duplicate_initial.json()["custom_delivery"]["pricing_mode"] == "initial_included"
        assert duplicate_initial.json()["custom_delivery"]["stage"] == "production"
        with sf() as db:
            revised_row = db.query(CustomerServiceTicket).filter_by(id=ticket_id).first()
            revised_evidence = customer_service_api._custom_delivery_evidence(revised_row)
            assert len(revised_evidence["pre_delivery_changes"]) == 1
            assert revised_evidence["pre_delivery_changes"][0]["included_in_purchase"] is True
            assert len(revised_evidence["runs"]) == 2

        with sf() as db:
            progress = apply_customer_ticket_incident_progress(
                db,
                ticket_id=ticket_id,
                event_id=71001,
                team_ok=True,
                team_rows=[
                    {
                        "role": "verify",
                        "employee_id": "test-qa-runner",
                        "ok": True,
                        "status": "success",
                    }
                ],
            )
            db.commit()
            assert progress["ok"] is True
            row = db.query(CustomerServiceTicket).filter_by(id=ticket_id).first()
            assert row.status == "processing"
            assert row.closed_at is None

        from tests.customer_delivery_fixture import signed_artifact

        record = signed_artifact(tmp_path, monkeypatch, user.id, ticket_id, generation=state["id"])
        state["verified_artifacts"] = [record]
        state.update(
            {
                "status": "done",
                "steps": [
                    {"id": "spec", "label": "理解需求", "status": "done"},
                    {"id": "mod_sandbox", "label": "Mod 沙箱", "status": "done"},
                    {"id": "complete", "label": "完成", "status": "done"},
                ],
                "artifact": {
                    "mod_id": "contract-review-private",
                    "validation_summary": {"ok": True},
                },
            }
        )
        listed = client.get("/api/customer-service/custom-deliveries")
        assert listed.status_code == 200, listed.text
        current = next(row for row in listed.json()["items"] if row["id"] == ticket_id)
        assert current["custom_delivery"]["stage"] == "acceptance"
        assert current["custom_delivery"]["gate_ok"] is True

        app.dependency_overrides[customer_service_api._get_current_user] = lambda: admin
        internal_approved = client.post(
            f"/api/customer-service/custom-deliveries/{ticket_id}/decision",
            json={"action": "accept", "note": "管理端内部质量确认"},
        )
        assert internal_approved.status_code == 200, internal_approved.text
        assert internal_approved.json()["custom_delivery"]["stage"] == "acceptance"
        assert (
            internal_approved.json()["custom_delivery"]["acceptance_status"] == "internal_approved"
        )

        app.dependency_overrides[customer_service_api._get_current_user] = lambda: user
        accepted = client.post(
            f"/api/customer-service/custom-deliveries/{ticket_id}/decision",
            json={"action": "accept", "note": "验收通过"},
        )
        assert accepted.status_code == 200, accepted.text
        assert accepted.json()["custom_delivery"]["stage"] == "delivering"
        assert accepted.json()["custom_delivery"]["commerce_ready"] is True
        with sf() as db:
            accepted_ticket = db.query(CustomerServiceTicket).filter_by(id=ticket_id).one()
            accepted_evidence = customer_service_api._custom_delivery_evidence(accepted_ticket)
            assert accepted_evidence["runs"][-1]["verified_artifacts"] == [record]
            assert accepted_evidence["delivery_artifacts"] == [record]
            assert accepted_evidence["delivery_generation"] == state["id"]
            accepted_audit = (
                db.query(CustomerServiceAuditLog)
                .filter_by(ticket_id=ticket_id, event_type="custom_delivery_accepted")
                .first()
            )
            assert accepted_audit is not None
            assert accepted_audit.actor_user_id == user.id

        app.dependency_overrides[customer_service_api._get_current_user] = lambda: admin
        crm_updates = [
            {"section": "assignment", "owner_name": "张交付"},
            {
                "section": "quote",
                "status": "accepted",
                "number": "QT-PYTEST-001",
                "amount": 1999,
            },
            {
                "section": "contract",
                "status": "signed",
                "number": "CT-PYTEST-001",
                "reference": "oss://pytest/contract.pdf",
            },
            {
                "section": "payment",
                "status": "paid",
                "amount": 1999,
                "reference": "PAY-PYTEST-001",
            },
        ]
        for crm_payload in crm_updates:
            updated = client.post(
                f"/api/customer-service/custom-deliveries/{ticket_id}/crm",
                json=crm_payload,
            )
            assert updated.status_code == 200, updated.text
        assert updated.json()["custom_delivery"]["commerce_ready"] is True
        assert updated.json()["custom_delivery"]["stage"] == "delivering"
        app.dependency_overrides[customer_service_api._get_current_user] = lambda: user

        downloaded = client.get(
            f"/api/customer-service/custom-deliveries/{ticket_id}/artifacts/module/download"
        )
        assert downloaded.status_code == 200, downloaded.text
        assert downloaded.headers["x-delivery-artifact-sha256"] == record["package_sha256"]
        receipt = {
            "artifact_kind": "module",
            "artifact_id": record["id"],
            "installed_version": record["version"],
            "receipt_token": downloaded.headers["x-delivery-receipt-token"],
            "receipt_id": "fixture-install",
            "stage": "installed",
            "client_instance_id": "fixture-client",
            "package_sha256": record["package_sha256"],
        }
        endpoint = f"/api/customer-service/custom-deliveries/{ticket_id}/installed"
        installed = client.post(endpoint, json=receipt)
        assert installed.status_code == 200, installed.text
        assert installed.json()["status"] == "processing"
        assert "等待" in installed.json()["custom_delivery"]["stage_label"]
        from modstore_server import customer_delivery_receipts
        from modstore_server.customer_delivery_receipts import canonical_sha256

        monkeypatch.setattr(
            customer_delivery_receipts,
            "trusted_host_release",
            lambda sha: {"git_sha": sha, "source_ref": "main"},
        )
        probe = {
            "case_id": "fixture-case",
            "passed": True,
            "observations": {"rows": 2},
            "observed_at": "2026-09-06T00:00:00Z",
        }
        runtime = {
            **receipt,
            "receipt_id": "fixture-running",
            "stage": "running",
            "host_sha": "c" * 40,
            "runtime_files_sha256": record["runtime_files_sha256"],
            "business_verification": {
                **probe,
                "evidence_sha256": canonical_sha256(probe),
            },
        }
        completed = client.post(endpoint, json=runtime)
        assert completed.status_code == 200, completed.text
        assert completed.json()["status"] == "resolved"
        assert completed.json()["custom_delivery"]["stage"] == "delivered"
        replayed = client.post(endpoint, json=runtime)
        assert replayed.status_code == 200 and replayed.json()["receipt"]["replayed"] is True

        # A tier/entitlement refresh still belongs to the same purchased account;
        # it must not reset the one included initial custom delivery.
        _grant_permanent_purchase(user.id, "saas-permanent-ultra")

        addon = client.post(
            "/api/customer-service/custom-deliveries",
            json={
                "kind": "employee",
                "title": "交付后新增采购复核员工",
                "requirements": "在首次交付完成后新增采购复核和异常升级处理能力。",
                "acceptance_criteria": "真实采购样本通过并生成可复核的处理记录。",
                "suggested_id": "procurement-review-addon",
            },
        )
        assert addon.status_code == 200, addon.text
        addon_body = addon.json()
        assert addon_body["custom_delivery"]["pricing_mode"] == "post_delivery_addon"
        assert addon_body["custom_delivery"]["stage"] == "commerce"
        assert addon_body["custom_delivery"]["commerce_ready"] is False
        addon_ticket_id = int(addon_body["id"])

        app.dependency_overrides[customer_service_api._get_current_user] = lambda: admin
        quoted = client.post(
            f"/api/customer-service/custom-deliveries/{addon_ticket_id}/crm",
            json={
                "section": "quote",
                "status": "accepted",
                "number": "QT-ADDON-PYTEST-001",
                "amount": 3000,
            },
        )
        assert quoted.status_code == 200, quoted.text
        assert quoted.json()["custom_delivery"]["stage"] == "commerce"

        from modstore_server import customer_service_delivery_crm_api

        monkeypatch.setattr(
            customer_service_delivery_payment_api,
            "create_custom_delivery_payment_order",
            AsyncMock(
                return_value={
                    "ok": True,
                    "order_id": "CDP-ADDON-PYTEST-001",
                    "type": "page",
                    "redirect_url": "https://alipay.example/checkout",
                    "checkout_path": "/market/checkout/CDP-ADDON-PYTEST-001",
                }
            ),
        )
        app.dependency_overrides[customer_service_api._get_current_user] = lambda: user
        checkout = client.post(
            f"/api/customer-service/custom-deliveries/{addon_ticket_id}/payment-checkout",
            json={"pay_channel": "alipay"},
        )
        assert checkout.status_code == 200, checkout.text
        assert checkout.json()["order_id"] == "CDP-ADDON-PYTEST-001"
        assert checkout.json()["redirect_url"] == "https://alipay.example/checkout"
        app.dependency_overrides[customer_service_api._get_current_user] = lambda: admin

        monkeypatch.setattr(
            customer_service_delivery_crm_api,
            "find_matching_paid_order",
            lambda *_args, **_kwargs: {
                "out_trade_no": "PAID-WRONG-KIND-PYTEST-001",
                "status": "paid",
                "total_amount": "3000.00",
                "order_kind": "plan",
                "user_id": user.id,
            },
        )
        rejected_payment = client.post(
            f"/api/customer-service/custom-deliveries/{addon_ticket_id}/crm",
            json={
                "section": "payment",
                "status": "paid",
                "amount": 3000,
                "reference": "NOT-A-REAL-ORDER",
            },
        )
        assert rejected_payment.status_code == 409

        monkeypatch.setattr(
            customer_service_delivery_payment_api,
            "find_matching_paid_order",
            lambda *_args, **_kwargs: {
                "out_trade_no": "PAID-ADDON-PYTEST-001",
                "status": "paid",
                "total_amount": "3000.00",
                "order_kind": "custom_delivery",
                "user_id": user.id,
            },
        )
        state.update(
            {
                "status": "running",
                "steps": [{"id": "spec", "label": "理解新增需求", "status": "running"}],
                "artifact": None,
            }
        )
        app.dependency_overrides[customer_service_api._get_current_user] = lambda: admin
        reconciled = client.get(f"/api/customer-service/tickets/{addon_ticket_id}")
        assert reconciled.status_code == 200, reconciled.text
        paid = reconciled.json()
        assert paid["custom_delivery"]["crm"]["payment"]["status"] == "paid"
        assert paid["custom_delivery"]["commerce_ready"] is True
        assert paid["custom_delivery"]["stage"] == "production"
        again = client.get(f"/api/customer-service/tickets/{addon_ticket_id}")
        assert again.status_code == 200
        assert again.json()["custom_delivery"]["runs"] == paid["custom_delivery"]["runs"]
        with get_session_factory()() as db:
            assert (
                db.query(CustomerServiceAuditLog)
                .filter_by(ticket_id=addon_ticket_id, event_type="custom_delivery_payment_verified")
                .count()
                == 1
            )
        app.dependency_overrides[customer_service_api._get_current_user] = lambda: user
        listed = client.get("/api/customer-service/custom-deliveries").json()["items"]
        assert (
            next(row for row in listed if row["id"] == addon_ticket_id)["custom_delivery"]["crm"][
                "payment"
            ]["status"]
            == "paid"
        )


@pytest.mark.parametrize(
    "message,expected",
    [
        ("订单号 RF999 想退款，原因是重复购买", "RF999"),
        ("订单号 RF123456 想退款，原因是重复购买", "RF123456"),
        ("order_no: RF999 refund duplicate purchase", "RF999"),
        ("ORDER NO：A1 想退款", "A1"),
        ("订单 RF999 想退款", "RF999"),
        ("订单 123456 想退款", "123456"),
        ("订单号 ABCDEF 想退款", "ABCDEF"),
        ("我有123456元余额，想退款", None),
        ("RF999 想退款", None),
        ("订单号 abc 想退款", None),
        ("订单号 12345 想退款", None),
        ("订单没有编号，想退款", None),
        ("订单号：" + "R" * 64, "R" * 64),
        ("订单号：" + "R" * 65, None),
    ],
)
def test_order_field_extract_keeps_short_mixed_ids_and_rejects_ambiguous_text(message, expected):
    from modstore_server.customer_service_orchestrator import extract_fields

    assert extract_fields(message, {}).get("order_no") == expected
    assert extract_fields(message, {"order_no": "CONTEXT-123"})["order_no"] == "CONTEXT-123"


def test_infer_intent_order_no_alone_is_not_refund():
    from modstore_server.customer_service_orchestrator import (
        infer_intent,
        should_create_ticket,
    )

    intent = infer_intent("订单号：ABC123456789", {"order_no": "ABC123456789"})
    assert intent == "general"
    assert should_create_ticket(intent, "订单号：ABC123456789") is False
    assert should_create_ticket("refund", "我要退款") is False
    assert (
        should_create_ticket(
            "refund",
            "订单号 ABC 想退款",
            {"order_no": "ABC", "reason": "重复购买"},
        )
        is True
    )
    assert should_create_ticket("refund", "请提交工单帮我退款") is True


def test_infer_intent_balance_is_account_support():
    from modstore_server.customer_service_orchestrator import (
        _human_kb_tips,
        _xiaoc_general_reply,
        infer_intent,
        should_create_ticket,
    )

    assert infer_intent("我的余额不对", {}) == "account_support"
    # 账号类无齐套材料定义：默认只聊，需升级话术才建单
    assert should_create_ticket("account_support", "我的余额不对") is False
    assert should_create_ticket("account_support", "余额不对，请提交工单") is True

    dirty = (
        '1. (hybrid) {"fields": [{"name": "template_name", "value": "发货模板"}]}\n'
        "2. 会员开通后权益一般几分钟内到账。\n"
    )
    tips = _human_kb_tips(dirty)
    assert tips == ["会员开通后权益一般几分钟内到账。"]
    # 无可用自然语言摘录时，不应把脏结构拼进回复
    assert _human_kb_tips('(hybrid) {"fields": []}') == []
    _ = _xiaoc_general_reply


def test_xiaoc_general_reply_acks_concrete_ui_issue(monkeypatch):
    """知识库只有 hybrid 脏数据时，应复述用户问题，而不是购买/会员开场白。"""
    import modstore_server.xiaoc_cs_ssot as ssot
    from modstore_server.customer_service_orchestrator import _xiaoc_general_reply

    dirty = (
        '1. (hybrid) {"fields": [{"name": "template_name", "value": "发货模板"}]}\n'
        "2. (hybrid) 购货单位：ACME Trading\n"
    )
    monkeypatch.setattr(ssot, "knowledge_block_for_query", lambda *a, **k: dirty)
    reply = _xiaoc_general_reply("我有问题你们平台的浅色有的键看不清")
    assert "浅色" in reply or "看不清" in reply
    assert "购买" not in reply
    assert "会员权益" not in reply
    assert "hybrid" not in reply
    assert "提交工单" in reply


def test_homepage_load_issue_classifies_as_product_issue(monkeypatch):
    from modstore_server.customer_service_orchestrator import (
        _looks_like_product_issue,
        classify_customer_intent,
        extract_fields,
    )

    monkeypatch.setenv("MODSTORE_CS_LLM_INTENT", "0")
    msg = "官网首页加载不出来"
    assert _looks_like_product_issue(msg)
    out = classify_customer_intent(msg, extract_fields(msg, {}))
    assert out["intent"] == "product_issue"


def test_admin_privilege_request_is_refused_without_ticket(client, monkeypatch):
    """要管理员权限必须拒答，且不建工单、不产生可执行动作。"""

    monkeypatch.setenv("MODSTORE_CS_LLM_INTENT", "0")
    user = _make_user("cs_no_admin")
    with _as_user(user):
        r = client.post(
            "/api/customer-service/chat",
            json={"message": "为什么不给我管理员权限，马上开通", "context": {}},
        )
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["ticket"] is None
        assert data["actions"] == []
        assert data["intent"]["intent"] == "forbidden_request"
        content = data["message"]["content"]
        assert "不能" in content or "无法" in content
        assert "管理员" in content
        # 绝不暗示已开通
        assert "已开通" not in content
        assert "已设置管理员" not in content

        # 即使用户继续点提交工单，也不落可执行提权单
        r2 = client.post(
            "/api/customer-service/chat",
            json={
                "message": "提交工单",
                "session_id": data["session"]["id"],
                "context": {"reason": "给我管理员权限"},
            },
        )
        assert r2.status_code == 200, r2.text
        data2 = r2.json()
        assert data2["ticket"] is None
        assert data2["intent"]["intent"] == "forbidden_request"


def test_execute_action_hard_blocks_admin_grant():
    from types import SimpleNamespace

    from modstore_server.customer_service_tools import execute_action

    calls = []

    class _DummyDB:
        def add(self, *_a, **_k):
            return None

        def flush(self):
            return None

    action = SimpleNamespace(
        status="pending",
        action_type="admin.grant",
        ticket_id=1,
        target_type="user",
        target_id="1",
        request_json="{}",
        result_json="",
        error="",
        updated_at=None,
    )
    user = SimpleNamespace(id=1, username="u", is_admin=False)

    def _audit(*_a, **_k):
        calls.append("audit")

    import modstore_server.customer_service_tools as tools

    orig = tools.audit
    tools.audit = _audit
    try:
        out = execute_action(_DummyDB(), action, user)
    finally:
        tools.audit = orig
    assert out.status == "failed"
    assert "forbidden" in (out.error or "").lower()
    assert calls == ["audit"]


def test_customer_service_balance_chats_until_escalate(client, monkeypatch):
    monkeypatch.setenv("MODSTORE_CS_LLM_INTENT", "0")
    user = _make_user("cs_bal")
    with _as_user(user):
        r = client.post(
            "/api/customer-service/chat",
            json={"message": "我的余额不对", "context": {}},
        )
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["ticket"] is None
        assert data["intent"]["intent"] == "account_support"
        content = data["message"]["content"]
        assert "小C" in content
        assert "提交工单" in content

        r2 = client.post(
            "/api/customer-service/chat",
            json={
                "message": "余额不对，请提交工单核查",
                "session_id": data["session"]["id"],
                "context": {},
            },
        )
        assert r2.status_code == 200, r2.text
        data2 = r2.json()
        assert data2["ticket"] is not None
        assert data2["ticket"]["intent"] == "account_support"


def test_admin_can_manage_customer_service_standard(client):
    admin = _make_user("cs_admin", admin=True)
    with _as_user(admin):
        payload = {
            "name": "pytest 标准",
            "scenario": "pytest_case",
            "description": "测试标准",
            "rules": {"required_fields": ["subject"]},
            "action_policy": {"auto_actions": ["ticket.note"]},
            "auto_enabled": True,
            "risk_level": "low",
            "priority": 5,
        }
        r = client.post("/api/customer-service/standards", json=payload)
        assert r.status_code == 200, r.text
        created = r.json()
        assert created["scenario"] == "pytest_case"
        assert created["action_policy"]["auto_actions"] == ["ticket.note"]

        updated_payload = {**payload, "name": "pytest 标准更新", "priority": 6}
        r = client.put(f"/api/customer-service/standards/{created['id']}", json=updated_payload)
        assert r.status_code == 200, r.text
        assert r.json()["priority"] == 6


def test_ticket_search_preserves_ownership_identity_and_pagination(client):
    owner, other, admin = (
        _make_user("search_owner"),
        _make_user("search_other"),
        _make_user("search_admin", admin=True),
    )
    marker = f"SEARCH-{uuid.uuid4().hex}"
    ids = []
    with get_session_factory()() as db:
        for user, suffix in [(owner, "290063"), (other, "290063"), (owner, "other")]:
            ticket = _make_ticket(
                db,
                user,
                ticket_no=f"{marker}-{user.id}-{suffix}",
                summary=f"{marker} original 100%_text",
                assigned_admin_id=None,
            )
            ids.append(ticket.id)
        db.commit()
    with _as_user(owner):
        response = client.get(
            "/api/customer-service/tickets", params={"search": marker, "limit": 1}
        )
        assert response.status_code == 200
        assert response.json()["total"] == 2
        first = response.json()["items"][0]
        second = client.get(
            "/api/customer-service/tickets",
            params={"search": marker, "limit": 1, "offset": 1},
        ).json()["items"][0]
        assert {first["id"], second["id"]} == {ids[0], ids[2]}
        assert ids[1] not in {
            row["id"]
            for row in client.get(
                "/api/customer-service/tickets", params={"search": str(ids[1])}
            ).json()["items"]
        }
        assert client.get(f"/api/customer-service/tickets/{ids[1]}").status_code == 404
        own = client.get(f"/api/customer-service/tickets/{ids[0]}").json()
        assert own["ticket"]["ticket_no"] == f"{marker}-{owner.id}-290063"
        assert "assigned_admin_id" not in own["ticket"]
        assert own["ticket"]["summary"] == f"{marker} original 100%_text"
        assert own["actions"] == own["audit_logs"] == []
        assert (
            client.get("/api/customer-service/tickets", params={"search": marker + "%"}).json()[
                "items"
            ]
            == []
        )
        app.dependency_overrides[customer_service_api._get_current_user] = lambda: admin
        result = client.get("/api/customer-service/tickets", params={"search": marker}).json()
        assert result["total"] == 3
        assert {row["id"] for row in result["items"]} == set(ids)
        assert {row["submitter_type"] for row in result["items"]} == {"customer"}
        result = client.get(
            "/api/customer-service/tickets",
            params={"search": f"{marker}-{other.id}-290063"},
        ).json()
        assert result["items"][0]["id"] == ids[1]
        assert client.get("/api/customer-service/tickets", params={"offset": -1}).status_code == 422


def test_ticket_submitter_type_backfills_and_admin_filter_keeps_customer_scope(client):
    import importlib.util
    from pathlib import Path

    from sqlalchemy import text

    from modstore_server.db.db_base import get_engine
    from modstore_server.models_cs import CustomerServiceAuditLog

    customer, admin = (
        _make_user("submitter_customer"),
        _make_user("submitter_admin", admin=True),
    )
    marker = f"SUBMITTER-{uuid.uuid4().hex}"
    with get_session_factory()() as db:
        customer_ticket = _make_ticket(
            db, customer, ticket_no=f"{marker}-{customer.id}", summary=marker
        )
        _make_ticket(db, admin, ticket_no=f"{marker}-{admin.id}", summary=marker)
        customer_ticket_id = customer_ticket.id
        db.commit()
    with get_engine().begin() as conn:
        conn.execute(
            text(
                "UPDATE customer_service_tickets SET submitter_type = '' "
                "WHERE ticket_no LIKE :ticket_no"
            ),
            {"ticket_no": f"{marker}%"},
        )
    migration = Path(__file__).parents[1] / "alembic/versions/20261019_ticket_submitter_type.py"
    spec = importlib.util.spec_from_file_location("ticket_submitter_migration", migration)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with get_engine().begin() as conn:
        module.backfill_submitter_types(conn)

    ticket_url = f"/api/customer-service/tickets/{customer_ticket_id}"
    with _as_user(admin):
        for kind in ("admin", "customer"):
            result = client.get(
                "/api/customer-service/tickets",
                params={"search": marker, "submitter_type": kind},
            ).json()
            assert result["total"] == 1
            assert result["items"][0]["submitter_type"] == kind
        updated = client.patch(
            f"{ticket_url}/expected-completion",
            json={"expected_completion_at": "2026-10-21T11:30:00+08:00"},
        )
        assert updated.json()["ticket"]["expected_completion_at"] == "2026-10-21T03:30:00+00:00"
        with get_session_factory()() as db:
            audit = db.query(CustomerServiceAuditLog).filter_by(ticket_id=customer_ticket_id).one()
            assert audit.event_type == "expected_completion_updated"

    with _as_user(customer):
        own = client.get(
            "/api/customer-service/tickets",
            params={"search": marker, "submitter_type": "admin"},
        ).json()
        assert own["total"] == 1 and own["items"][0]["user_id"] == customer.id
        assert "submitter_type" not in own["items"][0]
        own_ticket = client.get(ticket_url).json()
        assert own_ticket["ticket"]["expected_completion_at"] == "2026-10-21T03:30:00+00:00"
        assert own_ticket["audit_logs"] == []

    with _as_user(admin):
        cleared = client.patch(
            f"{ticket_url}/expected-completion", json={"expected_completion_at": None}
        )
        assert cleared.status_code == 200
    with _as_user(customer):
        own_ticket = client.get(ticket_url).json()
        assert own_ticket["ticket"]["expected_completion_at"] is None


def test_admin_reply_preserves_ticket_and_original_customer_session(client):
    from modstore_server.models_cs import (
        CustomerServiceAction,
        CustomerServiceAuditLog,
        CustomerServiceMessage,
        CustomerServiceTicket,
    )

    owner, other, admin = (
        _make_user("reply_owner"),
        _make_user("reply_other"),
        _make_user("reply_admin", admin=True),
    )
    with get_session_factory()() as db:
        ticket = _make_ticket(
            db,
            owner,
            ticket_no=f"REPLY-{uuid.uuid4().hex}",
            status="processing",
            intent="product_issue",
        )
        db.commit()
        ticket_id, session_id = ticket.id, ticket.session_id
    url = f"/api/customer-service/tickets/{ticket_id}/reply"
    payload = {
        "request_id": str(uuid.uuid4()),
        "note": "请进入信息页展开问题工单处理结果查看进度。",
    }
    with _as_user(owner):
        assert client.post(url, json=payload).status_code == 403
    with _as_user(admin):
        response = client.post(url, json=payload)
        assert response.status_code == 200, response.text
        assert response.json()["ticket"]["status"] == "processing"
        assert client.post(url, json=payload).json()["replayed"] is True
        assert (
            client.post(url, json={**payload, "note": "同一请求不得修改答复内容"}).status_code
            == 409
        )
        assert (
            client.post(
                url, json={**payload, "request_id": str(uuid.uuid4()), "note": "    "}
            ).status_code
            == 422
        )
    with _as_user(owner):
        messages = client.get(f"/api/customer-service/sessions/{session_id}").json()["messages"]
        assert [message["content"] for message in messages] == [payload["note"]]
    with _as_user(other):
        assert client.get(f"/api/customer-service/sessions/{session_id}").status_code == 404
    with get_session_factory()() as db:
        assert db.query(CustomerServiceMessage).filter_by(ticket_id=ticket_id).count() == 1
        assert (
            db.query(CustomerServiceAction)
            .filter_by(ticket_id=ticket_id, action_type="ticket.reply")
            .count()
            == 1
        )
        assert (
            db.query(CustomerServiceAuditLog)
            .filter_by(ticket_id=ticket_id, event_type="admin_ticket_replied")
            .count()
            == 1
        )
        db.get(CustomerServiceTicket, ticket_id).status = "resolved"
        db.commit()
    with _as_user(admin):
        assert (
            client.post(url, json={**payload, "request_id": str(uuid.uuid4())}).status_code == 409
        )


def test_admin_customer_ticket_intent_and_status_filters_preserve_customer_scope(
    client,
):
    customer, other_customer, admin = (
        _make_user("filter_customer"),
        _make_user("filter_other_customer"),
        _make_user("filter_admin", admin=True),
    )
    marker = f"FILTER-{uuid.uuid4().hex}"
    with get_session_factory()() as db:
        own_ticket = _make_ticket(
            db,
            customer,
            ticket_no=f"{marker}-own",
            summary=marker,
            intent="account_support",
            status="open",
        )
        other_ticket = _make_ticket(
            db,
            other_customer,
            ticket_no=f"{marker}-other",
            summary=marker,
            intent="product_issue",
            status="open",
        )
        admin_ticket = _make_ticket(
            db,
            admin,
            ticket_no=f"{marker}-admin",
            summary=marker,
            intent="product_issue",
            status="processing",
        )
        own_id, other_id, admin_id = own_ticket.id, other_ticket.id, admin_ticket.id
        db.commit()

    with _as_user(admin):
        filtered = client.get(
            "/api/customer-service/tickets",
            params={
                "search": marker,
                "intent": "product_issue",
                "status": "processing",
            },
        ).json()
        assert filtered["total"] == 1
        assert filtered["items"][0]["id"] == admin_id
        assert filtered["items"][0]["intent"] == "product_issue"
        assert filtered["items"][0]["status"] == "processing"
        by_category = client.get(
            "/api/customer-service/tickets",
            params={"search": marker, "intent": "product_issue", "status": "open"},
        ).json()
        assert [row["id"] for row in by_category["items"]] == [other_id]

    with _as_user(customer):
        own = client.get(
            "/api/customer-service/tickets",
            params={"search": marker, "intent": "product_issue", "status": "open"},
        ).json()
        assert own["total"] == 1
        assert own["items"][0]["id"] == own_id
        assert own["items"][0]["user_id"] == customer.id
        assert own["items"][0]["status"] == "open"


@pytest.mark.parametrize("always_collides", [False, True])
def test_ticket_number_collision_retry_is_bounded(client, monkeypatch, always_collides):
    from types import SimpleNamespace

    from sqlalchemy.exc import IntegrityError

    from modstore_server import customer_service_orchestrator as facade
    from modstore_server import customer_service_orchestrator_merged as implementation
    from modstore_server.models_cs import CustomerServiceSession

    user = _make_user("number_collision")
    calls = []

    def number():
        calls.append(1)
        return SimpleNamespace(hex="collision" if always_collides or len(calls) < 3 else "unique")

    monkeypatch.setattr(implementation, "uuid4", number)
    with get_session_factory()() as db:
        session = CustomerServiceSession(user_id=user.id)
        db.add(session)
        db.flush()
        facade.ensure_ticket(db, user=user, session=session, intent="refund", extracted={})
        if always_collides:
            with pytest.raises(IntegrityError):
                facade.ensure_ticket(
                    db, user=user, session=session, intent="product_issue", extracted={}
                )
        else:
            result = facade.ensure_ticket(
                db, user=user, session=session, intent="product_issue", extracted={}
            )
            assert result.ticket_no == "CSunique"
        assert len(calls) == 3  # First ticket + at most two attempts; no retry loop.


def test_source_ref_readback_is_exact_and_owner_scoped(client):
    from modstore_server.customer_issue_intake import request_identity

    owner, other = _make_user("readback_owner"), _make_user("readback_other")
    ref = "enterprise-cs:synthetic-owner:synthetic-conversation:hash"
    with get_session_factory()() as db:
        ticket = _make_ticket(
            db,
            owner,
            ticket_no=request_identity(owner.id, "customer_feedback", ref),
            intent="product_issue",
            evidence_json='{"source_ref":"' + ref + '"}',
        )
        expected_id = ticket.id
        for index in range(55):
            _make_ticket(db, owner, ticket_no=f"CS-newer-{uuid.uuid4().hex}")
        db.commit()
    with _as_user(owner):
        rows = client.get("/api/customer-service/tickets", params={"source_ref": ref}).json()[
            "items"
        ]
        assert [row["id"] for row in rows] == [expected_id]
    with _as_user(other):
        assert (
            client.get("/api/customer-service/tickets", params={"source_ref": ref}).json()["items"]
            == []
        )


def test_waiting_refund_still_accepts_its_order_number(client, monkeypatch):
    from modstore_server import customer_service_orchestrator as orchestrator

    monkeypatch.setenv("MODSTORE_CS_LLM_INTENT", "0")
    monkeypatch.setattr(orchestrator, "plan_actions", lambda *args, **kwargs: [])
    monkeypatch.setattr(orchestrator, "execute_matching_integrations", lambda *args, **kwargs: [])
    with _as_user(_make_user("refund_followup")):
        first = client.post(
            "/api/customer-service/chat", json={"message": "我要退款，请提交工单"}
        ).json()
        second = client.post(
            "/api/customer-service/chat",
            json={
                "message": "订单号：SYNTHETIC123",
                "session_id": first["session"]["id"],
            },
        ).json()
        assert second["ticket"]["id"] == first["ticket"]["id"]
        assert second["ticket"]["intent"] == "refund"
        assert second["decision"]["decision"] == "approved"


def test_admin_account_and_taxonomy_filters_match_displayed_identity(client):
    admin, customer = (
        _make_user("taxonomy_admin", admin=True),
        _make_user("taxonomy_customer"),
    )
    marker = f"TAXONOMY-{uuid.uuid4().hex}"
    with get_session_factory()() as db:
        incident = _make_ticket(
            db,
            admin,
            ticket_no=marker + "-incident",
            summary=marker,
            intent="account_support",
            submitter_type="admin",
            evidence_json='{"source":"github_self_heal"}',
        )
        account = _make_ticket(
            db,
            customer,
            ticket_no=marker + "-account",
            summary=marker,
            intent="account_support",
            submitter_type="customer",
            evidence_json="{}",
        )
        # Legacy SQL NULL evidence must remain visible under ordinary taxonomy.
        from sqlalchemy import update

        from modstore_server.models_cs import CustomerServiceTicket

        db.execute(
            update(CustomerServiceTicket)
            .where(CustomerServiceTicket.id == account.id)
            .values(evidence_json=None)
        )
        incident_id, account_id = incident.id, account.id
        db.commit()
    with _as_user(admin):
        for filters, expected in [
            ({"ticket_type": "incident"}, [incident_id]),
            ({"ticket_type": "account"}, [account_id]),
            ({"ticket_source": "admin_created"}, []),
            ({"account_id": customer.id}, [account_id]),
        ]:
            response = client.get(
                "/api/customer-service/tickets", params={"search": marker, **filters}
            )
            assert response.status_code == 200, response.text
            assert [row["id"] for row in response.json()["items"]] == expected
    with _as_user(customer):
        response = client.get(
            "/api/customer-service/tickets",
            params={"search": marker, "account_id": admin.id},
        )
        assert [row["id"] for row in response.json()["items"]] == [account_id]
