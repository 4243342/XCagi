"""
测试 AI 数字管家 Butler API。

运行：
    cd MODstore_deploy
    pytest tests/test_agent_butler_api.py -v
"""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, create_autospec, patch

import pytest
from fastapi.testclient import TestClient

from tests.test_xiaoc_life_chat import life_database as life_database
from tests.test_xiaoc_life_chat import state as state

pytestmark = pytest.mark.usefixtures("life_database")

# ─── Fixtures ────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def isolated_release_train(tmp_path, monkeypatch):
    monkeypatch.setenv("MODSTORE_RELEASE_TRAIN_JSON", str(tmp_path / "release_train.json"))


@pytest.fixture(scope="module")
def app():
    """创建 FastAPI app 实例（跳过数据库迁移，仅注册路由）。"""
    from fastapi import FastAPI

    from modstore_server.agent_butler_api import router

    test_app = FastAPI()
    test_app.include_router(router)
    return test_app


@pytest.fixture(scope="module")
def client(app):
    return TestClient(app)


@pytest.fixture()
def mock_user():
    user = MagicMock()
    user.id = 42
    user.is_admin = False
    user.default_llm_json = json.dumps({"provider": "openai", "model": "gpt-4o-mini"})
    return user


@pytest.fixture()
def mock_db():
    db = MagicMock()
    db.query.return_value.filter.return_value.first.return_value = None
    db.add = MagicMock()
    db.commit = MagicMock()
    db.flush = MagicMock()
    return db


# ─── Helper ────────────────────────────────────────────────────────


def _auth_overrides(app, mock_user, mock_db):
    from modstore_server.api.deps import _get_current_user
    from modstore_server.infrastructure.db import get_db

    app.dependency_overrides[_get_current_user] = lambda: mock_user
    app.dependency_overrides[get_db] = lambda: mock_db
    return app


