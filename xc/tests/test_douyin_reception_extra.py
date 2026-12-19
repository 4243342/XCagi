from __future__ import annotations

from tests.test_douyin_reception import (
    AsyncMock,
    pytest,
    reception,
    store,
)

@pytest.mark.asyncio
async def test_follow_clarification_goes_through_ai_decision(monkeypatch):
    import json

    from app.application.ai_chat.compat.direct_reply import direct_reply, trusted_douyin_history
    from app.application.tools import douyin_follow as follow
    from tests.test_application.test_direct_reply_lane import _body, _patch_answer

    body = _body("示例昵称")
    body.source = "douyin_dm"
    command = {"action": "douyin_follow", "kind": "name", "target": body.message, "check": True}
    answer = _patch_answer(monkeypatch, json.dumps(command))
    monkeypatch.setattr("app.infrastructure.auth.agent_mod_scope.primary_admin", lambda context: True)
    execute = AsyncMock(return_value=("candidate", "仅查询"))
    monkeypatch.setattr(follow, "execute", execute)
    last = {"role": "assistant", "content": "任务未完成。" + follow.MISSING_TARGET}
    context = dict(conversation_id="douyin-bound", turn_id="turn-1", chat_approval_mode="full")
    token = follow.local_admin_request.set(True)
    try:
        with trusted_douyin_history(
            conversation_id="douyin-bound", turn_id="turn-1", message=body.message, recent=[last],
        ):
            result = await direct_reply(None, body, context)
        assert result["data"]["follow_status"] == "candidate"
        execute.assert_awaited_once_with(None, context, body.message, command)
        answer.assert_awaited()
    finally:
        follow.local_admin_request.reset(token)


def test_follower_lookup_target_stays_in_current_message():
    from app.domain.douyin_follow import target_from_message

    cmd = {"action": "douyin_follow", "kind": "fan", "target": "示例昵称", "check": True}
    assert target_from_message(cmd, "查粉丝 示例昵称") == ("fan", "示例昵称")
    assert not target_from_message(cmd, "查粉丝 另一个人")


@pytest.mark.asyncio
async def test_owner_followup_uses_delivered_topic_after_failed_turns(store, monkeypatch):
    from app.application.ai_chat.compat import direct_reply as lane, entry
    from app.application.tools import platform_read

    topic = "现在我有多少客户"
    for i, text in enumerate([topic, "你去管理端看呀", "根因是什么", "那你解决这个问题呀"]):
        key = "pair", "dm", str(i)
        assert reception.exchange(key, "draft", text, "未取得客户统计")
        assert reception.exchange(key, "claim", reply="未取得客户统计")
        assert reception.exchange(key, "receipt", reply="未取得客户统计")
    assert reception.exchange(("pair", "dm", "unsent"), "draft", "私人草稿", "未发送")
    history = reception.exchange(("pair", "dm", "new"), "history")
    monkeypatch.setattr(platform_read, "platform_read_allowed", lambda ctx: True)
    monkeypatch.setattr(lane, "_personal_recall", lambda *args: "")
    monkeypatch.setattr("app.application.agent_orchestrator.chat_trace.attach_chat_trace_run",
                        lambda payload, **kw: payload)
    async def classify(messages):
        assert messages[1]["content"] == topic
        assert messages[-1]["content"] == "现在呢"
        assert "未发送" not in str(messages)
        return {"choices": [{"message": {"content": '{"action":"read","queries":["enterprise_customers"]}'}}]}
    monkeypatch.setattr(lane.PersonaLlmClient, "chat_completion", AsyncMock(side_effect=classify))
    read = AsyncMock(return_value={"success": True, "data": {"enterprise_customers": 47}})
    monkeypatch.setattr(platform_read, "execute_platform_read", read)

    async def route(request, body):
        return await lane.direct_reply(request, body, {**body.context, "_actor_authorization": {}})
    monkeypatch.setattr(entry, "execute_compat_chat", route)
    reply = await reception.owner_reply(None, {}, "pair", "dm", "new", "现在呢", history)
    assert reply == "企业客户 47 位。"
    assert read.await_count == 1 and read.await_args.args[:3] == (
        "delivery", "overview", {"sections": ["enterprise_customers"]})


@pytest.mark.asyncio
async def test_quick_completion_falls_back_when_preferred_model_unavailable(monkeypatch):
    from contextlib import nullcontext

    import app.infrastructure.llm.client as llm_client

    models = []

    class FakeClient:
        def __init__(self, *, temperature, max_tokens, model):
            self.model = model
            models.append(model)

        async def chat_completion(self, messages):
            if self.model != "fallback/model":
                raise RuntimeError("model unavailable")
            return {"choices": [{"message": {"content": "好的，我来处理。"}}]}

    monkeypatch.setenv("XCAGI_ACK_MODEL", "preferred/model")
    monkeypatch.setattr(llm_client, "resolve_chat_model", lambda: "fallback/model")
    monkeypatch.setattr(reception, "PersonaLlmClient", FakeClient)
    monkeypatch.setattr(reception, "request_model_scope", lambda request: nullcontext())
    monkeypatch.setattr(reception, "model_rate_limit_scope", lambda context: nullcontext())
    monkeypatch.setattr(reception, "tenant_scope", lambda tenant: nullcontext())

    reply = await reception.ack_reply(None, {}, "帮我看一下本机文件")
    assert reply == "好的，我来处理。"
    assert models == ["preferred/model", "fallback/model"]
