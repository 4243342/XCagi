from __future__ import annotations

import json

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.application.enterprise_cs_automation import EnterpriseCsAutomationService
from app.application.im_app_service import ImApplicationService
from app.db.models.im import (
    ImConversation,
    ImConversationMember,
    ImCustomerServiceAutomationState,
    ImMessage,
)
from app.db.models.user import Session as UserSession
from app.db.models.user import User


@pytest.fixture()
def cs_db(tmp_path, monkeypatch: pytest.MonkeyPatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'enterprise-cs.db'}")
    User.__table__.create(engine, checkfirst=True)
    UserSession.__table__.create(engine, checkfirst=True)
    ImConversation.__table__.create(engine, checkfirst=True)
    ImConversationMember.__table__.create(engine, checkfirst=True)
    ImMessage.__table__.create(engine, checkfirst=True)
    ImCustomerServiceAutomationState.__table__.create(engine, checkfirst=True)
    session = sessionmaker(bind=engine)()
    session.add(
        User(
            id=7,
            username="enterprise-customer",
            password="!",
            display_name="企业客户",
            is_active=True,
            tier="enterprise",
            account_tier="pro",
            market_user_id=501,
        )
    )
    session.commit()
    monkeypatch.setattr(
        ImApplicationService, "_record_im_message_change", lambda *_args, **_kwargs: 1
    )
    monkeypatch.setattr(ImApplicationService, "_record_im_read_change", lambda *_args, **_kwargs: 1)
    monkeypatch.setattr(
        ImApplicationService, "_maybe_push_cs_message", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr("app.application.enterprise_cs_automation._audit", lambda **_kwargs: None)
    yield session
    session.close()


def _conversation(cs_db):
    svc = ImApplicationService(cs_db)
    cs = svc._ensure_enterprise_dedicated_cs_user()
    assert cs is not None
    conv = svc.get_or_create_direct(7, int(cs.id))
    return svc, int(cs.id), int(conv["id"])


@pytest.mark.asyncio
async def test_low_risk_message_gets_ai_reply_in_same_conversation(
    cs_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, cs_id, conversation_id = _conversation(cs_db)
    customer_message = svc.send_message(
        conversation_id, 7, "如何下载安装 XCAGI？", origin="customer"
    )["message"]

    monkeypatch.delenv("XCAGI_ENTERPRISE_CS_KB_KEY", raising=False)
    observed: dict[str, object] = {}

    async def fake_completion(messages, **kwargs):
        observed["messages"] = messages
        observed["kwargs"] = kwargs
        return {
            "model": "test-model",
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "action": "reply",
                                "reply": "请在官方下载页选择对应平台的安装包。 [1]",
                                "summary": "客户咨询下载安装",
                                "confidence": 0.92,
                                "risk_level": "low",
                                "transfer_reason": "",
                            },
                            ensure_ascii=False,
                        )
                    }
                }
            ],
        }

    monkeypatch.setattr(
        "app.infrastructure.llm.invoke.chat_completion_openai_format", fake_completion
    )
    result = await EnterpriseCsAutomationService(cs_db).handle_customer_message(
        conversation_id=conversation_id,
        customer_user_id=7,
        message_id=int(customer_message["id"]),
        body=customer_message["body"],
    )

    assert result["action"] == "reply"
    messages = svc.list_messages(conversation_id, cs_id, limit=20)
    assert [item["origin"] for item in messages] == ["customer", "ai"]
    assert messages[-1]["body"].endswith("https://xiu-ci.com/download")
    state = cs_db.get(ImCustomerServiceAutomationState, conversation_id)
    assert state is not None
    assert state.mode == "ai"
    assert state.status == "ai_active"
    assert state.summary == "客户咨询下载安装"
    llm_messages = observed["messages"]
    assert isinstance(llm_messages, list)
    assert "必须有产品知识依据" in llm_messages[0]["content"]
    prompt = json.loads(llm_messages[1]["content"])
    assert prompt["latest_customer_message"] == "如何下载安装 XCAGI？"
    assert observed["kwargs"] == {
        "temperature": 0.2,
        "max_tokens": 700,
        "profile": "customer_copilot",
        "reasoning_enabled": False,
    }