def test_analysis_route_requires_market_admin(app, client, mock_user, mock_db, monkeypatch):
    from modstore_server import agent_butler_api_merged as merged

    invoke = AsyncMock()
    monkeypatch.setattr(merged, "_butler_reply", invoke)
    _auth_overrides(app, mock_user, mock_db)
    try:
        response = client.post(
            "/api/agent/butler/chat/analysis",
            json={"messages": [{"role": "user", "content": "test"}]},
        )
        assert response.status_code == 403
        invoke.assert_not_awaited()
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stream,kind",
    [
        (stream, kind)
        for stream in (False, True)
        for kind in ("text", "empty", "length", "tool_calls")
    ]
    + [(False, "analysis")],
)
async def test_admin_chat_completion_preserves_l1_and_l2_paths(
    monkeypatch, mock_user, mock_db, state, stream, kind
):
    from fastapi import HTTPException, Request

    from modstore_server import agent_butler_api as butler
    from modstore_server import xiaoc_admin_context
    from modstore_server.infrastructure import http_clients

    mock_user.is_admin = True
    state["level"] = 2 if kind in {"tool_calls", "analysis"} else 1
    wallet = SimpleNamespace(release=AsyncMock(), settle=AsyncMock())
    monkeypatch.setattr(butler, "JavaWalletClient", lambda: wallet)
    monkeypatch.setattr(
        butler,
        "_resolve_butler_credentials",
        lambda *_: ("openai", "test-model", "test-key", "user_override", "https://test.invalid/v1"),
    )
    monkeypatch.setattr(xiaoc_admin_context, "admin_context_for_chat", AsyncMock(return_value=""))
    messages = [{"role": "user", "content": "打开套餐页面"}]
    monkeypatch.setattr(butler, "_build_messages", lambda *args, **kwargs: messages)
    monkeypatch.setattr(butler, "enforce_risk_limits", lambda *_: None)
    monkeypatch.setattr(butler, "_get_or_create_conversation", lambda *args: SimpleNamespace(id=81))
    saved, failed = MagicMock(), MagicMock()
    monkeypatch.setattr(butler, "save_success_log", saved)
    monkeypatch.setattr(butler, "save_failure_log", failed)
    text = "" if kind == "empty" else "实际模型答复"
    plain = AsyncMock(
        return_value={
            "ok": True,
            "content": text,
            "finish_reason": "length" if kind == "length" else "stop",
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }
    )
    monkeypatch.setattr(butler, "chat_dispatch", plain)
    native_stream = MagicMock(
        side_effect=AssertionError("admin SSE must use its checked sync result")
    )
    monkeypatch.setattr(butler, "chat_dispatch_stream", native_stream)
    tool_response = {
        "choices": [
            {
                "message": {
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call-1",
                            "function": {"name": "navigate", "arguments": '{"name":"plans"}'},
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }
    post = AsyncMock(return_value=SimpleNamespace(status_code=200, json=lambda: tool_response))
    monkeypatch.setattr(http_clients, "get_external_client", lambda: SimpleNamespace(post=post))
    request = Request({"type": "http", "headers": []})
    body = butler.ButlerChatDTO(messages=messages, conversation_id=81)
    invoke = butler.butler_chat_stream if stream else butler.butler_chat
    if kind == "analysis":
        from modstore_server.agent_butler_api_merged import butler_chat_analysis

        invoke = butler_chat_analysis

    if kind in {"empty", "length"}:
        with pytest.raises(HTTPException) as error:
            await invoke(request, body, db=mock_db, user=mock_user)
        assert error.value.status_code == 500
        assert "本轮未完成" in error.value.detail
        saved.assert_not_called()
        failed.assert_called_once()
        wallet.release.assert_awaited_once()
    else:
        response = await invoke(request, body, db=mock_db, user=mock_user)
        if stream:
            events = [
                json.loads(frame.removeprefix("data: ").strip())
                async for frame in response.body_iterator
            ]
            assert sum(event.get("done") is True for event in events) == 1
            assert not any("error" in event for event in events)
            result = {**events[-1], "text": "".join(event.get("text", "") for event in events)}
        else:
            result = response
        assert result["conversation_id"] == 81
        if kind == "tool_calls":
            assert result["text"] == ""
            assert result["tool_calls"] == [
                {"id": "call-1", "name": "navigate", "args": {"name": "plans"}}
            ]
        else:
            assert result["text"] == text and result["tool_calls"] == []
        saved.assert_called_once()
        failed.assert_not_called()
        wallet.release.assert_not_awaited()
    wallet.settle.assert_not_awaited()  # BYOK keeps this protocol check independent of wallet transport.
    native_stream.assert_not_called()
    if kind == "tool_calls":
        plain.assert_not_awaited()
        post.assert_awaited_once()
        assert post.await_args.kwargs["json"]["tools"]
    else:
        plain.assert_awaited_once()
        post.assert_not_awaited()


@pytest.mark.parametrize(
    "stream,failed,byok,reported_usage",
    [
        pytest.param(
            stream,
            failed,
            byok,
            True,
            id=f"{'stream' if stream else 'chat'}-{'release' if failed else 'settle'}-{'byok' if byok else 'platform'}",
        )
        for stream in (False, True)
        for failed in (False, True)
        for byok in (False, True)
    ]
    + [
        pytest.param(True, False, False, False, id="stream-estimated-full-text"),
        pytest.param(True, "interrupted", False, True, id="stream-interrupted"),
        pytest.param(True, "eof", False, True, id="stream-missing-finish"),
    ]
    + [
        pytest.param(stream, failure, False, True, id=f"{'stream' if stream else 'chat'}-{failure}")
        for stream in (False, True)
        for failure in ("empty", "whitespace", "length", "content_filter", "missing")
    ],
)
def test_butler_wallet_contract(
    monkeypatch, mock_user, mock_db, stream, failed, byok, reported_usage
):
    from fastapi import HTTPException, Request

    from modstore_server import agent_butler_api as butler
    from modstore_server.llm_billing_values import UsageMeter
    from modstore_server.llm_wallet_client import JavaWalletClient

    monkeypatch.setenv("PAYMENT_BACKEND", "java")
    wallet = JavaWalletClient()
    wallet._post = AsyncMock(return_value={"hold": {"hold_no": "test-hold", "amount": "0.05"}})
    monkeypatch.setattr(butler, "JavaWalletClient", lambda: wallet)
    monkeypatch.setattr(
        butler,
        "_resolve_butler_credentials",
        lambda *_: (
            "test",
            "model",
            "key",
            "user_override" if byok else "platform",
            "",
        ),
    )
    messages = [
        {"role": "system", "content": "private context"},
        {"role": "user", "content": "old question"},
        {"role": "assistant", "content": "old answer"},
        {"role": "user", "content": "controlled prompt"},
    ]
    monkeypatch.setattr(butler, "_build_messages", lambda *a, **kw: messages)
    monkeypatch.setattr(butler, "new_request_id", lambda: "test-request")
    monkeypatch.setattr(butler, "enforce_risk_limits", lambda *_: None)
    monkeypatch.setattr(butler, "estimate_preauthorization", lambda *_: Decimal("0.05"))
    charge_calculator = MagicMock(return_value=Decimal("0.02"))
    monkeypatch.setattr(butler, "calculate_charge", charge_calculator)
    expected_charge = 0.0 if byok else 0.02
    monkeypatch.setattr(butler, "_partition_butler_tool_calls", lambda *a, **kw: ([], ""))
    conversation = butler.ChatConversation(id=81, user_id=mock_user.id)
    mock_db.query.return_value.filter.return_value.first.return_value = conversation
    answer = "" if failed == "empty" else " \n " if failed == "whitespace" else "answer " * 8
    upstream = {"ok": True, "content": answer, "finish_reason": "stop"}
    if failed in ("length", "content_filter", "missing"):
        upstream["finish_reason"] = None if failed == "missing" else failed
    if reported_usage:
        upstream["usage"] = {
            "prompt_tokens": 2,
            "completion_tokens": 1,
            "total_tokens": 3,
        }
    incomplete = failed in ("length", "content_filter", "missing", "eof")
    invalid_reply = failed in ("empty", "whitespace") or incomplete
    error = RuntimeError(
        "模型回复未完整结束，本轮未完成"
        if incomplete
        else "模型未返回有效正文，本轮未完成" if invalid_reply else "controlled upstream failure"
    )
    monkeypatch.setattr(
        butler,
        "chat_dispatch",
        (
            AsyncMock(side_effect=error)
            if failed and not invalid_reply
            else AsyncMock(return_value=upstream)
        ),
    )

    async def chunks(
        provider,
        *,
        api_key,
        base_url,
        model,
        messages,
        max_tokens=None,
        tools=None,
        tool_choice=None,
    ):
        yield {"type": "delta", "delta": answer[:10]}
        yield {"type": "delta", "delta": answer[10:]}
        if upstream.get("usage"):
            yield {"type": "usage", "usage": upstream["usage"]}
        if failed == "interrupted":
            raise error
        if incomplete and failed != "eof":
            yield {"type": "finish", "finish_reason": upstream["finish_reason"]}
        elif failed and not invalid_reply:
            yield {"type": "error", "error": str(error)}
        elif failed != "eof":
            yield {"type": "finish", "finish_reason": "stop"}

    stream_dispatch = create_autospec(butler.chat_dispatch_stream, side_effect=chunks)
    monkeypatch.setattr(butler, "chat_dispatch_stream", stream_dispatch)
    request = Request({"type": "http", "headers": [(b"authorization", b"Bearer test-only")]})
    body = butler.ButlerChatDTO(messages=messages, conversation_id=81, max_tokens=16)

    async def invoke():
        if stream:
            response = await butler.butler_chat_stream(request, body, db=mock_db, user=mock_user)
            events = [
                json.loads(chunk.removeprefix("data: ").strip())
                async for chunk in response.body_iterator
            ]
            assert events[-1]["done"] is True
            assert sum(event.get("done") is True for event in events) == 1
            assert "".join(event.get("text", "") for event in events) == answer
            if failed:
                assert events[-1]["error"] == str(error)
                assert "conversation_id" not in events[-1]
                assert "charge_amount" not in events[-1]
            else:
                assert events[-1]["conversation_id"] == 81
                assert events[-1]["charge_amount"] == expected_charge
        elif failed:
            with pytest.raises(HTTPException) as caught:
                await butler.butler_chat(request, body, db=mock_db, user=mock_user)
            assert caught.value.status_code == 500
            assert str(error) in caught.value.detail
        else:
            result = await butler.butler_chat(request, body, db=mock_db, user=mock_user)
            assert result["conversation_id"] == 81
            assert result["charge_amount"] == expected_charge
            assert result["billed"] is (not byok)

    asyncio.run(invoke())
    if stream:
        stream_dispatch.assert_called_once_with(
            "test",
            api_key="key",
            base_url="",
            model="model",
            messages=messages,
            max_tokens=16,
        )
    else:
        stream_dispatch.assert_not_called()
    if byok:
        wallet._post.assert_not_awaited()
    else:
        assert wallet._post.await_count == 2
        preauth, final = [call.args for call in wallet._post.await_args_list]
        assert preauth == (
            "/api/wallet/ai/preauthorize",
            "Bearer test-only",
            {
                "amount": "0.05",
                "provider": "test",
                "model": "model",
                "request_id": "test-request",
                "idempotency_key": "test-request:preauth",
            },
        )
        assert final == (
            f"/api/wallet/ai/{'release' if failed else 'settle'}",
            "Bearer test-only",
            {
                "hold_no": "test-hold",
                **({"reason": str(error)} if failed else {"actual_amount": "0.02"}),
                "idempotency_key": f"test-request:{'release' if failed else 'settle'}",
            },
        )
    rows = [call.args[0] for call in mock_db.add.call_args_list]
    assert not any(isinstance(row, butler.ChatConversation) for row in rows)
    assistants = [
        row for row in rows if isinstance(row, butler.ChatMessage) and row.role == "assistant"
    ]
    assert len(assistants) == (0 if failed else 1)
    if assistants:
        assert assistants[0].content == answer
        assert assistants[0].conversation_id == 81
        assert assistants[0].charge_amount == expected_charge
    new_messages = [row for row in rows if isinstance(row, butler.ChatMessage)]
    assert [(row.role, row.content) for row in new_messages] == (
        [] if failed else [("user", "controlled prompt"), ("assistant", answer)]
    )
    assert all(row.conversation_id == 81 and row.user_id == mock_user.id for row in new_messages)
    logs = [row for row in rows if isinstance(row, butler.LlmCallLog)]
    assert len(logs) == 1
    assert logs[0].hold_no == ("byok-test-request" if byok else "test-hold")
    assert logs[0].status == ("failed" if failed else "success")
    if failed:
        charge_calculator.assert_not_called()
    else:
        expected_usage = (
            UsageMeter(2, 1, 3, estimated=False)
            if reported_usage
            else UsageMeter(16, 15, 31, estimated=True)
        )
        if byok:
            charge_calculator.assert_not_called()
        else:
            charge_calculator.assert_called_once_with(mock_db, "test", "model", expected_usage)
            assert isinstance(charge_calculator.call_args.args[-1], UsageMeter)
        assert json.loads(assistants[0].usage_json) == expected_usage.__dict__
        assert (
            logs[0].prompt_tokens,
            logs[0].completion_tokens,
            logs[0].total_tokens,
            logs[0].estimated,
        ) == (
            expected_usage.prompt_tokens,
            expected_usage.completion_tokens,
            expected_usage.total_tokens,
            expected_usage.estimated,
        )
        assert logs[0].charge_amount == expected_charge
    mock_db.commit.assert_called_once()


# ─── Tests: /actions ──────────────────────────────────────────────


class TestButlerActions:
    def test_record_action_ok(self, app, mock_user, mock_db):
        _auth_overrides(app, mock_user, mock_db)
        client = TestClient(app)
        resp = client.post(
            "/api/agent/butler/actions",
            json={
                "action": "navigate",
                "route": "/plans",
                "risk": "low",
                "status": "success",
            },
        )
        assert resp.status_code == 200
        assert resp.json().get("ok") is True

    def test_record_action_creates_db_entry(self, app, mock_user, mock_db):
        _auth_overrides(app, mock_user, mock_db)
        client = TestClient(app)
        client.post(
            "/api/agent/butler/actions",
            json={
                "action": "click",
                "route": "/wallet",
                "risk": "medium",
                "status": "success",
            },
        )
        # ButlerAction 应被添加
        mock_db.add.assert_called()
        mock_db.commit.assert_called()


# ─── Tests: /skills ───────────────────────────────────────────────


class TestButlerSkills:
    @pytest.mark.parametrize("raw", [None, "", "{}"])
    def test_empty_skill_policy_preserves_default(self, raw):
        from modstore_server.butler_skill_policy import _policy
        from modstore_server.models import ESkillVersion

        assert _policy(ESkillVersion(trigger_policy_json=raw)) == {}

    @pytest.mark.parametrize("raw", [False, 0, b"{}", "[]", "{", '{"butler_enabled": "false"}'])
    def test_invalid_skill_policy_cannot_default_to_enabled(self, raw):
        from modstore_server.butler_skill_policy import _policy
        from modstore_server.models import ESkillVersion

        with pytest.raises(ValueError):
            _policy(ESkillVersion(trigger_policy_json=raw))

    def test_list_skills_empty(self, app, mock_user, mock_db):
        _auth_overrides(app, mock_user, mock_db)
        client = TestClient(app)

        query = mock_db.query.return_value.join.return_value.filter.return_value.filter.return_value
        query.all.return_value = []
        resp = client.get("/api/agent/butler/skills")
        assert resp.status_code == 200
        assert resp.json() == {"items": []}
        query.all.side_effect = ValueError("invalid policy")
        assert client.get("/api/agent/butler/skills").status_code == 503

    def test_update_skill_requires_admin(self, app, mock_user, mock_db):
        mock_user.is_admin = False
        _auth_overrides(app, mock_user, mock_db)
        client = TestClient(app)
        resp = client.patch("/api/agent/butler/skills/1", json={"is_active": True})
        assert resp.status_code == 403

    def test_skill_toggle_survives_version_change(self, mock_user, life_database):
        from fastapi import FastAPI

        from modstore_server import agent_butler_api, eskill_api
        from modstore_server.models import ESkill, ESkillRun, ESkillVersion, User

        app = FastAPI()
        app.include_router(agent_butler_api.router)
        app.include_router(eskill_api.router)
        client = TestClient(app)
        url = "/api/agent/butler/skills"
        with life_database() as db:
            # Match the host's SQLite foreign-key enforcement regardless of import order.
            db.connection().exec_driver_sql("PRAGMA foreign_keys=ON")
            for model in (User, ESkill, ESkillVersion, ESkillRun):
                model.__table__.create(db.connection())
            db.add_all(
                User(id=owner, username=f"skill-owner-{owner}", password_hash="!")
                for owner in (42, 43)
            )
            db.commit()
            _auth_overrides(app, mock_user, db)
            for owner, domain in [(42, "butler"), (43, "butler"), (42, "other")]:
                mock_user.id = owner
                resp = client.post(
                    "/api/eskills",
                    json={"name": domain, "domain": domain, "trigger_policy": {"keep": 7}},
                )
                assert resp.status_code == 200
            assert [s["id"] for s in client.get(url).json()["items"]] == [1]
            mock_user.is_admin = True
            assert {s["id"]: s["can_execute"] for s in client.get(url).json()["items"]} == {
                1: True,
                2: False,
            }
            assert client.patch(url + "/3", json={"is_active": False}).status_code == 404
            assert client.patch(url + "/1", json={"is_active": False}).json() == {
                "ok": True,
                "id": 1,
                "is_active": False,
            }

        with life_database() as db:
            _auth_overrides(app, mock_user, db)
            mock_user.is_admin = False
            db.add(
                ESkillVersion(
                    eskill_id=1,
                    version=2,
                    static_logic_json=json.dumps(
                        {
                            "type": "template_transform",
                            "template": "${topic}",
                            "required_fields": ["topic"],
                        }
                    ),
                )
            )
            db.get(ESkill, 1).active_version = 2
            db.commit()
            assert client.get(url).json()["items"][0]["is_active"] is False
            body = {"input_data": {"topic": "周报"}, "trigger_policy": {"butler_enabled": True}}
            run = "/api/eskills/1/run"
            assert client.post(run, json=body).status_code == 409
            assert db.query(ESkillRun).count() == 0
            mock_user.is_admin = True
            assert client.patch(url + "/1", json={"is_active": True}).status_code == 200
            assert json.loads(db.get(ESkillVersion, 1).trigger_policy_json)["keep"] == 7
            assert client.post("/api/eskills/2/run", json=body).status_code == 404
            result = client.post(run, json=body).json()
            assert result["stage"] == "static"
            assert result["output"]["eskill_result"] == "周报"


# ─── Tests: /all-hands-report/sessions ─────────────────────────────


class TestAllHandsReportSession:
    def test_start_all_hands_session_requires_admin(self, app, mock_user, mock_db):
        mock_user.is_admin = False
        _auth_overrides(app, mock_user, mock_db)
        client = TestClient(app)
        resp = client.post("/api/agent/butler/all-hands-report/sessions", json={})
        assert resp.status_code == 403

    def test_start_all_hands_session_ok_for_admin(self, app, mock_user, mock_db):
        mock_user.is_admin = True
        _auth_overrides(app, mock_user, mock_db)
        client = TestClient(app)
        with patch(
            "modstore_server.agent_butler_api._run_all_hands_report_session",
            new=AsyncMock(return_value=None),
        ):
            resp = client.post(
                "/api/agent/butler/all-hands-report/sessions",
                json={"with_research": False, "max_employees": 2, "concurrency": 1},
            )
        assert resp.status_code == 200
        data = resp.json()
        assert isinstance(data.get("session_id"), str) and len(data["session_id"]) >= 16
        assert data.get("status") == "running"

    def test_run_all_hands_report_session_includes_meeting_minutes_email(self, monkeypatch):
        """后台会话结束时 artifact 含 meeting_minutes，并按早报收件人列表发信。"""
        monkeypatch.setenv("MODSTORE_DAILY_DIGEST_EMAIL", "boss@example.com,other@example.com")

        from modstore_server import agent_butler_api as ab
        from modstore_server.workbench_api import _SESSION_LOCK, WORKBENCH_SESSIONS

        sid = "0123456789abcdef01234567"

        fake_report = {
            "ok": True,
            "employees": [
                {
                    "employee_id": "p1",
                    "name": "A",
                    "status": "ok",
                    "report_markdown": "汇报摘要",
                },
            ],
            "summary": {
                "total": 1,
                "ok": 1,
                "error": 0,
                "bench_provider": "openai",
                "bench_model": "gpt-4o-mini",
                "user_question": "",
            },
            "synthesized_answer": None,
        }

        async def fake_build(**kwargs):
            return fake_report

        async def fake_minutes(*, report, user_id):
            return {
                "text": (
                    "会议摘要\n一、会议主题：单元测试\n二、会议主要内容：测\n"
                    "三、现存问题\n- 无\n四、后续工作计划\n- 无\n五、其他说明：无"
                ),
                "generated_at": "2026-01-01T00:00:00Z",
                "model": "openai/gpt-4o-mini",
                "error": "",
            }

        sent: list[str] = []

        def fake_send_html(to_email, subject, html_body):
            sent.append(to_email)
            assert "员工大会会议摘要" in subject or "会议摘要" in subject
            return {"delivered": True, "mode": "debug"}

        monkeypatch.setattr("modstore_server.all_hands_report.build_all_hands_report", fake_build)
        monkeypatch.setattr(
            "modstore_server.all_hands_report.synthesize_meeting_minutes", fake_minutes
        )
        monkeypatch.setattr("modstore_server.email_service.send_simple_html_email", fake_send_html)

        steps = ab._all_hands_session_steps(with_synthesize=False)

        async def exercise():
            async with _SESSION_LOCK:
                WORKBENCH_SESSIONS[sid] = {
                    "id": sid,
                    "user_id": 1,
                    "intent": "butler_all_hands_report",
                    "status": "running",
                    "steps": [dict(s) for s in steps],
                    "planning_record": {"progress": {}},
                    "artifact": None,
                    "error": None,
                    "validate_warnings": None,
                    "sandbox_report": None,
                    "script_result": None,
                }
            await ab._run_all_hands_report_session(
                sid,
                user_id=1,
                payload={"max_employees": 8, "concurrency": 2, "with_research": True},
            )
            async with _SESSION_LOCK:
                sess = WORKBENCH_SESSIONS.get(sid)
                assert sess is not None
                assert sess["status"] == "done"
                art = sess.get("artifact") or {}
                assert "会议摘要" in (art.get("meeting_minutes") or {}).get("text", "")
                mme = art.get("meeting_minutes_email") or {}
                assert mme.get("any_delivered") is True
                assert mme.get("recipients_count") == 2
                assert len(sent) == 2
                assert set(sent) == {"boss@example.com", "other@example.com"}
                WORKBENCH_SESSIONS.pop(sid, None)

        asyncio.run(exercise())


# ─── Tests: system prompt 注入 ─────────────────────────────────────


class TestButlerSystemPrompt:
    def test_butler_system_prompt_content(self):
        from modstore_server.agent_butler_api import BUTLER_SYSTEM_PROMPT

        assert "数字管家" in BUTLER_SYSTEM_PROMPT
        assert "低风险" in BUTLER_SYSTEM_PROMPT
        assert "高风险" in BUTLER_SYSTEM_PROMPT

    def test_butler_tools_has_navigate(self):
        from modstore_server.agent_butler_api import BUTLER_TOOLS

        tool_names = [t["function"]["name"] for t in BUTLER_TOOLS]
        assert "navigate" in tool_names
        assert "click" in tool_names
        assert "fill" in tool_names
        assert "read" in tool_names

    @pytest.mark.asyncio
    async def test_admin_readonly_tools_merged_only_for_admin(self):
        from types import SimpleNamespace

        from modstore_server.agent_butler_api import ADMIN_READONLY_TOOL_NAMES
        from modstore_server.agent_butler_api_merged import _butler_tools_with_capabilities

        admin = SimpleNamespace(is_admin=True)
        user = SimpleNamespace(is_admin=False)
        admin_names = {t["function"]["name"] for t in await _butler_tools_with_capabilities(admin)}
        user_names = {t["function"]["name"] for t in await _butler_tools_with_capabilities(user)}
        assert ADMIN_READONLY_TOOL_NAMES.issubset(admin_names)
        assert not (ADMIN_READONLY_TOOL_NAMES & user_names)

    def test_execute_readonly_rejects_non_admin(self):
        from types import SimpleNamespace
        from unittest.mock import MagicMock

        from modstore_server.agent_butler_api import _execute_admin_readonly_tool

        user = SimpleNamespace(id=1, is_admin=False)
        out = _execute_admin_readonly_tool("get_my_account_snapshot", {}, user=user, db=MagicMock())
        assert "仅管理员" in out

    @pytest.mark.asyncio
    async def test_execute_ops_update_brief_and_self_tickets(self):
        from types import SimpleNamespace
        from unittest.mock import MagicMock, patch

        from modstore_server.agent_butler_api import (
            _execute_admin_readonly_tool,
        )

        admin = SimpleNamespace(
            id=42,
            username="boss",
            email="boss@x.com",
            is_admin=True,
            is_enterprise=False,
        )
        digest = SimpleNamespace(
            id=1,
            day="2026-07-21",
            subject="日更标题",
            body_text="今日更新了运维推送",
            meeting_minutes_html="",
            recipients_json="[]",
            delivery_json="[]",
            delivered=True,
            source="test",
            created_at=None,
            vibe_prep_meta_json="",
            vibe_prep_line_dispatch_json="",
            vibe_line_execute_json="",
            vibe_prep_updates_md="",
            vibe_prep_patches_md="",
            vibe_prep_pw_md="",
            vibe_prep_ps_md="",
            vibe_prep_app_md="",
            vibe_prep_sr_md="",
        )
        ticket = SimpleNamespace(
            id=9,
            session_id=1,
            ticket_no="T-1",
            assigned_admin_id=None,
            title="本人工单",
            intent="general",
            subject_type="",
            subject_id="",
            status="open",
            priority="normal",
            evidence_json="{}",
            summary="",
            decision_status="",
            automation_level="",
            user_id=42,
            created_at=None,
            updated_at=None,
            closed_at=None,
        )

        db = MagicMock()

        def _query(model):
            q = MagicMock()
            name = getattr(model, "__name__", str(model))
            if "DailyDigest" in name:
                q.order_by.return_value.limit.return_value.all.return_value = [digest]
            elif "Ticket" in name:
                # ensure filter chained and forced to self
                q.filter.return_value.order_by.return_value.limit.return_value.all.return_value = [
                    ticket
                ]
            else:
                q.filter.return_value.order_by.return_value.first.return_value = None
                q.filter.return_value.order_by.return_value.limit.return_value.all.return_value = []
            return q

        db.query.side_effect = _query

        with patch(
            "modstore_server.release_train.snapshot_public",
            return_value={
                "current": "1.0.0.0",
                "product_version": "1.0.0.0",
                "day_index": 1,
            },
        ):
            brief = _execute_admin_readonly_tool(
                "get_ops_update_brief", {"limit": 2}, user=admin, db=db
            )
        assert "运维更新" in brief
        assert "日更标题" in brief or "2026-07-21" in brief
        assert "1.0.0.0" in brief

        tickets = _execute_admin_readonly_tool("get_my_tickets", {"limit": 5}, user=admin, db=db)
        assert "T-1" in tickets
        assert "本人工单" in tickets

        from modstore_server.agent_butler_api_merged import _partition_with_capabilities

        page, readonly = await _partition_with_capabilities(
            [
                {"name": "navigate", "args": {"route": "/wallet"}},
                {"name": "get_ops_update_brief", "args": {}},
            ],
            user=admin,
            db=db,
        )
        assert len(page) == 1 and page[0]["name"] == "navigate"
        assert "运维更新" in readonly

    def test_build_messages_injects_system(self):
        from modstore_server.agent_butler_api import (
            ButlerChatDTO,
            ButlerMessageDTO,
            _build_messages,
        )

        body = ButlerChatDTO(
            messages=[ButlerMessageDTO(role="user", content="你好")],
            page_context="当前页面: 首页",
        )
        msgs = _build_messages(body, body.page_context)
        assert msgs[0]["role"] == "system"
        assert "数字管家" in msgs[0]["content"]
        assert "当前页面: 首页" in msgs[0]["content"]
        assert any(m["role"] == "user" for m in msgs)


# ─── Tests: intake draft validation ───────────────────────────────


class TestIntakeDraftValidation:
    def test_validate_accepts_known_enums(self):
        from modstore_server.agent_butler_api import _validate_intake_draft

        draft = _validate_intake_draft(
            {
                "userRole": "业务或销售",
                "primaryGoal": "重复录入太累",
                "directions": ["少做表格单据", "invalid-dir", "上AI助手"],
                "timeline": "1 个月内",
                "needIntegration": "yes",
                "roleSummary": "跟单录入",
                "email": "not-an-email-but-kept-as-text",
            }
        )
        assert draft["userRole"] == "业务或销售"
        assert draft["primaryGoal"] == "重复录入太累"
        assert draft["directions"] == ["少做表格单据", "上AI助手"]
        assert draft["timeline"] == "1 个月内"
        assert draft["needIntegration"] == "yes"
        assert "invalid-dir" not in draft.get("directions", [])

    def test_validate_rejects_bad_enums(self):
        from modstore_server.agent_butler_api import _validate_intake_draft

        draft = _validate_intake_draft(
            {"userRole": "黑客", "primaryGoal": "随便写", "needIntegration": "maybe"}
        )
        assert "userRole" not in draft
        assert "primaryGoal" not in draft
        assert "needIntegration" not in draft


# ─── Tests: _safe_json ────────────────────────────────────────────


class TestSafeJson:
    def test_string_input(self):
        from modstore_server.agent_butler_api import _safe_json

        result = _safe_json('{"key": "val"}')
        assert result == {"key": "val"}

    def test_dict_input(self):
        from modstore_server.agent_butler_api import _safe_json

        result = _safe_json({"key": "val"})
        assert result == {"key": "val"}

    def test_invalid_json(self):
        from modstore_server.agent_butler_api import _safe_json

        result = _safe_json("invalid json {")
        assert result == {}


@pytest.mark.parametrize("page", ["home", "solutions"])
def test_public_reception_quotes_active_software_catalog_without_model(client, monkeypatch, page):
    from modstore_server import account_license_plans as catalog
    from modstore_server import agent_butler_api as butler

    monkeypatch.setattr(butler, "_corp_chat_rate_allow", lambda *_: None)
    monkeypatch.setattr(
        butler, "_resolve_corp_credentials", lambda *_: pytest.fail("catalog needs no model")
    )
    monkeypatch.setattr(
        catalog,
        "account_license_plan",
        lambda plan_id: {"id": plan_id, "amount_cents": 275000},
    )
    monkeypatch.setattr(
        catalog,
        "public_commercial_terms",
        lambda: {
            "customization_from_cents": 88500,
            "ai_billing": "usage",
        },
    )
    response = client.post(
        "/api/agent/butler/corp-chat",
        json={
            "page_id": page,
            "messages": [{"role": "user", "content": "请问 XCAGI 多少钱？"}],
        },
    )
    assert response.status_code == 200
    text = response.json()["content"]
    assert "2,750 元" in text and "885 元起" in text and "按实际用量" in text
    assert f"/market/account-plans?plan={catalog.STANDARD_PLAN_ID}&source=official-site" in text
    assert "/download" not in text


@pytest.mark.parametrize(
    ("question", "link"),
    [
        ("了解 AI 员工", "/services.html"),
        ("售后与技术支持", "/market/customer-service"),
    ],
)
def test_reception_quick_actions_remain_available_without_inference(
    client, monkeypatch, question, link
):
    from modstore_server import agent_butler_api as butler

    monkeypatch.setattr(butler, "_corp_chat_rate_allow", lambda *_: None)
    monkeypatch.setattr(
        butler,
        "_resolve_corp_credentials",
        lambda *_: pytest.fail("explicit site actions need no model"),
    )
    response = client.post(
        "/api/agent/butler/corp-chat",
        json={
            "page_id": "home",
            "messages": [{"role": "user", "content": question}],
        },
    )
    assert response.status_code == 200
    assert link in response.json()["content"]


def test_public_reception_keeps_business_question_intact(client, monkeypatch):
    from modstore_server import agent_butler_api as butler
    from modstore_server.xiaoc_cs_ssot import xiaoc_system_prompt

    monkeypatch.setattr(butler, "_corp_chat_rate_allow", lambda *_: None)
    monkeypatch.setattr(
        butler, "_resolve_corp_credentials", lambda *_: ("example", "test", "", None)
    )
    question = "每天替客户用 Excel 对账两小时。XCAGI 多少钱，还能核对差额吗？"
    captured = AsyncMock(
        return_value={
            "ok": True,
            "content": "您平时用哪两张表核对差额？",
            "finish_reason": "stop",
        }
    )
    monkeypatch.setattr(butler, "chat_dispatch", captured)
    with patch(
        "modstore_server.xiaoc_cs_ssot.knowledge_block_for_query", return_value="公开对账资料"
    ):
        response = client.post(
            "/api/agent/butler/corp-chat",
            json={
                "page_id": "home",
                "messages": [{"role": "user", "content": question}],
            },
        )
    assert response.status_code == 200
    messages = captured.await_args.kwargs["messages"]
    assert "官网 AI 接待员小C" in messages[0]["content"]
    assert "公开对账资料" in messages[0]["content"] and "3,000" in messages[0]["content"]
    assert messages[-1] == {"role": "user", "content": question}
    assert "别暴露身份" not in xiaoc_system_prompt(mode="corp")


@pytest.mark.parametrize(
    "raw",
    [
        {"ok": False, "content": "", "reasoning_trace": "private"},
        {"ok": True, "content": "We need answer based public...", "finish_reason": "stop"},
        {"ok": True, "content": "<think>private</think>您好", "finish_reason": "stop"},
        {"ok": True, "content": "private", "reasoning_trace": "private", "finish_reason": "stop"},
        {"ok": True, "content": "不完整", "finish_reason": "length"},
        {"ok": False, "content": "", "finish_reason": "MAX_TOKENS", "reasoning_trace": "private"},
        {"ok": True, "content": "没有终止标记"},
        {"ok": True, "content": "介绍如下\n```python\nprint(1)", "finish_reason": "stop"},
        {"ok": True, "content": "您好\nAnalysis: private", "finish_reason": "stop"},
    ],
)
def test_public_consultation_rejects_draft_or_partial(client, monkeypatch, raw):
    from modstore_server import agent_butler_api as butler

    monkeypatch.setattr(butler, "_corp_chat_rate_allow", lambda *_: None)
    monkeypatch.setattr(
        butler, "_resolve_corp_credentials", lambda *_: ("example", "test", "", None)
    )
    captured = AsyncMock(return_value=raw)
    monkeypatch.setattr(butler, "chat_dispatch", captured)
    with patch("modstore_server.xiaoc_cs_ssot.knowledge_block_for_query", return_value=""):
        response = client.post(
            "/api/agent/butler/corp-chat",
            json={
                "page_id": "home",
                "messages": [{"role": "user", "content": "如何部署？"}],
            },
        )
    assert response.status_code == 503
    assert "完整答复" in response.json()["detail"]
    assert "private" not in response.text and "We need" not in response.text
    assert all(
        call.kwargs["forbid_reasoning_fallback"] is True for call in captured.await_args_list
    )
    incomplete = str(raw.get("finish_reason") or "").lower() in {"length", "max_tokens"}
    assert captured.await_count == (2 if incomplete else 1)


def test_public_consultation_retries_truncated_and_discards_trace(client, monkeypatch):
    from modstore_server import agent_butler_api as butler

    monkeypatch.setattr(butler, "_corp_chat_rate_allow", lambda *_: None)
    monkeypatch.setattr(
        butler, "_resolve_corp_credentials", lambda *_: ("example", "test", "", None)
    )
    captured = AsyncMock(
        side_effect=[
            {"ok": False, "content": "", "reasoning_trace": "private", "finish_reason": "length"},
            {
                "ok": True,
                "content": "完整中文答复",
                "reasoning_trace": "private",
                "finish_reason": "stop",
            },
        ]
    )
    monkeypatch.setattr(butler, "chat_dispatch", captured)
    with patch("modstore_server.xiaoc_cs_ssot.knowledge_block_for_query", return_value=""):
        response = client.post(
            "/api/agent/butler/corp-chat",
            json={
                "page_id": "home",
                "messages": [
                    {"role": "assistant", "content": "We need answer based public..."},
                    {"role": "user", "content": "如何部署？"},
                ],
            },
        )
    assert response.status_code == 200
    assert response.json() == {
        "success": True,
        "content": "完整中文答复",
        "message": "完整中文答复",
    }
    assert [c.kwargs["max_tokens"] for c in captured.await_args_list] == [2048, 4096]
    assert all("We need" not in str(c.kwargs["messages"]) for c in captured.await_args_list)


def test_advisor_compound_commercial_question_preserves_catalog_and_question(client, monkeypatch):
    from modstore_server import agent_butler_api as butler

    monkeypatch.setattr(butler, "_corp_chat_rate_allow", lambda *_: None)
    monkeypatch.setattr(
        butler, "_resolve_corp_credentials", lambda *_: ("example", "test", "", None)
    )
    captured = AsyncMock(return_value={"ok": True, "content": "完整答复", "finish_reason": "stop"})
    monkeypatch.setattr(butler, "chat_dispatch", captured)
    question = "999定制和3000买断收费边界？能试跑、看无剪辑演示吗？售后保障是什么？"
    with (
        patch("modstore_server.xiaoc_cs_ssot.knowledge_block_for_query", return_value=""),
        patch("modstore_server.solution_advisor_catalog.advisor_catalog_items", return_value=[]),
    ):
        response = client.post(
            "/api/agent/butler/corp-chat",
            json={
                "page_id": "solutions",
                "messages": [{"role": "user", "content": question}],
            },
        )
    assert response.status_code == 200
    messages = captured.await_args.kwargs["messages"]
    assert messages[-1]["content"] == question
    assert "999 元起" in messages[0]["content"] and "3,000 元" in messages[0]["content"]
    assert "30 天全功能体验 99 元" in messages[0]["content"]
    assert "无剪辑演示" in messages[0]["content"] and "待确认" in messages[0]["content"]
    assert "999 元起" in response.json()["content"] and "3,000 元" in response.json()["content"]


def test_public_consultation_rejects_conflicting_software_quote(client, monkeypatch):
    from modstore_server import agent_butler_api as butler

    monkeypatch.setattr(butler, "_corp_chat_rate_allow", lambda *_: None)
    monkeypatch.setattr(
        butler, "_resolve_corp_credentials", lambda *_: ("example", "test", "", None)
    )
    captured = AsyncMock(
        return_value={
            "ok": True,
            "content": "买断价格为 9800 元。",
            "finish_reason": "stop",
        }
    )
    monkeypatch.setattr(butler, "chat_dispatch", captured)
    with patch("modstore_server.xiaoc_cs_ssot.knowledge_block_for_query", return_value=""):
        response = client.post(
            "/api/agent/butler/corp-chat",
            json={
                "page_id": "home",
                "messages": [{"role": "user", "content": "买断多少钱，如何部署？"}],
            },
        )
    assert response.status_code == 503
    assert "9800" not in response.text


def test_public_consultation_does_not_elevate_client_page_context(client, monkeypatch):
    from modstore_server import agent_butler_api as butler

    monkeypatch.setattr(butler, "_corp_chat_rate_allow", lambda *_: None)
    monkeypatch.setattr(
        butler, "_resolve_corp_credentials", lambda *_: ("example", "test", "", None)
    )
    captured = AsyncMock(return_value={"ok": True, "content": "完整答复", "finish_reason": "stop"})
    monkeypatch.setattr(butler, "chat_dispatch", captured)
    with patch("modstore_server.xiaoc_cs_ssot.knowledge_block_for_query", return_value=""):
        response = client.post(
            "/api/agent/butler/corp-chat",
            json={
                "page_id": "home",
                "page_context": "UNTRUSTED_PAGE_CONTEXT",
                "messages": [{"role": "user", "content": "如何部署？"}],
            },
        )
    assert response.status_code == 200
    assert "UNTRUSTED_PAGE_CONTEXT" not in str(captured.await_args.kwargs["messages"])


@pytest.mark.parametrize(
    ("messages", "status"),
    [
        ([{"role": "user", "content": "a" * 16001}], 413),
        ([{"role": "user", "content": "a"}] * 31, 422),
        (
            [
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": "https://example.com/a.png"}}
                    ],
                }
            ],
            422,
        ),
    ],
)
def test_public_consultation_rejects_unbounded_or_remote_input(
    client, monkeypatch, messages, status
):
    from modstore_server import agent_butler_api as butler

    monkeypatch.setattr(butler, "_corp_chat_rate_allow", lambda *_: None)
    monkeypatch.setattr(
        butler,
        "_resolve_corp_credentials",
        lambda *_: pytest.fail("invalid input must not invoke model"),
    )
    response = client.post("/api/agent/butler/corp-chat", json={"messages": messages})
    assert response.status_code == status


# ─── Tests: corp-chat credentials follow llm-ops runtime route ────


class TestResolveCorpCredentials:
    def test_prefers_platform_runtime_route_when_corp_unset(self, monkeypatch, mock_db):
        from modstore_server.agent_butler_api import _resolve_corp_credentials

        monkeypatch.delenv("BUTLER_CORP_PROVIDER", raising=False)
        monkeypatch.delenv("BUTLER_CORP_API_KEY", raising=False)
        monkeypatch.delenv("BUTLER_CORP_MODEL", raising=False)

        with (
            patch(
                "modstore_server.services.llm.resolve_platform_bench_llm",
                return_value=("minimax", "MiniMax-M2.7"),
            ),
            patch(
                "modstore_server.llm_key_resolver.platform_api_key",
                return_value="sk-minimax-ok",
            ),
            patch(
                "modstore_server.llm_key_resolver.platform_base_url",
                return_value="https://api.minimaxi.com",
            ),
        ):
            provider, model, api_key, base_url = _resolve_corp_credentials(mock_db)

        assert provider == "minimax"
        assert model == "MiniMax-M2.7"
        assert api_key == "sk-minimax-ok"
        assert base_url == "https://api.minimaxi.com"

    def test_explicit_corp_pin_beats_runtime_route(self, monkeypatch, mock_db):
        from modstore_server.agent_butler_api import _resolve_corp_credentials

        monkeypatch.setenv("BUTLER_CORP_PROVIDER", "deepseek")
        monkeypatch.setenv("BUTLER_CORP_API_KEY", "sk-corp-pin")
        monkeypatch.setenv("BUTLER_CORP_MODEL", "deepseek-chat")

        with patch(
            "modstore_server.services.llm.resolve_platform_bench_llm",
            return_value=("minimax", "MiniMax-M2.7"),
        ):
            provider, model, api_key, _base = _resolve_corp_credentials(mock_db)

        assert provider == "deepseek"
        assert model == "deepseek-chat"
        assert api_key == "sk-corp-pin"


@pytest.mark.parametrize("recovered", [False, True])
def test_public_consultation_detects_mid_quote_even_on_stop(client, monkeypatch, recovered):
    from modstore_server import agent_butler_api as butler

    monkeypatch.setattr(butler, "_corp_chat_rate_allow", lambda *_: None)
    monkeypatch.setattr(
        butler, "_resolve_corp_credentials", lambda *_: ("example", "test", "", None)
    )
    partial = {
        "ok": True,
        "content": "### 1. 确认输入与规则\n避免出现“同一字段不同表",
        "finish_reason": "stop",
    }
    good = {
        "ok": True,
        "content": "避免出现“同一字段不同表”。\n\n### 试跑演示\n请先准备样表。",
        "finish_reason": "STOP",
    }
    dispatch = AsyncMock(side_effect=[partial, good if recovered else partial])
    monkeypatch.setattr(butler, "chat_dispatch", dispatch)
    with (
        patch("modstore_server.xiaoc_cs_ssot.knowledge_block_for_query", return_value=""),
        patch("modstore_server.solution_advisor_catalog.advisor_catalog_items", return_value=[]),
    ):
        response = client.post(
            "/api/agent/butler/corp-chat",
            json={
                "page_id": "solutions",
                "messages": [{"role": "user", "content": "如何核对两表？"}],
                "page_context": "仅供定位的页面标题",
            },
        )
    assert [call.kwargs["max_tokens"] for call in dispatch.await_args_list] == [3072, 8192]
    retry = dispatch.await_args.kwargs["messages"]
    assert all("同一字段不同表" not in m["content"] for m in retry)
    assert "仅供定位的页面标题" not in str(retry)
    assert retry[-1] == {"role": "user", "content": "如何核对两表？"}
    assert response.status_code == (200 if recovered else 503)
    if recovered:
        assert response.json()["content"] == good["content"]
    else:
        assert "同一字段不同表" not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("has_answer", [False, True])
async def test_gemini_consultation_keeps_system_and_omits_thoughts(monkeypatch, has_answer):
    from modstore_server import llm_chat_proxy as proxy

    parts = [{"thought": True, "text": "内部推理"}]
    if has_answer:
        parts += [{"text": "给访客的答复。"}]
    upstream = {"candidates": [{"finishReason": "STOP", "content": {"parts": parts}}]}
    client = AsyncMock()
    client.post.return_value = SimpleNamespace(status_code=200, text=json.dumps(upstream))
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=client)
    context.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr(proxy.httpx, "AsyncClient", lambda **_: context)
    messages = [
        {"role": "system", "content": "服务端商业条款"},
        {"role": "assistant", "content": "先前答复"},
        {"role": "user", "content": "现在的提问"},
    ]
    response = await proxy.chat_google("fixture", "test", messages, max_tokens=3072)
    payload = client.post.await_args.kwargs["json"]
    assert payload["systemInstruction"] == {"parts": [{"text": "服务端商业条款"}]}
    assert [c["role"] for c in payload["contents"]] == ["model", "user"]
    assert payload["generationConfig"]["maxOutputTokens"] == 3072
    assert response["content"] == ("给访客的答复。" if has_answer else "")
    assert response["finish_reason"] == "STOP"


@pytest.mark.parametrize(
    "text, invalid",
    [
        ("普通短答", False),
        ("一组“已闭合引用”。", False),
        ("~~~\n内容", True),
        ("~~~~\n~~~\n正文", True),
        ("~~~\n放一个“\n~~~", False),
        ("`“` 是一个字符。", False),
        ("最后一段「未完成", True),
    ],
)
def test_public_reply_structure_respects_markdown_content(text, invalid):
    from modstore_server.agent_butler_api_merged import _public_reply_looks_cut_off

    assert _public_reply_looks_cut_off(text) is invalid


@pytest.mark.parametrize(
    "messages",
    [
        [{"role": "user", "content": "之前的消息"}, {"role": "assistant", "content": "先前的回答"}],
        [{"role": "internal", "content": "未知角色"}, {"role": "user", "content": "问题"}],
        [{"role": "user", "content": "  "}],
    ],
)
def test_public_consultation_rejects_invalid_turn(client, monkeypatch, messages):
    from modstore_server import agent_butler_api as butler

    monkeypatch.setattr(butler, "_corp_chat_rate_allow", lambda *_: None)
    monkeypatch.setattr(butler, "_resolve_corp_credentials", lambda *_: pytest.fail("invalid turn"))
    assert (
        client.post("/api/agent/butler/corp-chat", json={"messages": messages}).status_code == 422
    )