@pytest.mark.asyncio
async def test_handoff_request_returns_autonomous_options_without_llm(
    cs_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, cs_id, conversation_id = _conversation(cs_db)
    customer_message = svc.send_message(conversation_id, 7, "请马上转人工", origin="customer")[
        "message"
    ]

    async def forbidden_completion(*_args, **_kwargs):
        raise AssertionError("explicit handoff must not call LLM")

    monkeypatch.setattr(
        "app.infrastructure.llm.invoke.chat_completion_openai_format",
        forbidden_completion,
    )
    result = await EnterpriseCsAutomationService(cs_db).handle_customer_message(
        conversation_id=conversation_id,
        customer_user_id=7,
        message_id=int(customer_message["id"]),
        body=customer_message["body"],
    )

    assert result["action"] == "unresolved"
    assert result["cs_status"] == "ai_unresolved"
    assert result["cs_mode"] == "ai"
    messages = svc.list_messages(conversation_id, cs_id, limit=20)
    assert [item["origin"] for item in messages] == ["customer", "system"]
    assert "提供工单号查询进度" in messages[-1]["body"]


@pytest.mark.asyncio
async def test_high_risk_request_does_not_execute_or_wait_for_an_operator(cs_db) -> None:
    svc, _cs_id, conversation_id = _conversation(cs_db)
    customer_message = svc.send_message(
        conversation_id, 7, "我要退款并修改永久套餐权益", origin="customer"
    )["message"]
    result = await EnterpriseCsAutomationService(cs_db).handle_customer_message(
        conversation_id=conversation_id,
        customer_user_id=7,
        message_id=int(customer_message["id"]),
        body=customer_message["body"],
    )

    assert result["action"] == "unresolved"
    assert result["cs_mode"] == "ai"
    assert "无法办理" in result["message"]["body"]


@pytest.mark.asyncio
async def test_model_failure_retains_the_turn_for_retry(
    cs_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, _cs_id, conversation_id = _conversation(cs_db)
    customer_message = svc.send_message(
        conversation_id, 7, "安装后在哪里登录？", origin="customer"
    )["message"]

    async def unavailable_completion(*_args, **_kwargs):
        return None

    monkeypatch.setattr(
        "app.infrastructure.llm.invoke.chat_completion_openai_format",
        unavailable_completion,
    )
    result = await EnterpriseCsAutomationService(cs_db).handle_customer_message(
        conversation_id=conversation_id,
        customer_user_id=7,
        message_id=int(customer_message["id"]),
        body=customer_message["body"],
    )

    assert result["action"] == "retry"
    assert result["cs_status"] == "ai_retrying"
    assert result["cs_mode"] == "ai"
    state = cs_db.get(ImCustomerServiceAutomationState, conversation_id)
    assert state.last_customer_message_id == 0
    assert state.consecutive_failures == 1


@pytest.mark.asyncio
async def test_two_unsolved_turns_continue_automatic_clarification(
    cs_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, _cs_id, conversation_id = _conversation(cs_db)
    calls = 0

    async def fake_completion(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        return {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "action": "clarify",
                                "reply": "我再帮您确认一个信息：当前看到的报错是什么？",
                                "summary": "客户反馈问题未解决",
                                "confidence": 0.9,
                                "risk_level": "low",
                                "transfer_reason": "",
                            },
                            ensure_ascii=False,
                        )
                    }
                }
            ]
        }

    monkeypatch.setattr(
        "app.infrastructure.llm.invoke.chat_completion_openai_format",
        fake_completion,
    )
    automation = EnterpriseCsAutomationService(cs_db)
    first = svc.send_message(conversation_id, 7, "还是不行，能再看看吗", origin="customer")[
        "message"
    ]
    first_result = await automation.handle_customer_message(
        conversation_id=conversation_id,
        customer_user_id=7,
        message_id=int(first["id"]),
        body=first["body"],
    )
    assert first_result["action"] == "clarify"

    second = svc.send_message(conversation_id, 7, "还是不行，没解决", origin="customer")["message"]
    second_result = await automation.handle_customer_message(
        conversation_id=conversation_id,
        customer_user_id=7,
        message_id=int(second["id"]),
        body=second["body"],
    )

    assert second_result["action"] == "clarify"
    assert second_result["cs_mode"] == "ai"
    assert calls == 2


@pytest.mark.asyncio
async def test_manual_takeover_stops_ai_and_preserves_operator_provenance(
    cs_db,
) -> None:
    svc, _cs_id, conversation_id = _conversation(cs_db)
    automation = EnterpriseCsAutomationService(cs_db)
    automation.set_mode(conversation_id, "human", operator_user_id=99)
    customer_message = svc.send_message(conversation_id, 7, "普通功能怎么用", origin="customer")[
        "message"
    ]
    skipped = await automation.handle_customer_message(
        conversation_id=conversation_id,
        customer_user_id=7,
        message_id=int(customer_message["id"]),
        body=customer_message["body"],
    )
    assert skipped["reason"] == "human_mode"

    svc.cs_reply(
        conversation_id,
        "人工答复",
        origin="manual",
        operator_user_id=99,
    )
    manual = cs_db.execute(
        select(ImMessage).where(
            ImMessage.conversation_id == conversation_id,
            ImMessage.origin == "manual",
        )
    ).scalar_one()
    assert manual.operator_user_id == 99