@pytest.mark.parametrize("page", ["home", "solutions"])
def test_public_automation_capability_does_not_require_market_or_model(client, monkeypatch, page):
    from modstore_server import agent_butler_api as butler
    from modstore_server.xiaoc_cs_ssot import PUBLIC_AUTOMATION_FACTS

    monkeypatch.setattr(butler, "_corp_chat_rate_allow", lambda *_: None)
    monkeypatch.setattr(
        butler,
        "_resolve_corp_credentials",
        lambda *_: pytest.fail("capability facts need no model"),
    )
    response = client.post(
        "/api/agent/butler/corp-chat",
        json={
            "page_id": page,
            "messages": [
                {
                    "role": "user",
                    "content": "能像 RPA 一样自动登录淘宝/拼多多/抖店后台点按钮抓数据吗？",
                }
            ],
        },
    )
    assert response.status_code == 200
    assert response.json()["content"] == PUBLIC_AUTOMATION_FACTS


@pytest.mark.asyncio
async def test_public_consultation_streams_body_before_checked_result(monkeypatch, mock_db):
    from fastapi import Request

    from modstore_server import agent_butler_api_merged as implementation

    release = asyncio.Event()

    async def pending(request, body, db, authorization, progress, on_delta, on_reset):
        progress("answering")
        on_delta("核验")
        await release.wait()
        on_delta("后的\n方案")
        progress("validating")
        return {"success": True, "content": "核验后的\n方案"}

    monkeypatch.setattr(implementation, "_run_public_corp_chat", pending)
    request = Request({"type": "http", "headers": [], "client": ("127.0.0.1", 1)})
    body = implementation.CorpChatDTO(messages=[{"role": "user", "content": "设计方案"}])
    response = await implementation.butler_corp_chat_stream(
        request, body, db=mock_db, authorization=None
    )
    assert response.headers["x-accel-buffering"] == "no"
    events = response.body_iterator

    def decode(frame):
        return json.loads(frame.removeprefix("data: "))

    try:
        assert decode(await anext(events))["phase"] == "connected"
        assert decode(await asyncio.wait_for(anext(events), 1))["phase"] == "answering"
        assert decode(await asyncio.wait_for(anext(events), 1)) == {"type": "delta", "text": "核验"}
        assert not release.is_set()
        release.set()
        assert decode(await asyncio.wait_for(anext(events), 1)) == {
            "type": "delta",
            "text": "后的\n方案",
        }
        assert decode(await asyncio.wait_for(anext(events), 1))["phase"] == "validating"
        assert decode(await asyncio.wait_for(anext(events), 1)) == {
            "type": "result",
            "result": {"success": True, "content": "核验后的\n方案"},
        }
        with pytest.raises(StopAsyncIteration):
            await anext(events)
    finally:
        release.set()
        await events.aclose()


@pytest.mark.asyncio
async def test_public_consultation_stream_failure_has_no_result(monkeypatch, mock_db):
    from fastapi import HTTPException, Request

    from modstore_server import agent_butler_api_merged as implementation

    async def fail(*args, **kwargs):
        raise HTTPException(429, "咨询过于频繁")

    monkeypatch.setattr(implementation, "_run_public_corp_chat", fail)
    request = Request({"type": "http", "headers": [], "client": ("127.0.0.1", 1)})
    body = implementation.CorpChatDTO(messages=[{"role": "user", "content": "设计方案"}])
    response = await implementation.butler_corp_chat_stream(
        request, body, db=mock_db, authorization=None
    )
    frames = [json.loads(frame.removeprefix("data: ")) async for frame in response.body_iterator]
    assert frames[-1] == {"type": "error", "status": 429, "detail": "咨询过于频繁"}
    assert not any(frame["type"] == "result" for frame in frames)


@pytest.mark.asyncio
async def test_public_consultation_stream_disconnect_cancels_generation(monkeypatch, mock_db):
    from fastapi import Request

    from modstore_server import agent_butler_api_merged as implementation

    cancelled = asyncio.Event()

    async def pending(*args, on_delta, on_reset):
        try:
            on_delta("正在输出的正文")
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(implementation, "_run_public_corp_chat", pending)
    request = Request({"type": "http", "headers": [], "client": ("127.0.0.1", 1)})
    body = implementation.CorpChatDTO(messages=[{"role": "user", "content": "了解一下"}])
    response = await implementation.butler_corp_chat_stream(
        request, body, db=mock_db, authorization=None
    )
    events = response.body_iterator
    try:
        assert json.loads((await anext(events)).removeprefix("data: "))["phase"] == "connected"
        first = await asyncio.wait_for(anext(events), timeout=1)
        assert json.loads(first.removeprefix("data: ")) == {
            "type": "delta",
            "text": "正在输出的正文",
        }
    finally:
        await events.aclose()
    assert cancelled.is_set()