@pytest.mark.asyncio
async def test_unsupported_model_retains_message_and_records_safe_failure(cs_db, monkeypatch):
    import httpx

    svc, cs_id, conversation_id = _conversation(cs_db)
    message = svc.send_message(conversation_id, 7, "怎样首次登录？", origin="customer")["message"]
    audits = []

    async def failed_completion(*_args, **_kwargs):
        request = httpx.Request("POST", "https://example.invalid/v1/chat/completions")
        response = httpx.Response(
            400,
            request=request,
            json={"error": {"code": "400", "message": "Unsupported model private-model-secret"}},
        )
        response.raise_for_status()

    monkeypatch.setattr(
        "app.infrastructure.llm.invoke.chat_completion_openai_format", failed_completion
    )
    monkeypatch.setattr(
        "app.application.enterprise_cs_automation._audit", lambda **kwargs: audits.append(kwargs)
    )
    result = await EnterpriseCsAutomationService(cs_db).handle_customer_message(
        conversation_id=conversation_id,
        customer_user_id=7,
        message_id=int(message["id"]),
        body=message["body"],
    )
    assert result["action"] == "retry"
    originals = [
        row
        for row in svc.list_messages(conversation_id, cs_id, limit=20)
        if row["origin"] == "customer"
    ]
    assert [row["id"] for row in originals] == [message["id"]]
    failure = next(row for row in audits if row["action"] == "enterprise_cs.ai_failed")
    assert failure["payload"] == {
        "conversation_id": conversation_id,
        "customer_message_id": message["id"],
        "reason": "unsupported_model",
        "status_code": 400,
    }
    assert "private-model-secret" not in json.dumps(audits)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode,outcome,receipt_state,reply_status",
    [
        ("ai", "received", "RECEIVED", "工单已受理"),
        ("human", "received", "RECEIVED", "工单已受理"),
        ("ai", "unknown", "RECEIVED", "暂无法确认"),
        ("ai", "pending_review", "PENDING_REVIEW", "待管理员核实"),
        ("ai", "terminal", "TERMINAL", "已结束"),
        ("human", "revoked", "DISPATCH_REVOKED", "已停止自动派发"),
    ],
)
async def test_explicit_issue_uses_authenticated_idempotent_intake_without_model(
    cs_db,
    monkeypatch,
    mode,
    outcome,
    receipt_state,
    reply_status,
):
    from app.application import client_product_issue_intake as intake

    svc, cs_id, conversation_id = _conversation(cs_db)
    automation = EnterpriseCsAutomationService(cs_db)
    if mode == "human":
        automation.set_mode(conversation_id, mode, operator_user_id=99)
    calls = []

    async def remote(token, path, **kwargs):
        calls.append((token, path, kwargs))
        if kwargs.get("method") == "POST":
            if outcome == "unknown":
                raise ConnectionError("fixture response lost after sending")
            return {
                "success": True,
                "ticket_id": 101,
                "ticket_no": "CS-fixture",
                "dispatch_status": outcome,
            }
        if outcome == "unknown" and len(calls) == 2:
            return {"items": []}
        return {
            "items": [
                {
                    "id": 101,
                    "ticket_no": "CS-fixture",
                    "dispatch_status": outcome,
                    "evidence": {
                        "source_ref": calls[0][2]["payload"]["source_ref"],
                    },
                }
            ]
        }

    async def no_model(*args, **kwargs):
        raise AssertionError("explicit intake must not invoke a model")

    monkeypatch.setattr(intake, "custom_delivery_remote_json", remote)
    monkeypatch.setattr("app.infrastructure.llm.invoke.chat_completion_openai_format", no_model)
    text = (
        "请提交故障工单：Windows版聊天思考过久会断连、报500并整页卡死，期望页面保持可用失败后能恢复"
    )
    message = svc.send_message(conversation_id, 7, text, origin="customer")["message"]
    result = await automation.handle_customer_message(
        conversation_id=conversation_id,
        customer_user_id=7,
        message_id=message["id"],
        body="untrusted caller text is not evidence",
        market_token="fixture-customer-token",
    )
    assert result["action"] == "issue_intake"
    assert result["cs_mode"] == mode
    if mode == "human":
        assert result["cs_status"] == "human_active"
    assert calls[0][0] == "fixture-customer-token"
    payload = calls[0][2]["payload"]
    assert "Windows版聊天思考过久会断连、报500" in payload["description"]
    assert payload["source_ref"].startswith(f"enterprise-cs:501:{conversation_id}:")
    assert "user_id" not in payload
    assert len([call for call in calls if call[2].get("method") == "POST"]) == 1
    reply = result["message"]["body"]
    assert reply_status in reply
    assert ("CS-fixture" in reply) is (outcome != "unknown")
    assert ("暂无法确认" in reply) is (outcome == "unknown")
    assert result["intake"]["state"] == (
        "OWNER_ROUTE_UNAVAILABLE" if outcome == "unknown" else receipt_state
    )
    assert "fixture-customer-token" not in json.dumps(result)
    repeated = await automation.handle_customer_message(
        conversation_id=conversation_id,
        customer_user_id=7,
        message_id=message["id"],
        body=text,
        market_token="fixture-customer-token",
    )
    assert repeated["intake"]["state"] == receipt_state
    assert (repeated["message"] is not None) is (outcome == "unknown")
    followup = svc.send_message(conversation_id, 7, "提交工单", origin="customer")["message"]
    resumed = await automation.handle_customer_message(
        conversation_id=conversation_id,
        customer_user_id=7,
        message_id=followup["id"],
        body=followup["body"],
        market_token="fixture-customer-token",
    )
    assert resumed["intake"]["owner_ticket_no"] == "CS-fixture"
    assert "CS-fixture" in resumed["message"]["body"]
    if mode == "human":
        assert resumed["cs_status"] == "human_active"
    assert len([call for call in calls if call[2].get("method") == "POST"]) == 1