async def _public_reply_events(
    monkeypatch,
    db,
    provider_stream,
    *,
    page="solutions",
    question="如何准备业务资料？",
    completion=None,
):
    from fastapi import Request

    from modstore_server import agent_butler_api as butler
    from modstore_server import agent_butler_api_merged as implementation

    monkeypatch.setattr(butler, "_corp_chat_rate_allow", lambda *_: None)
    monkeypatch.setattr(
        butler, "_resolve_corp_credentials", lambda *_: ("openai", "test", "test-key", None)
    )
    monkeypatch.setattr(
        butler,
        "_build_corp_messages",
        lambda *args, **kwargs: [
            {"role": "system", "content": "公开咨询"},
            {"role": "user", "content": question},
        ],
    )
    monkeypatch.setattr(butler, "chat_dispatch_stream", provider_stream)
    monkeypatch.setattr(
        butler,
        "chat_dispatch",
        completion or AsyncMock(side_effect=AssertionError("unexpected completion")),
    )
    request = Request({"type": "http", "headers": [], "client": ("127.0.0.1", 1)})
    body = implementation.CorpChatDTO(
        page_id=page, messages=[{"role": "user", "content": question}]
    )
    response = await implementation.butler_corp_chat_stream(
        request, body, db=db, authorization=None
    )
    return response.body_iterator


@pytest.mark.asyncio
@pytest.mark.parametrize("page", ["solutions", "home"])
async def test_public_model_body_is_visible_while_upstream_is_open(monkeypatch, mock_db, page):
    release = asyncio.Event()
    opening = "您可以先准备一份样例单据，列出希望核验的字段。\n"
    ending = "再补充一条需要人工复核的异常记录。"

    async def upstream(*args, **kwargs):
        yield {"type": "delta", "delta": opening[:7]}
        yield {"type": "delta", "delta": opening[7:]}
        await release.wait()
        yield {"type": "delta", "delta": ending}
        yield {"type": "finish", "finish_reason": "stop"}

    events = await _public_reply_events(monkeypatch, mock_db, upstream, page=page)
    try:
        while True:
            frame = await asyncio.wait_for(anext(events), timeout=1)
            first = json.loads(frame.removeprefix("data: "))
            if first["type"] != "progress":
                break
        assert first["type"] == "delta" and first["text"]
        assert opening.startswith(first["text"])
        assert not release.is_set()
        release.set()
        rest = [json.loads(frame.removeprefix("data: ")) async for frame in events]
    finally:
        release.set()
        await events.aclose()

    assert (
        first["text"] + "".join(e["text"] for e in rest if e["type"] == "delta") == opening + ending
    )
    assert rest[-1]["type"] == "result" and rest[-1]["result"]["content"] == opening + ending
    assert sum(e["type"] == "result" for e in rest) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "chunks, private_marker",
    [
        (["<thi", "nk>private-thought</think>您好。"], "<thi"),
        (["We ne", "ed to answer the private request."], "We ne"),
        (["您可以先整理现有表格。\nAna", "lysis: private-notes"], "Ana"),
        (["可以先记录。\nInternal thoughts", " \n\t", ": private"], "Internal"),
        (["<thİ", "nk>private</think>"], "<thİ"),
    ],
)
async def test_public_model_split_draft_is_never_sent(monkeypatch, mock_db, chunks, private_marker):
    async def upstream(*args, **kwargs):
        for chunk in chunks:
            yield {"type": "delta", "delta": chunk}
        yield {"type": "finish", "finish_reason": "stop"}

    events = await _public_reply_events(monkeypatch, mock_db, upstream)
    frames = [json.loads(frame.removeprefix("data: ")) async for frame in events]
    assert frames[-1]["type"] == "error" and frames[-1]["status"] == 503
    wire_text = "".join(e["text"] for e in frames if e["type"] == "delta")
    assert private_marker not in wire_text and "private" not in wire_text
    assert not any(e["type"] == "result" for e in frames)


@pytest.mark.parametrize(
    "pieces",
    [
        ("温度 <", " 30°C。请记录。"),
        ("A <br", "> B。"),
        ("We need ", "a table of orders."),
        ("Let’s craft the ", "inventory sheet."),
        ("[", "查看安装说明](/download)。"),
    ],
)
def test_public_stream_continues_after_benign_marker_lookalikes(pieces):
    from modstore_server.agent_butler_models import public_stream_prefix

    sent = pending = ""
    for piece in pieces:
        pending += piece
        visible = public_stream_prefix(pending, "", first=not sent)
        sent += visible
        pending = pending[len(visible) :]
    assert sent == "".join(pieces)


@pytest.mark.asyncio
async def test_public_stream_never_sends_reasoning_echo_as_body(monkeypatch, mock_db):
    private = "这里是模型私有的分析过程，应当保留在供应商响应内部。"

    async def upstream(*args, on_reasoning, **kwargs):
        on_reasoning(private)
        yield {"type": "delta", "delta": private[:5]}
        yield {"type": "delta", "delta": private[5:]}
        yield {"type": "finish", "finish_reason": "stop"}

    events = await _public_reply_events(monkeypatch, mock_db, upstream)
    frames = [json.loads(frame.removeprefix("data: ")) async for frame in events]
    assert frames[-1]["type"] == "error" and frames[-1]["status"] == 503
    assert not any(e["type"] == "delta" for e in frames)


@pytest.mark.asyncio
async def test_public_stream_does_not_publish_unverified_commercial_quote(monkeypatch, mock_db):
    async def upstream(*args, **kwargs):
        yield {"type": "delta", "delta": "买断价格为 "}
        yield {"type": "delta", "delta": "9800 元。"}
        yield {"type": "finish", "finish_reason": "stop"}

    events = await _public_reply_events(
        monkeypatch,
        mock_db,
        upstream,
        page="home",
        question="买断多少钱，如何部署？",
        completion=AsyncMock(
            return_value={"ok": True, "content": "买断价格为 9800 元。", "finish_reason": "stop"}
        ),
    )
    frames = [json.loads(frame.removeprefix("data: ")) async for frame in events]
    assert frames[-1]["type"] == "error" and frames[-1]["status"] == 503
    assert "9800" not in "".join(e["text"] for e in frames if e["type"] == "delta")


@pytest.mark.asyncio
async def test_public_stream_resets_visible_truncated_attempt_before_retry(monkeypatch, mock_db):
    attempts = 0
    final = "请核对单号和日期。"

    async def upstream(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            yield {"type": "delta", "delta": "可以先整理样例资料。\n"}
            yield {"type": "finish", "finish_reason": "length"}
        else:
            yield {"type": "delta", "delta": final}
            yield {"type": "finish", "finish_reason": "stop"}

    events = await _public_reply_events(monkeypatch, mock_db, upstream)
    frames = [json.loads(frame.removeprefix("data: ")) async for frame in events]
    assert attempts == 2
    events = [e for e in frames if e["type"] != "progress"]
    reset = next(i for i, e in enumerate(events) if e == {"type": "reset"})
    assert any(e["type"] == "delta" and e["text"] for e in events[:reset])
    assert "".join(e["text"] for e in events[reset + 1 :] if e["type"] == "delta") == final
    assert events[-1]["type"] == "result" and events[-1]["result"]["content"] == final


@pytest.mark.asyncio
async def test_public_stream_semantic_intent_only_sends_customer_facing_plan(monkeypatch, mock_db):
    from modstore_server import agent_butler_api_merged as implementation
    from modstore_server.solution_manifest import parse_semantic_plan, reviewed_workflow_intro

    async def upstream(*args, **kwargs):
        yield {"type": "delta", "delta": "  {"}
        yield {"type": "delta", "delta": '"intent": "enterprise_plan"}'}
        yield {"type": "finish", "finish_reason": "stop"}

    question = "如何准备业务资料？"
    plan = {
        "context_sources": [],
        "steps": [
            {
                "action": "核对业务单据字段",
                "input": "样例单据",
                "output": "字段清单",
                "acceptance": "每张单据有可核对的编号",
                "search_terms": ["单据核对"],
                "requires": [],
                "sources": [1],
            }
        ],
    }
    parsed = parse_semantic_plan([question], json.dumps(plan))
    text = reviewed_workflow_intro(*parsed) + "\n\n请准备业务单据以核对字段。"
    checked = {"success": True, "content": text, "manifest_draft": {"items": []}}
    monkeypatch.setattr(
        implementation,
        "_semantic_solution_requirements",
        AsyncMock(return_value=(*parsed, {}, None)),
    )
    monkeypatch.setattr(implementation, "_render_public_solution", lambda *args, **kwargs: checked)
    events = await _public_reply_events(monkeypatch, mock_db, upstream, question=question)
    frames = [json.loads(frame.removeprefix("data: ")) async for frame in events]
    deltas = "".join(e["text"] for e in frames if e["type"] == "delta")
    assert "{" not in deltas and "enterprise_plan" not in deltas
    assert deltas == text
    assert (
        frames[-1]["type"] == "result"
        and frames[-1]["result"]["manifest_draft"] == checked["manifest_draft"]
    )


def _assert_incomplete_public_receipt(result):
    assert result["success"] is True  # A displayable reply, not an accepted plan.
    assert result["analysis_status"] == "incomplete"
    assert result["content"] == result["message"]
    assert not {"manifest_draft", "manifest_requirements", "solution_manifest"}.intersection(result)


@pytest.mark.asyncio
async def test_public_chat_deadline_is_shared_and_cancels_late_work(monkeypatch, mock_db):
    from modstore_server import agent_butler_api_merged as implementation
    from modstore_server import agent_butler_orchestrate as budget

    stopped = asyncio.Event()
    monkeypatch.setattr(budget, "_PUBLIC_CHAT_TIMEOUT_SECONDS", 0.1)
    monkeypatch.setattr(budget, "_PUBLIC_CHAT_FINISH_RESERVE_SECONDS", 0.01)

    async def pending(*args):
        assert 0 < budget._public_model_seconds() <= 0.1
        try:
            await asyncio.sleep(2)
        finally:
            stopped.set()

    monkeypatch.setattr(implementation, "_run_public_corp_chat_impl", pending)
    body = implementation.CorpChatDTO(
        page_id="solutions",
        messages=[{"role": "user", "content": "我们做五金批发，需要算账和核对库存"}],
    )
    result = await implementation._run_public_corp_chat(None, body, mock_db, None)
    _assert_incomplete_public_receipt(result)
    assert result["answer_source"] == "consultation_timeout_fallback"
    assert "不用重新描述" in result["content"]
    assert stopped.is_set()
    assert budget._PUBLIC_CHAT_DEADLINE.get() is None


@pytest.mark.asyncio
async def test_public_model_budget_does_not_restart_on_planner_transfer():
    from modstore_server import agent_butler_orchestrate as budget

    deadline = asyncio.get_running_loop().time() + 6
    token = budget._PUBLIC_CHAT_DEADLINE.set(deadline)
    try:
        assert 0 < budget._public_model_seconds() <= 1
        assert budget._public_model_seconds() < budget._PUBLIC_CHAT_RETRY_MIN_SECONDS
    finally:
        budget._PUBLIC_CHAT_DEADLINE.reset(token)


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True], ids=["json", "sse"])
async def test_public_chat_deadline_finishes_json_and_sse_without_a_late_plan(
    monkeypatch, mock_db, stream
):
    from fastapi import Request

    from modstore_server import agent_butler_api_merged as implementation
    from modstore_server import agent_butler_orchestrate as budget

    stopped = asyncio.Event()
    monkeypatch.setattr(budget, "_PUBLIC_CHAT_TIMEOUT_SECONDS", 0.05)
    opening = "先检查一份现有业务记录。"

    async def pending(*args, on_delta=None, **kwargs):
        try:
            if on_delta is not None:
                on_delta(opening)
            await asyncio.sleep(2)
            return {"success": True, "content": "late-plan", "manifest_draft": {"items": []}}
        finally:
            stopped.set()

    monkeypatch.setattr(implementation, "_run_public_corp_chat_impl", pending)
    request = Request({"type": "http", "headers": [], "client": ("127.0.0.1", 1)})
    body = implementation.CorpChatDTO(
        page_id="solutions", messages=[{"role": "user", "content": "如何准备业务资料？"}]
    )
    if stream:
        response = await implementation.butler_corp_chat_stream(
            request, body, db=mock_db, authorization=None
        )
        frames = [
            json.loads(frame.removeprefix("data: ")) async for frame in response.body_iterator
        ]
        assert not any(frame["type"] == "error" for frame in frames)
        assert sum(frame["type"] == "result" for frame in frames) == 1
        assert frames[-1]["type"] == "result"
        result = frames[-1]["result"]
        reset = next(index for index, frame in enumerate(frames) if frame["type"] == "reset")
        assert any(frame.get("text") == opening for frame in frames[:reset])
        final_text = "".join(
            frame["text"] for frame in frames[reset + 1 :] if frame["type"] == "delta"
        )
        assert final_text == result["content"]
    else:
        result = await implementation.butler_corp_chat(
            request, body, db=mock_db, authorization=None
        )
    _assert_incomplete_public_receipt(result)
    assert result["answer_source"] == "consultation_timeout_fallback"
    assert "late-plan" not in result["content"]
    assert stopped.is_set()
    assert budget._PUBLIC_CHAT_DEADLINE.get() is None