@pytest.mark.asyncio
async def test_bare_issue_request_needs_context_and_bound_identity(cs_db, monkeypatch):
    from app.application import client_product_issue_intake as intake

    async def forbidden(*args, **kwargs):
        raise AssertionError("must not submit without description and authenticated identity")

    monkeypatch.setattr(intake, "custom_delivery_remote_json", forbidden)
    monkeypatch.setattr("app.infrastructure.llm.invoke.chat_completion_openai_format", forbidden)
    svc, cs_id, cid = _conversation(cs_db)
    automation = EnterpriseCsAutomationService(cs_db)
    for text, expected in [
        ("提交工单", "请说明"),
        ("请提交故障工单：Windows500报错卡死", "暂无法确认"),
    ]:
        message = svc.send_message(cid, 7, text, origin="customer")["message"]
        result = await automation.handle_customer_message(
            conversation_id=cid,
            customer_user_id=7,
            message_id=message["id"],
            body=text,
        )
        assert expected in result["message"]["body"]
    result = await automation.handle_customer_message(
        conversation_id=cid,
        customer_user_id=7,
        message_id=result["message"]["id"],
        body="提交工单",
        market_token="fixture-token",
    )
    assert result["reason"] == "invalid_customer_message"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "clarification,submit",
    [
        ("客户端信息页点击提交后报错，无法提交", True),
        ("客户端报错：not found", True),
        ("客户端无法取消订单，点击取消按钮报错", True),
        ("查询按钮点击报错，客户端没反应", True),
        ("查询工单按钮报错", True),
        ("请提交工单：取消按钮失效，查询按钮报错", True),
        ("旧问题已经解决，现在客户端保存报错", True),
        ("请提交工单，取消按钮点击后无法提交", True),
        ("客户端卡死", True),
        ("一直闪退", True),
        ("取消按钮失效", True),
        ("不用了，问题已经解决了", False),
        ("不要提交问题工单", False),
        ("取消建单，客户端报错已经恢复正常", False),
        ("取消提交工单：客户端报错", False),
        ("请提交工单，问题已经解决了", False),
        ("现在有多少客户？", False),
        ("查询目前失败的订单", False),
        ("查询提交工单失败的订单", False),
        ("查询客户端报错工单的处理进度", False),
        ("查询提交工单失败的客户端日志", False),
        ("提交工单：客户端报错已解决，不用处理", False),
        ("提交工单：客户端报错已解决，谢谢", False),
        ("请帮我取消这个工单：客户端报错", False),
    ],
)
async def test_issue_description_answers_pending_clarification(
    cs_db, monkeypatch, clarification, submit
):
    from app.application import client_product_issue_intake as intake

    calls = []
    readbacks = []

    async def receive(token, report, missing, **kwargs):
        calls.append((token, report))
        readbacks.append(kwargs["readback_only"])
        return {"state": "RECEIVED", "owner_ticket_no": "CS-clarification"}

    async def completion(*args, **kwargs):
        assert not submit, "issue clarification must continue the pending intake"
        return {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "action": "clarify",
                                "reply": "已了解您的当前要求。",
                                "confidence": 0.9,
                                "risk_level": "low",
                            }
                        )
                    }
                }
            ]
        }

    monkeypatch.setattr(intake, "receive_pending_report", receive)
    monkeypatch.setattr("app.infrastructure.llm.invoke.chat_completion_openai_format", completion)
    svc, _, cid = _conversation(cs_db)
    automation = EnterpriseCsAutomationService(cs_db)
    for text in ("提交工单", "提交工单", clarification):
        message = svc.send_message(cid, 7, text, origin="customer")["message"]
        result = await automation.handle_customer_message(
            conversation_id=cid,
            customer_user_id=7,
            message_id=message["id"],
            body=text,
            market_token="fixture-token",
        )
        expected = "issue_intake"
        if text == clarification and not submit:
            expected = "ticket_status" if text.endswith("工单的处理进度") else "clarify"
        assert result["action"] == expected
        assert result["message"] is not None
    assert calls == (
        [("fixture-token", clarification.removeprefix("请提交工单").removeprefix("："))]
        if submit
        else []
    )
    assert ("CS-clarification" in result["message"]["body"]) is submit
    if submit:
        replay = await automation.handle_customer_message(
            conversation_id=cid,
            customer_user_id=7,
            message_id=message["id"],
            body="untrusted caller text",
            market_token="fixture-token",
        )
        assert replay["message"] is None
        assert readbacks == [False, True]
    else:
        # A later bare request cannot recycle withdrawn/resolved/query text as
        # the missing fault description.
        message = svc.send_message(cid, 7, "提交工单", origin="customer")["message"]
        result = await automation.handle_customer_message(
            conversation_id=cid,
            customer_user_id=7,
            message_id=message["id"],
            body=message["body"],
            market_token="fixture-token",
        )
        assert result["action"] == "issue_intake"
        assert "请说明" in result["message"]["body"]
        assert not calls