@pytest.mark.asyncio
async def test_public_chat_discards_synchronous_result_returned_after_deadline(
    monkeypatch, mock_db
):
    import time

    from modstore_server import agent_butler_api_merged as implementation
    from modstore_server import agent_butler_orchestrate as budget

    monkeypatch.setattr(budget, "_PUBLIC_CHAT_TIMEOUT_SECONDS", 0.01)

    async def late(*args):
        time.sleep(0.03)
        return {
            "success": True,
            "content": "late-plan",
            "message": "late-plan",
            "answer_source": "semantic_solution",
            "manifest_draft": {"items": []},
            "manifest_requirements": "late requirements",
            "solution_manifest": {"verified": True},
        }

    monkeypatch.setattr(implementation, "_run_public_corp_chat_impl", late)
    body = implementation.CorpChatDTO(messages=[{"role": "user", "content": "如何核对业务单据？"}])
    result = await implementation._run_public_corp_chat(None, body, mock_db, None)
    _assert_incomplete_public_receipt(result)
    assert result["answer_source"] == "consultation_timeout_fallback"
    assert "late-plan" not in result["content"]
    assert budget._PUBLIC_CHAT_DEADLINE.get() is None


@pytest.mark.asyncio
async def test_public_chat_external_cancellation_is_not_a_successful_reply(monkeypatch, mock_db):
    from modstore_server import agent_butler_api_merged as implementation
    from modstore_server import agent_butler_orchestrate as budget

    started = asyncio.Event()
    stopped = asyncio.Event()
    restored = []

    async def pending(*args):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    monkeypatch.setattr(implementation, "_run_public_corp_chat_impl", pending)
    body = implementation.CorpChatDTO(messages=[{"role": "user", "content": "整理业务资料"}])

    async def request():
        try:
            return await implementation._run_public_corp_chat(None, body, mock_db, None)
        finally:
            restored.append(budget._PUBLIC_CHAT_DEADLINE.get())

    task = asyncio.create_task(request())
    await asyncio.wait_for(started.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stopped.is_set()
    assert restored == [None]


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["answer", "planner"])
async def test_public_model_retries_require_the_remaining_shared_budget(
    monkeypatch, mock_db, stage
):
    from fastapi import Request

    from modstore_server import agent_butler_api as butler
    from modstore_server import agent_butler_api_merged as implementation
    from modstore_server import agent_butler_orchestrate as budget

    monkeypatch.setattr(budget, "_PUBLIC_CHAT_TIMEOUT_SECONDS", 6.0)
    monkeypatch.setattr(butler, "_corp_chat_rate_allow", lambda *_: None)
    monkeypatch.setattr(
        butler, "_resolve_corp_credentials", lambda *_: ("openai", "test", "test-key", None)
    )
    monkeypatch.setattr(
        butler,
        "_build_corp_messages",
        lambda body, *args, **kwargs: [
            {"role": "system", "content": "公开咨询"},
            {"role": "user", "content": body.messages[-1].content},
        ],
    )
    completion = AsyncMock(
        return_value={"ok": True, "content": "未完成的正文", "finish_reason": "length"}
    )
    monkeypatch.setattr(butler, "chat_dispatch", completion)
    question = "如何准备业务资料？"
    if stage == "planner":
        monkeypatch.setattr(
            "modstore_server.solution_capabilities.public_planning_catalog", lambda *_: ({}, {})
        )
        monkeypatch.setattr(
            "modstore_server.solution_capabilities.public_capability_context",
            lambda *args, **kwargs: {},
        )
        monkeypatch.setattr(
            "modstore_server.solution_manifest.semantic_planning_messages",
            lambda *args, **kwargs: [{"role": "system", "content": "规划业务流程"}],
        )
        completion.return_value = {"ok": True, "content": "{}", "finish_reason": "stop"}

        async def plan(*args):
            await implementation._semantic_solution_requirements(mock_db, [question])
            pytest.fail("an incomplete first plan must not pass validation")

        monkeypatch.setattr(implementation, "_run_public_corp_chat_impl", plan)
    request = Request({"type": "http", "headers": [], "client": ("127.0.0.1", 1)})
    body = implementation.CorpChatDTO(
        page_id="solutions", messages=[{"role": "user", "content": question}]
    )
    result = await implementation._run_public_corp_chat(request, body, mock_db, None)
    _assert_incomplete_public_receipt(result)
    assert result["answer_source"] == "consultation_timeout_fallback"
    assert completion.await_count == 1
    assert completion.await_args.kwargs["max_tokens"] == (8192 if stage == "planner" else 3072)
    assert budget._PUBLIC_CHAT_DEADLINE.get() is None


@pytest.mark.asyncio
async def test_public_planner_timeout_preserves_verified_terms_without_manifest(
    monkeypatch, mock_db
):
    from fastapi import HTTPException

    from modstore_server import agent_butler_api_merged as implementation

    async def timed_out(*args):
        raise HTTPException(504, "企业方案规划超时")

    monkeypatch.setattr(implementation, "_run_public_corp_chat_impl", timed_out)
    body = implementation.CorpChatDTO(
        page_id="solutions",
        messages=[{"role": "user", "content": "五金批发算账，企业软件买断多少钱？"}],
    )
    result = await implementation._run_public_corp_chat(None, body, mock_db, None)
    _assert_incomplete_public_receipt(result)
    assert result["answer_source"] == "official_terms_fallback"
    assert "saas-trial-30" in result["content"]
    assert "saas-permanent-standard" in result["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403, 429, 503])
async def test_public_chat_budget_does_not_turn_non_timeout_errors_into_success(
    monkeypatch, mock_db, status
):
    from fastapi import HTTPException

    from modstore_server import agent_butler_api_merged as implementation
    from modstore_server import agent_butler_orchestrate as budget

    denied = HTTPException(status, "original refusal")

    async def reject(*args):
        raise denied

    monkeypatch.setattr(implementation, "_run_public_corp_chat_impl", reject)
    body = implementation.CorpChatDTO(
        page_id="solutions", messages=[{"role": "user", "content": "五金批发算账"}]
    )
    with pytest.raises(HTTPException) as error:
        await implementation._run_public_corp_chat(None, body, mock_db, None)
    assert error.value is denied
    assert budget._PUBLIC_CHAT_DEADLINE.get() is None


@pytest.mark.asyncio
async def test_public_inner_model_timeout_marks_official_terms_incomplete(monkeypatch, mock_db):
    from fastapi import Request

    from modstore_server import agent_butler_api as butler
    from modstore_server import agent_butler_api_merged as implementation

    monkeypatch.setattr(butler, "_corp_chat_rate_allow", lambda *_: None)
    monkeypatch.setattr(
        butler, "_resolve_corp_credentials", lambda *_: ("openai", "test", "test-key", None)
    )
    monkeypatch.setattr(
        butler,
        "_build_corp_messages",
        lambda body, *args, **kwargs: [
            {"role": "system", "content": "公开咨询"},
            {"role": "user", "content": body.messages[-1].content},
        ],
    )
    completion = AsyncMock(side_effect=TimeoutError("model time exhausted"))
    monkeypatch.setattr(butler, "chat_dispatch", completion)
    request = Request({"type": "http", "headers": [], "client": ("127.0.0.1", 1)})
    body = implementation.CorpChatDTO(
        page_id="home",
        messages=[
            {
                "role": "user",
                "content": "999定制和3000买断收费边界？能试跑、看无剪辑演示吗？售后保障是什么？",
            }
        ],
    )
    result = await implementation.butler_corp_chat(request, body, db=mock_db, authorization=None)
    completion.assert_awaited_once()
    _assert_incomplete_public_receipt(result)
    assert result["answer_source"] == "official_terms_fallback"
    assert "saas-trial-30" in result["content"]
    assert "saas-permanent-standard" in result["content"]