@pytest.mark.asyncio
async def test_same_report_is_owner_scoped_and_rejects_other_customers_message(cs_db, monkeypatch):
    from app.application import client_product_issue_intake as intake

    cs_db.add(
        User(
            id=8,
            username="second-customer",
            password="!",
            is_active=True,
            tier="enterprise",
            market_user_id=502,
        )
    )
    cs_db.commit()
    svc, cs_id, cid = _conversation(cs_db)
    other_cid = svc.get_or_create_direct(8, cs_id)["id"]
    calls = []

    async def remote(token, path, **kwargs):
        calls.append((token, kwargs["payload"]))
        return {"success": True, "ticket_id": len(calls), "ticket_no": f"CS-{len(calls)}"}

    monkeypatch.setattr(intake, "custom_delivery_remote_json", remote)
    automation = EnterpriseCsAutomationService(cs_db)
    for user_id, conv in [(7, cid), (8, other_cid)]:
        msg = svc.send_message(conv, user_id, "请提交故障工单：Windows500卡死", origin="customer")[
            "message"
        ]
        await automation.handle_customer_message(
            conversation_id=conv,
            customer_user_id=user_id,
            message_id=msg["id"],
            body=msg["body"],
            market_token=f"fixture-owner-{user_id}",
        )
    assert calls[0][1]["source_ref"] != calls[1][1]["source_ref"]
    assert [call[0] for call in calls] == ["fixture-owner-7", "fixture-owner-8"]
    rejected = await automation.handle_customer_message(
        conversation_id=cid,
        customer_user_id=7,
        message_id=msg["id"],
        body="提交工单",
        market_token="fixture-owner-7",
    )
    assert rejected["reason"] == "invalid_customer_message"
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_recovery_from_im_log_uses_original_turn_and_replies_once(cs_db, monkeypatch):
    from datetime import timedelta

    from app.application import enterprise_cs_automation
    from app.fastapi_app import enterprise_cs_scheduler
    from app.utils.time import utc_now_naive

    svc, cs_id, cid = _conversation(cs_db)
    first = svc.send_message(cid, 7, "怎么选择适合自己的行业模块？", origin="customer")["message"]
    cs_db.get(ImMessage, first["id"]).created_at = utc_now_naive() - timedelta(minutes=1)
    cs_db.commit()
    engine = cs_db.get_bind()
    monkeypatch.setattr(enterprise_cs_automation, "get_host_engine", lambda: engine)
    monkeypatch.setattr(enterprise_cs_automation, "HostSessionLocal", sessionmaker(bind=engine))
    monkeypatch.setattr(enterprise_cs_scheduler, "HostSessionLocal", sessionmaker(bind=engine))

    attempts = 0

    async def provider(*_args, **_kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise TimeoutError
        return {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "action": "clarify",
                                "reply": "您目前处在安装还是行业初始化步骤？",
                                "confidence": 0.95,
                                "risk_level": "low",
                            }
                        )
                    }
                }
            ]
        }

    monkeypatch.setattr("app.infrastructure.llm.invoke.chat_completion_openai_format", provider)
    await enterprise_cs_scheduler.recover_enterprise_cs_messages()
    cs_db.expire_all()
    state = cs_db.get(ImCustomerServiceAutomationState, cid)
    assert (state.status, state.last_customer_message_id) == ("ai_retrying", 0)
    assert len(svc.list_messages(cid, cs_id)) == 1
    await enterprise_cs_scheduler.recover_enterprise_cs_messages()
    assert attempts == 1
    state.updated_at = utc_now_naive() - timedelta(minutes=1)
    cs_db.commit()
    await enterprise_cs_scheduler.recover_enterprise_cs_messages()
    await enterprise_cs_scheduler.recover_enterprise_cs_messages()
    cs_db.expire_all()
    assert attempts == 2
    assert [item["origin"] for item in svc.list_messages(cid, cs_id)] == ["customer", "ai"]
    assert state.last_customer_message_id == first["id"]


@pytest.mark.asyncio
async def test_deferred_ticket_waits_for_authenticated_session_without_advancing(
    cs_db, monkeypatch
):
    from app.application import client_product_issue_intake, enterprise_cs_automation
    from app.fastapi_app import enterprise_cs_scheduler

    svc, cs_id, cid = _conversation(cs_db)
    msg = svc.send_message(cid, 7, "请提交故障工单：Windows500卡死", origin="customer")["message"]
    engine = cs_db.get_bind()
    monkeypatch.setattr(enterprise_cs_automation, "get_host_engine", lambda: engine)
    monkeypatch.setattr(enterprise_cs_automation, "HostSessionLocal", sessionmaker(bind=engine))
    monkeypatch.setattr(enterprise_cs_scheduler, "HostSessionLocal", sessionmaker(bind=engine))
    calls = []

    async def receive(token, report, fields, **kwargs):
        calls.append((token, report, kwargs))
        return {"state": "RECEIVED", "owner_ticket_no": "010066"}

    monkeypatch.setattr(client_product_issue_intake, "receive_pending_report", receive)
    result = await enterprise_cs_automation.process_enterprise_cs_customer_message(
        cid, 7, msg["id"], "", defer_missing_credential=True
    )
    assert result["reason"] == "customer_session_required"
    cs_db.expire_all()
    state = cs_db.get(ImCustomerServiceAutomationState, cid)
    assert state.last_customer_message_id == 0
    assert state.status == "ai_waiting_session"
    await enterprise_cs_scheduler.recover_enterprise_cs_messages()
    assert calls == []
    result = await enterprise_cs_automation.process_enterprise_cs_customer_message(
        cid, 7, msg["id"], "", market_token="owner-token"
    )
    assert result["action"] == "issue_intake"
    assert len(calls) == 1 and calls[0][0] == "owner-token"
    assert "010066" in svc.list_messages(cid, cs_id)[-1]["body"]


@pytest.mark.asyncio
async def test_authenticated_ticket_follows_a_retrying_turn(cs_db, monkeypatch):
    from datetime import timedelta

    from app.application import client_product_issue_intake
    from app.application import enterprise_cs_automation as module
    from app.utils.time import utc_now_naive

    svc, _, cid = _conversation(cs_db)
    first = svc.send_message(cid, 7, "如何使用行业模块？", origin="customer")["message"]
    later = svc.send_message(cid, 7, "请提交故障工单：Windows500卡死", origin="customer")["message"]
    engine = cs_db.get_bind()
    monkeypatch.setattr(module, "get_host_engine", lambda: engine)
    monkeypatch.setattr(module, "HostSessionLocal", sessionmaker(bind=engine))
    attempts = 0

    async def provider(*_args, **_kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise TimeoutError
        return {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "action": "clarify",
                                "reply": "请描述使用步骤",
                                "confidence": 0.95,
                                "risk_level": "low",
                            }
                        )
                    }
                }
            ]
        }

    calls = []

    async def receive(token, report, fields, **kwargs):
        calls.append(token)
        return {"state": "RECEIVED", "owner_ticket_no": "010066"}

    monkeypatch.setattr("app.infrastructure.llm.invoke.chat_completion_openai_format", provider)
    monkeypatch.setattr(client_product_issue_intake, "receive_pending_report", receive)
    await module.process_enterprise_cs_customer_message(cid, 7, first["id"], "")
    deferred = await module.process_enterprise_cs_customer_message(
        cid, 7, later["id"], "", market_token="owner-token"
    )
    assert deferred["reason"] == "earlier_message_pending"
    cs_db.expire_all()
    state = cs_db.get(ImCustomerServiceAutomationState, cid)
    state.updated_at = utc_now_naive() - timedelta(minutes=1)
    cs_db.commit()
    await module.process_enterprise_cs_customer_message(
        cid, 7, first["id"], "", defer_missing_credential=True
    )
    waiting = await module.process_enterprise_cs_customer_message(
        cid, 7, later["id"], "", defer_missing_credential=True
    )
    assert waiting["reason"] == "customer_session_required"
    result = await module.process_enterprise_cs_customer_message(
        cid, 7, later["id"], "", market_token="owner-token"
    )
    assert result["action"] == "issue_intake"
    assert calls == ["owner-token"]


@pytest.mark.asyncio
async def test_ticket_intake_restart_reads_receipt_without_second_write(cs_db, monkeypatch):
    from app.application import client_product_issue_intake

    svc, cs_id, cid = _conversation(cs_db)
    message = svc.send_message(cid, 7, "请提交故障工单：Windows500卡死", origin="customer")[
        "message"
    ]
    calls = []

    async def intake(*_args, **kwargs):
        calls.append(kwargs["readback_only"])
        if len(calls) == 1:
            raise ConnectionError("worker interrupted after submitting upstream")
        return {"state": "RECEIVED", "owner_ticket_no": "010087"}

    monkeypatch.setattr(client_product_issue_intake, "receive_pending_report", intake)
    kwargs = {
        "conversation_id": cid,
        "customer_user_id": 7,
        "message_id": message["id"],
        "body": message["body"],
        "market_token": "fixture-token",
    }
    with pytest.raises(ConnectionError):
        await EnterpriseCsAutomationService(cs_db).handle_customer_message(**kwargs)
    assert cs_db.get(ImCustomerServiceAutomationState, cid).status == "ai_intake_pending"
    waiting = await EnterpriseCsAutomationService(cs_db).handle_customer_message(
        **{**kwargs, "market_token": "", "defer_missing_credential": True}
    )
    assert waiting["reason"] == "customer_session_required"
    assert cs_db.get(ImCustomerServiceAutomationState, cid).status == "ai_intake_waiting_session"
    result = await EnterpriseCsAutomationService(cs_db).handle_customer_message(**kwargs)
    assert calls == [False, True]
    assert result["action"] == "issue_intake"
    assert "010087" in svc.list_messages(cid, cs_id)[-1]["body"]


@pytest.mark.asyncio
async def test_capacity_rejects_excess_turns_before_database_checkout(monkeypatch):
    import asyncio
    from contextlib import contextmanager

    from app.application import enterprise_cs_automation as module

    class DummyDb:
        def get(self, *_args, **_kwargs):
            return None

        def scalar(self, *_args, **_kwargs):
            return None

    checked_out = []
    entered = asyncio.Event()
    release = asyncio.Event()

    @contextmanager
    def session(cid):
        checked_out.append(cid)
        yield DummyDb()

    async def handle(self, **_kwargs):
        if len(checked_out) == 8:
            entered.set()
        await release.wait()
        return {"handled": True}

    monkeypatch.setattr(module, "_turn_session", session)
    monkeypatch.setattr(EnterpriseCsAutomationService, "handle_customer_message", handle)
    tasks = [
        asyncio.create_task(module.process_enterprise_cs_customer_message(cid, cid, cid, "hello"))
        for cid in range(1, 9)
    ]
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        excess = await asyncio.wait_for(
            module.process_enterprise_cs_customer_message(9, 9, 9, "hello"), timeout=1
        )
        assert excess == {"handled": False, "reason": "busy"}
        assert checked_out == list(range(1, 9))
    finally:
        release.set()
        await asyncio.gather(*tasks)


@pytest.mark.asyncio
async def test_independent_conversations_do_not_share_customer_turn_lock(monkeypatch):
    import asyncio
    from contextlib import contextmanager

    from app.application import enterprise_cs_automation as module

    class DummyDb:
        def get(self, *_args, **_kwargs):
            return None

        def scalar(self, *_args, **_kwargs):
            return None

    @contextmanager
    def fake_session(_conversation_id):
        yield DummyDb()

    entered: set[int] = set()
    both_entered = asyncio.Event()
    release = asyncio.Event()

    async def fake_handle(self, *, conversation_id, **_kwargs):
        entered.add(conversation_id)
        if len(entered) == 2:
            both_entered.set()
        await release.wait()
        return {"handled": True}

    monkeypatch.setattr(module, "_turn_session", fake_session)
    monkeypatch.setattr(EnterpriseCsAutomationService, "handle_customer_message", fake_handle)
    # The original four-shard lock serialized conversations 1 and 5.
    tasks = [
        asyncio.create_task(module.process_enterprise_cs_customer_message(cid, 7, cid, "hello"))
        for cid in (1, 5)
    ]
    try:
        await asyncio.wait_for(both_entered.wait(), timeout=2)
    finally:
        release.set()
        await asyncio.gather(*tasks)
    assert entered == {1, 5}
    assert not module._turn_locks
    assert not module._turn_pending
    assert not module._customer_pending


@pytest.mark.asyncio
async def test_customer_turn_queue_is_bounded_and_released(monkeypatch):
    import asyncio
    from contextlib import contextmanager

    from app.application import enterprise_cs_automation as module

    class DummyDb:
        def get(self, *_args, **_kwargs):
            return None

        def scalar(self, *_args, **_kwargs):
            return None

    @contextmanager
    def fake_session(_conversation_id):
        yield DummyDb()

    entered = asyncio.Event()
    release = asyncio.Event()
    completed: set[int] = set()

    async def fake_handle(self, *, conversation_id, **_kwargs):
        completed.add(conversation_id)
        if len(completed) == module._MAX_CUSTOMER_PENDING:
            entered.set()
        await release.wait()
        return {"handled": True}

    monkeypatch.setattr(module, "_turn_session", fake_session)
    monkeypatch.setattr(EnterpriseCsAutomationService, "handle_customer_message", fake_handle)
    tasks = [
        asyncio.create_task(module.process_enterprise_cs_customer_message(cid, 7, cid, "hello"))
        for cid in range(100, 100 + module._MAX_CUSTOMER_PENDING)
    ]
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        blocked = await module.process_enterprise_cs_customer_message(200, 7, 200, "hello")
        assert blocked == {"handled": False, "reason": "busy"}
    finally:
        release.set()
        await asyncio.gather(*tasks)
    assert len(completed) == module._MAX_CUSTOMER_PENDING
    assert not module._turn_locks
    assert not module._turn_pending
    assert not module._customer_pending


@pytest.mark.asyncio
async def test_company_reply_and_receipt_followup(cs_db, monkeypatch):
    from unittest.mock import AsyncMock

    from app.application import client_product_issue_intake as intake
    from app.application import market_account

    monkeypatch.setenv("XCAGI_MARKET_INTERNAL_API_KEY", "test-bridge")
    ai = AsyncMock(
        return_value={
            "content": json.dumps(
                {
                    "action": "clarify",
                    "risk_level": "low",
                    "confidence": 0.94,
                    "reply": "是哪个页面？",
                }
            )
        }
    )
    monkeypatch.setattr(market_account, "_proxy_json", ai)
    svc, cs, cid = _conversation(cs_db)
    auto = EnterpriseCsAutomationService(cs_db)

    async def ask(text):
        row = svc.send_message(cid, 7, text, origin="customer")["message"]
        result = await auto.handle_customer_message(
            conversation_id=cid,
            customer_user_id=7,
            message_id=row["id"],
            body=text,
            market_token="demo",
        )
        return result["message"]["body"]

    assert await ask("我这个软件有问题，怎么办？") == "是哪个页面？"
    assert ai.await_args.args == ("POST", "/api/internal/cs-intake/enterprise-reply")
    assert ai.await_args.kwargs["sensitive"] and ai.await_args.kwargs["retries"] == 1
    num = "CI" + "ac" * 24
    ticket = {"ticket_no": num, "user_id": 501, "lifecycle_label": "处理中"}
    lookup = AsyncMock(return_value={"items": [ticket]})
    monkeypatch.setattr(intake, "custom_delivery_remote_json", lookup)
    svc.cs_reply(cid, f"已登记原始反馈，市场工单 {num}。处理范围待管理员核实。", origin="system")
    assert "处理中" in await ask("我的工单处理得怎么样了？")
    ticket["user_id"] = 999
    assert "未查到" in await ask("我刚才那个问题修好了吗？")
    svc.cs_reply(cid, "工单已受理，编号：010066。", origin="system")
    assert "完整工单编号" in await ask("我的工单处理得怎么样了？")
    assert lookup.await_count == 2
    ai.assert_awaited_once()
