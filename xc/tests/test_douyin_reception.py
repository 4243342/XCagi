import hashlib
import hmac
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.application import douyin_reception as reception


@pytest.fixture
def store(monkeypatch, tmp_path):
    monkeypatch.setattr(reception, "ComputerUseService", lambda: SimpleNamespace(root=tmp_path))


def test_local_reception_keeps_unconfirmed_writes_out_of_recall(store):
    key = ("binding", "dm", "a" * 64)
    assert reception.exchange(key, "draft", "new", "hi") == 1
    assert reception.exchange(key, "draft", "new", "hi") == 0
    assert not reception.exchange(key, "receipt", reply="hi")
    assert reception.exchange(key, "claim", reply="hi")
    assert not reception.exchange(key, "claim", reply="hi")
    assert not reception.exchange(key, "receipt", reply="different")
    with pytest.raises(ValueError):
        reception.exchange(key, "history")
    assert not reception.exchange(("binding", "dm", "b" * 64), "history")
    assert reception.exchange(key, "receipt", reply="hi")
    assert reception.exchange(key, "receipt", reply="hi")
    assert reception.exchange(("binding", "dm", "b" * 64), "history") == [("new", "hi")]
    assert not reception.exchange(("other", "dm", "b" * 64), "history")
    assert not reception.exchange(("binding", "comment", "b" * 64), "history")


@pytest.mark.asyncio
async def test_reception_rejects_wrong_owner_and_low_intelligence(store, monkeypatch):
    from app.fastapi_routes import xcmax_admin

    level = AsyncMock(return_value={"level": 4, "identity_id": "x"})
    monkeypatch.setattr(xcmax_admin, "_market_admin_proxy", level)
    monkeypatch.setattr(reception.wallet, "chat_contacts", lambda *a: [])
    monkeypatch.setattr(reception, "account", lambda ctx: (("t", "u", "o"), "bound"))
    monkeypatch.setattr(reception.wallet, "reception_profile", lambda *a, **kw: "peer")
    labels = {("self", "service"): "接待账号", ("peer", "owner"): "本人账号"}
    monkeypatch.setattr(
        reception.wallet, "browser_accounts", lambda scope, p: {"role": labels.get(p)}
    )
    data = {
        "action": "bind",
        "scope": "bound",
        "service": "service",
        "owner": "owner",
        "profile": "peer",
    }
    with pytest.raises(PermissionError, match="不符"):
        await reception.respond(None, {}, dict(data, profile="impostor"))
    level.assert_not_called()
    with pytest.raises(PermissionError, match="L5"):
        await reception.respond(None, {}, data)
    with monkeypatch.context() as scoped:
        scoped.setattr(reception, "primary_admin", lambda ctx: True)
        level.reset_mock()
        for action in ("open", "bind"):
            with pytest.raises(PermissionError, match="L5"):
                await reception.respond(None, {}, dict(data, action=action, chat_approval_mode="full"))
        assert level.await_count == 2
    level.return_value["level"] = 5
    assert (await reception.respond(None, {}, {"action": "open"}))["profile"] == "peer"
    assert (await reception.respond(None, {}, data))["action"] == "listen"
    key = ("bound", "comment", "a" * 64)
    event = dict(data, action="draft", channel=key[1], event=key[2], message="hi")
    assert reception.exchange(key, "draft", "hi", "hello")
    level.return_value["level"] = 4
    with pytest.raises(PermissionError, match="L5"):
        await reception.respond(None, {}, dict(event, action="claim", reply="hello"))
    assert reception.exchange(key, "claim", reply="hello")
    level.return_value["level"] = 6
    # A delayed platform confirmation must never re-enter the sending path.
    assert (await reception.respond(None, {}, event))["action"] == "readback"
    assert (await reception.respond(None, {}, event))["action"] == "readback"
    assert reception.exchange(key, "receipt", reply="hello")
    level.reset_mock()
    assert (await reception.respond(None, {}, event))["action"] == "skip"
    level.assert_not_awaited()


def test_recovery_requires_unconfirmed_comment_and_original_reply(store):
    key = ("binding", "comment", "c" * 64)
    assert reception.exchange(key, "draft", "hello", "reply")
    assert not reception.exchange(key, "reclaim", reply="reply")
    from contextlib import closing

    with closing(reception.connect()) as db, db:
        db.execute("UPDATE replies SET state='unconfirmed'")
    assert not reception.exchange(key, "claim", reply="reply")
    assert not reception.exchange(key, "reclaim", reply="different")
    assert reception.exchange(key, "reclaim", reply="reply")
    assert not reception.exchange(key, "reclaim", reply="reply")
    assert reception.exchange(key, "receipt", reply="reply")
    assert not reception.exchange(key, "reclaim", reply="reply")


@pytest.mark.asyncio
async def test_owner_uses_one_chat_and_reserves_before_dispatch(store, monkeypatch):
    from app.application.ai_chat.compat import entry
    from app.fastapi_routes import xcmax_admin

    monkeypatch.setattr(
        xcmax_admin, "_market_admin_proxy", AsyncMock(return_value={"level": 5, "identity_id": "x"})
    )
    monkeypatch.setattr(reception, "account", lambda ctx: (("1", "2", "3"), "bound"))
    monkeypatch.setattr(
        reception.wallet,
        "browser_accounts",
        lambda scope, p: {"role": "接待账号" if p[0] == "self" else "本人账号"},
    )
    event = {
        "action": "draft",
        "scope": "bound",
        "service": "a",
        "profile": "b",
        "owner": "c",
        "message": "账号能限制成只能聊天吗？",
        "event": "f" * 64,
        "channel": "dm",
    }
    request = SimpleNamespace(is_disconnected=AsyncMock(return_value=False))

    monkeypatch.setattr(reception.wallet, "chat_contacts", lambda *a: [])
    monkeypatch.setattr("app.application.desktop_consent._host_key", lambda: b"fixture")
    assert (await reception.respond(request, {}, event))["action"] == "skip"
    event["proof"] = proof("bound", event["event"], event["message"], "manual")

    async def execute(req, body):
        assert req is request and body.message == event["message"]
        assert body.context["turn_id"] == event["event"]
        assert not body.context["memory_capture_enabled"]
        assert (await reception.respond(req, {}, event))["action"] == "skip"
        return {"success": True, "response": "可以按角色设计，尚未做任何变更。"}

    run = AsyncMock(side_effect=execute)
    monkeypatch.setattr(entry, "execute_compat_chat", run)
    result = await reception.respond(request, {}, event)
    assert result["action"] == "send"
    assert (await reception.respond(request, {}, event))["reply"] == result["reply"]
    run.assert_awaited_once()

    event["event"] = "e" * 64
    event["proof"] = proof("bound", event["event"], event["message"], "manual")
    poll = dict(event, action="watch")
    run.reset_mock()
    run.side_effect = None
    run.return_value = {"execution_state": "queued", "run_id": "run_fixture"}
    assert (await reception.respond(request, {}, poll))["action"] == "skip"
    monkeypatch.setattr(reception, "ack_reply", AsyncMock(return_value="收到，正在处理"))
    result = await reception.respond(request, {}, event)
    assert result["action"] == "send" and result["reply"] == "收到，正在处理"
    assert result["followup"] == event["event"]
    key = ("bound", "dm", event["event"])
    assert reception.exchange(key, "claim", reply=result["reply"])
    assert reception.exchange(key, "receipt", reply=result["reply"])
    results = iter([{"action": "watch", "status": "执行中"}, "已取得原任务结果"])
    def read_original(ctx, k, message, run_id):
        assert k == ("bound", "dm", event["event"]) and run_id == "run_fixture"
        return next(results)
    monkeypatch.setattr(reception, "queued_dm_reply", read_original)
    binding = {"scope": "bound", "service": "a", "profile": "b", "owner": "c"}
    wait = dict(binding, action="followup_wait", followup=event["event"])
    assert (await reception.respond(request, {}, wait)) == {"action": "busy", "status": "执行中"}
    ready = await reception.respond(request, {}, wait)
    assert ready == {"action": "followup", "followup": event["event"], "reply": "已取得原任务结果"}
    assert (await reception.respond(request, {}, dict(wait, action="followup_receipt"))) == {"action": "recorded"}
    assert (await reception.respond(request, {}, wait))["action"] == "idle"
    run.assert_awaited_once()


@pytest.mark.asyncio
async def test_orphan_processing_row_is_retried_after_restart(store, monkeypatch):
    from app.application.ai_chat.compat import entry
    from app.fastapi_routes import xcmax_admin

    monkeypatch.setattr(
        xcmax_admin, "_market_admin_proxy", AsyncMock(return_value={"level": 5, "identity_id": "x"})
    )
    monkeypatch.setattr(reception, "account", lambda ctx: (("1", "2", "3"), "bound"))
    monkeypatch.setattr(
        reception.wallet,
        "browser_accounts",
        lambda scope, p: {"role": "接待账号" if p[0] == "self" else "本人账号"},
    )
    monkeypatch.setattr(reception.wallet, "chat_contacts", lambda *a: [])
    monkeypatch.setattr("app.application.desktop_consent._host_key", lambda: b"fixture")
    key = ("bound", "dm", "d" * 64)
    assert reception.exchange(key, "admit", "好没有") == 1
    event = {
        "action": "draft", "scope": "bound", "service": "a", "profile": "b", "owner": "c",
        "message": "好没有", "event": key[2], "channel": "dm",
    }
    event["proof"] = proof("bound", event["event"], event["message"], "manual")
    request = SimpleNamespace(is_disconnected=AsyncMock(return_value=False))
    run = AsyncMock(return_value={"success": True, "response": "在呢。"})
    monkeypatch.setattr(entry, "execute_compat_chat", run)
    result = await reception.respond(request, {}, event)
    assert result["action"] == "send" and result["reply"] == "在呢。"
    run.assert_awaited_once()


@pytest.mark.asyncio
async def test_watching_reply_times_out_to_review_without_blocking(store, monkeypatch):
    from contextlib import closing
    from app.application.ai_chat.compat import entry
    from app.fastapi_routes import xcmax_admin

    monkeypatch.setattr(
        xcmax_admin, "_market_admin_proxy", AsyncMock(return_value={"level": 5, "identity_id": "x"})
    )
    monkeypatch.setattr(reception, "account", lambda ctx: (("1", "2", "3"), "bound"))
    monkeypatch.setattr(
        reception.wallet,
        "browser_accounts",
        lambda scope, p: {"role": "接待账号" if p[0] == "self" else "本人账号"},
    )
    monkeypatch.setattr(reception.wallet, "chat_contacts", lambda *a: [])
    monkeypatch.setattr("app.application.desktop_consent._host_key", lambda: b"fixture")
    event = {
        "action": "draft", "scope": "bound", "service": "a", "profile": "b", "owner": "c",
        "message": "在不", "event": "9" * 64, "channel": "dm",
        "proof": proof("bound", "9" * 64, "在不", "manual"),
    }
    request = SimpleNamespace(is_disconnected=AsyncMock(return_value=False))
    dispatch = AsyncMock(return_value={"execution_state": "queued", "run_id": "run_fixture"})
    monkeypatch.setattr(entry, "execute_compat_chat", dispatch)
    key = ("bound", "dm", event["event"])
    assert reception.exchange(key, "admit", "在不")
    assert reception.exchange(key, "watch", reply="run_fixture")
    poll = dict(event, action="watch")
    monkeypatch.setattr(
        reception, "queued_dm_reply", lambda *a: {"action": "watch", "status": "小X正在执行原任务"}
    )
    assert (await reception.respond(request, {}, poll))["action"] == "watch"
    with closing(reception.connect()) as db, db:
        db.execute("UPDATE replies SET stamp='2000-01-01T00:00:00+00:00'")
    result = await reception.respond(request, {}, poll)
    assert result["action"] == "skip" and "超时" in result["review"]
    with closing(reception.connect()) as db:
        assert db.execute(
            "SELECT state, reply FROM replies WHERE scope=? AND channel=? AND event=?", key
        ).fetchone() == ("review", result["review"])
    # 卡住的来信转为待人工处理后，后续来信仍可正常接待回复。
    dispatch.return_value = {"success": True, "execution_state": "completed", "response": "在的"}
    followup = dict(
        event, event="8" * 64, message="在吗", proof=proof("bound", "8" * 64, "在吗", "manual")
    )
    sent = await reception.respond(request, {}, followup)
    assert sent["action"] == "send" and sent["reply"] == "在的"


@pytest.mark.asyncio
async def test_unsettled_reply_is_reviewed_instead_of_sent(store, monkeypatch):
    from contextlib import closing
    from app.application.ai_chat.compat import entry
    from app.fastapi_routes import xcmax_admin

    monkeypatch.setattr(
        xcmax_admin, "_market_admin_proxy", AsyncMock(return_value={"level": 5, "identity_id": "x"})
    )
    monkeypatch.setattr(reception, "account", lambda ctx: (("1", "2", "3"), "bound"))
    monkeypatch.setattr(
        reception.wallet,
        "browser_accounts",
        lambda scope, p: {"role": "接待账号" if p[0] == "self" else "本人账号"},
    )
    monkeypatch.setattr(reception.wallet, "chat_contacts", lambda *a: [])
    monkeypatch.setattr("app.application.desktop_consent._host_key", lambda: b"fixture")
    event = {
        "action": "draft", "scope": "bound", "service": "a", "profile": "b", "owner": "c",
        "message": "在不", "event": "5" * 64, "channel": "dm",
        "proof": proof("bound", "5" * 64, "在不", "manual"),
    }
    request = SimpleNamespace(is_disconnected=AsyncMock(return_value=False))
    monkeypatch.setattr(
        entry, "execute_compat_chat",
        AsyncMock(return_value={"execution_state": "queued", "run_id": "run_fixture"}),
    )
    monkeypatch.setattr(reception, "ack_reply", AsyncMock(return_value="收到，正在处理"))
    result = await reception.respond(request, {}, event)
    assert result["action"] == "send" and result["reply"] == "收到，正在处理"
    assert result["followup"] == event["event"]
    key = ("bound", "dm", event["event"])
    assert reception.exchange(key, "claim", reply=result["reply"])
    assert reception.exchange(key, "receipt", reply=result["reply"])
    monkeypatch.setattr(
        reception, "queued_dm_reply",
        lambda *a: {"action": "skip", "review": "执行或模型计量结果尚未确定，请核对原任务回执"},
    )
    wait = {"scope": "bound", "service": "a", "profile": "b", "owner": "c",
            "action": "followup_wait", "followup": event["event"]}
    followup = await reception.respond(request, {}, wait)
    assert followup["action"] == "followup" and "尚未确定" in followup["reply"]
    with closing(reception.connect()) as db:
        assert db.execute(
            "SELECT state, reply FROM followups WHERE scope=? AND event=?",
            ("bound", event["event"]),
        ).fetchone()[:2] == ("ready", followup["reply"])


def test_queued_dm_reply_accepts_projected_runtime_success(monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace
    import app.application.agent_orchestrator.run_repository as repo
    import app.application.ai_chat.queued_chat_delivery as delivery
    import app.application.agent_runtime.public_result as public_result
    import app.application.agent_runtime.chat as runtime_chat

    key = ("bound", "dm", "e" * 64)
    run = SimpleNamespace(
        run_id="run_x", user_id="1", message="好没有", status="completed", events=[],
        metadata={"runtime_context": {"turn_id": key[2], "conversation_id": "douyin-bound",
                                      "tenant_id": "1", "user_id": "1"}},
    )
    monkeypatch.setattr(repo, "get_agent_run_repository",
                        lambda: SimpleNamespace(get=lambda rid: run if rid == "run_x" else None))
    raw = {"ok": True, "success": None, "execution_state": "completed", "output": "在呢",
           "business_completed": False, "verified_operations": False, "runtime_completed": True}
    monkeypatch.setattr(delivery, "queued_delivery_result", lambda r, e: (raw, False))
    monkeypatch.setattr(public_result, "public_runtime_result", lambda v: v)
    monkeypatch.setattr(runtime_chat, "runtime_chat_payload",
                        lambda v, conversation_id="": {**v, "success": bool(v.get("ok")), "response": v.get("output", "")})
    monkeypatch.setattr(reception, "tenant_scope", lambda tid: nullcontext())
    assert reception.queued_dm_reply({"tenant_id": 1, "user_id": 1}, key, "好没有", "run_x") == "在呢"
    pending = dict(raw, requires_confirmation=True)
    monkeypatch.setattr(delivery, "queued_delivery_result", lambda r, e: (pending, False))
    skipped = reception.queued_dm_reply({"tenant_id": 1, "user_id": 1}, key, "好没有", "run_x")
    assert skipped["action"] == "skip" and "审批" in skipped["review"]
    run.status = "waiting_user"
    monkeypatch.setattr(delivery, "queued_delivery_result", lambda r, e: (None, False))
    waiting = reception.queued_dm_reply({"tenant_id": 1, "user_id": 1}, key, "好没有", "run_x")
    assert waiting["action"] == "skip" and "审批" in waiting["review"]


def test_stale_draft_is_released_and_pending_followups_are_listed(store):
    from contextlib import closing

    key = ("bound", "dm", "1" * 64)
    assert reception.exchange(key, "draft", "hi", "ack")
    with closing(reception.connect()) as db, db:
        db.execute("UPDATE replies SET stamp='2000-01-01T00:00:00+00:00'")
    assert reception.followup_create("bound", "2" * 64, "run_x", "任务")
    assert reception.followup_create("bound", "3" * 64, "run_y", "旧任务")
    with closing(reception.connect()) as db, db:
        db.execute(
            "UPDATE followups SET stamp='2000-01-01T00:00:00+00:00' WHERE scope=? AND event=?",
            ("bound", "3" * 64),
        )
    reception.release_stale_drafts("bound")
    assert reception.pending_followups("bound") == ["2" * 64]
    with closing(reception.connect()) as db:
        assert db.execute(
            "SELECT state FROM replies WHERE scope=? AND channel=? AND event=?", key
        ).fetchone()[0] == "review"
        assert db.execute(
            "SELECT state FROM followups WHERE scope=? AND event=?", ("bound", "3" * 64)
        ).fetchone()[0] == "expired"


def test_follow_number_accepts_ai_extracted_target_in_any_wording(store):
    from app.domain.douyin_follow import target_from_message
    message = "添加这个285553527这个是他抖音号"
    routed = {"action": "douyin_follow", "kind": "number", "target": "285553527", "check": False}
    assert target_from_message(routed, message) == ("number", "285553527")
    assert target_from_message(routed, "他的抖音号是285553527") == ("number", "285553527")
    assert target_from_message(routed, "关注 285553527") == ("number", "285553527")
    assert not target_from_message(routed, "添加这个123456这个是他抖音号")
    assert not target_from_message(routed, "关注 1285537")
    profile = {"action": "douyin_follow", "kind": "profile",
               "target": "https://www.douyin.com/user/this_is_a_profile?from=dm", "check": False}
    assert target_from_message(profile, "关注 https://www.douyin.com/user/this_is_a_profile?from=dm") == (
        "profile", "this_is_a_profile")


def test_expire_only_releases_matching_watching_run(store):
    from contextlib import closing
    key = ("bound", "dm", "7" * 64)
    assert reception.exchange(key, "admit", "hi")
    assert reception.exchange(key, "watch", reply="run_one")
    assert not reception.exchange(key, "expire", "超时", "run_other")
    assert reception.exchange(key, "expire", "超时", "run_one")
    with closing(reception.connect()) as db:
        assert db.execute(
            "SELECT state, reply FROM replies WHERE scope=? AND channel=? AND event=?", key
        ).fetchone() == ("review", "超时")


def test_reconcile_inbox_releases_stale_watching_rows(store):
    from contextlib import closing
    key = ("bound", "dm", "6" * 64)
    assert reception.exchange(key, "admit", "hi")
    assert reception.exchange(key, "watch", reply="run_stale")
    with closing(reception.connect()) as db, db:
        db.execute("UPDATE replies SET stamp='2000-01-01T00:00:00+00:00'")
    reception.reconcile_inbox({"tenant_id": "1", "user_id": "2"}, "bound")
    with closing(reception.connect()) as db:
        row = db.execute(
            "SELECT state, reply FROM replies WHERE scope=? AND channel=? AND event=?", key
        ).fetchone()
    assert row[0] == "review" and "超时" in row[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["comment", "guest"])
async def test_public_channel_never_opens_private_chat(monkeypatch, channel):
    from contextlib import nullcontext

    from app.application.agent_runtime import chat
    from app.application.ai_chat.compat import entry

    run = AsyncMock()
    monkeypatch.setattr(entry, "execute_compat_chat", run)
    monkeypatch.setattr(chat, "xiaox_admin", lambda context: True)
    monkeypatch.setattr(reception, "request_model_scope", lambda request: nullcontext())
    model = AsyncMock(
        return_value={"choices": [{"message": {"content": '{"action":"reply","reply":"你好"}'}}]}
    )
    monkeypatch.setattr(reception.PersonaLlmClient, "chat_completion", model)
    context = {
        "tenant_id": "1",
        "_actor_authorization": {},
        "recent_messages": [{"content": "private_text"}],
    }
    assert (
        await reception.owner_reply(None, context, "bound", channel, "a" * 64, "你好", [])
        == "你好"
    )
    assert "private_text" not in str(model.await_args)
    model.side_effect = [{}, model.return_value]
    assert await reception.owner_reply(None, context, "bound", channel, "b"*64, "你好", []) == "你好"
    assert model.await_count == 3
    model.side_effect = [{"choices": [{"message": {"content": '```json\n{"action":"reply","reply":"好的"}\n```'}}]}]
    assert await reception.owner_reply(None, context, "bound", channel, "d"*64, "你好", []) == "好的"
    model.side_effect = [{"choices": [{"message": {"content": "我是小X。"}}]}]
    assert await reception.owner_reply(None, context, "bound", channel, "e"*64, "你是谁做的", []) == "我是小X。"
    model.side_effect = [RuntimeError("gateway down")]
    assert await reception.owner_reply(None, context, "bound", channel, "f"*64, "在吗", []) is None
    model.side_effect = [{"choices": [{"message": {"content": '{"action":"enterprise"}'}}]}]
    assert await reception.owner_reply(None, context, "bound", channel, "c"*64, "查客户", []) is None
    run.assert_not_awaited()


@pytest.mark.asyncio
async def test_guest_visual_attachment_reaches_vision_model(monkeypatch):
    import base64
    import io
    from contextlib import nullcontext

    from PIL import Image

    from app.application.agent_runtime import chat

    monkeypatch.setattr(chat, "xiaox_admin", lambda context: True)
    monkeypatch.setattr(reception, "request_model_scope", lambda request: nullcontext())
    model = AsyncMock(
        return_value={"choices": [{"message": {"content": '{"action":"reply","reply":"蓝色方块"}'}}]}
    )
    monkeypatch.setattr(reception.PersonaLlmClient, "chat_completion", model)
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), "blue").save(buf, format="PNG")
    data_url = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
    reply = await reception.owner_reply(
        None,
        {"tenant_id": "1", "_actor_authorization": {}, "recent_messages": [{"content": "private"}]},
        "bound",
        "guest",
        "a" * 64,
        "[图片]",
        [],
        {"multimodal_attachments": [{"kind": "image", "data_url": data_url}]},
    )
    assert reply == "蓝色方块"
    sent = model.await_args.args[0]
    assert "真实画面" in sent[0]["content"]
    assert "private" not in str(sent)
    assert isinstance(sent[-1]["content"], list)
    assert any(
        isinstance(part, dict) and part.get("type") == "image_url"
        for part in sent[-1]["content"]
    )


@pytest.mark.asyncio
async def test_guest_generate_and_sticker_send_return_media(monkeypatch, tmp_path):
    import base64
    import io

    from PIL import Image

    from app.application import media_companion

    monkeypatch.setattr(media_companion, "get_app_data_dir", lambda: str(tmp_path))
    monkeypatch.setattr(
        media_companion,
        "generate_images",
        lambda context, prompt: (["data:image/png;base64,QUFBQQ=="], None),
    )
    context = {"tenant_id": "1", "_actor_authorization": {}}
    approval = {}
    reply = await reception.owner_reply(
        None, context, "bound", "guest", "e" * 64, "生成一张蓝色方块图片", [], approval
    )
    assert reply == "[图片]"
    assert approval["_outbox_media"] == "data:image/png;base64,QUFBQQ=="

    buf = io.BytesIO()
    Image.new("RGB", (32, 32), "green").save(buf, format="PNG")
    data_url = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
    saved = await reception.owner_reply(
        None,
        context,
        "bound",
        "guest",
        "f" * 64,
        "存表情包",
        [],
        {"multimodal_attachments": [{"kind": "image", "data_url": data_url}]},
    )
    assert "已存为表情包" in saved
    send_approval = {}
    sent = await reception.owner_reply(
        None, context, "bound", "guest", "a" * 64, "发表情包", [], send_approval
    )
    assert sent == "[图片]"
    assert send_approval["_outbox_media"].startswith("data:image/png;base64,")

    video_url = "data:video/mp4;base64," + base64.b64encode(b"\x00\x00\x00\x18ftypmp42").decode()
    saved_video = await reception.owner_reply(
        None,
        context,
        "bound",
        "guest",
        "b" * 64,
        "存视频",
        [],
        {"multimodal_attachments": [{"kind": "video", "data_url": video_url}]},
    )
    assert "已存为视频" in saved_video
    video_approval = {}
    sent_video = await reception.owner_reply(
        None, context, "bound", "guest", "c" * 64, "发视频", [], video_approval
    )
    assert sent_video == "[视频]"
    assert video_approval["_outbox_media"].startswith("data:video/mp4;base64,")


@pytest.mark.asyncio
async def test_guest_private_image_is_forwarded_to_owner_reply(store, monkeypatch):
    import json

    from app.fastapi_routes import xcmax_admin

    monkeypatch.setattr(
        xcmax_admin, "_market_admin_proxy", AsyncMock(return_value={"level": 5, "identity_id": "x"})
    )
    monkeypatch.setattr(reception, "account", lambda ctx: (("1", "2", "3"), "bound"))
    monkeypatch.setattr(
        reception.wallet,
        "browser_accounts",
        lambda scope, p: {"role": "接待账号" if p[0] == "self" else "本人账号"},
    )
    monkeypatch.setattr(reception.wallet, "chat_contacts", lambda *a: ["guest_slug"])
    monkeypatch.setattr("app.application.desktop_consent._host_key", lambda: b"fixture")
    data_url = "data:image/png;base64,AA=="
    media = json.dumps([data_url])
    event = {
        "action": "draft",
        "scope": "bound",
        "service": "a",
        "profile": "b",
        "owner": "c",
        "guest": "guest_slug",
        "message": "[图片]",
        "event": "9" * 64,
        "channel": "guest",
        "media": media,
    }
    digest = hashlib.sha256(media.encode()).hexdigest()
    payload = f"xcagi-inbox-v2:bound:guest:guest_slug:manual:{event['event']}:{digest}:{event['message']}"
    event["proof"] = hmac.digest(b"fixture", payload.encode(), "sha256").hex()
    captured = {}

    async def owner_reply(request, context, binding, channel, event_id, message, history, approval):
        captured.update(channel=channel, approval=approval)
        approval["_outbox_media"] = "data:image/png;base64,QUFBQQ=="
        return "[图片]"

    monkeypatch.setattr(reception, "owner_reply", owner_reply)
    request = SimpleNamespace(is_disconnected=AsyncMock(return_value=False))
    result = await reception.respond(request, {}, event)
    assert result["action"] == "send" and result["reply"] == "[图片]"
    assert result["media"] == "data:image/png;base64,QUFBQQ=="
    assert captured["channel"] == "guest"
    assert captured["approval"]["multimodal_attachments"] == [
        {"kind": "image", "data_url": data_url}
    ]


def proof(scope, event, message, mode):
    digest = hashlib.sha256(b"").hexdigest()
    body = f"xcagi-inbox-v2:{scope}:dm::{mode}:{event}:{digest}:{message}"
    return hmac.digest(b"fixture", body.encode(), "sha256").hex()


def test_private_approval_requires_the_original_author_event_and_message(monkeypatch):

    monkeypatch.setattr("app.application.desktop_consent._host_key", lambda: b"fixture")
    data = {"channel": "dm", "event": "a", "chat_approval_mode": "full"}
    assert not reception.inbox_approval(data, "binding", "hello")
    data["proof"] = proof("binding", "a", "hello", "full")
    assert reception.inbox_approval(data, "binding", "hello") == {"chat_approval_mode": "full"}
    assert reception.inbox_approval(dict(data, chat_approval_mode="auto"), "binding", "hello") is None
    assert not reception.inbox_approval(data, "other", "hello")
    assert not reception.inbox_approval(data, "binding", "changed")
    assert not reception.inbox_approval(dict(data, channel="comment"), "binding", "hello")
    assert not reception.inbox_approval(dict(data, event="b"), "binding", "hello")
    assert not reception.inbox_approval(dict(data, media="changed"), "binding", "hello")


def test_wallet_remembers_only_the_verified_public_profile(tmp_path, monkeypatch):
    wallet = reception.wallet
    monkeypatch.setattr(wallet, "_store_path", lambda: tmp_path / "binding.json")
    scope, site = ("tenant", "actor", "session"), "https://www.douyin.com"
    peer = "owner_profile_12345"
    wallet.save_browser_account(scope, site, "service", owner_profile=peer, owner_number="owner")
    binding = wallet.browser_reception_scope(scope)
    assert wallet.reception_profile(scope, binding) == peer
    state = wallet._read()
    state["browser_accounts"][wallet.evidence_hash(scope)][site].pop("profile")
    wallet._write(state)
    assert not wallet.reception_profile(scope, binding)
    with pytest.raises(PermissionError):
        wallet.reception_profile(scope, binding, verified=(peer, "wrong"))
    assert wallet.reception_profile(scope, binding, verified=(peer, "owner")) == peer
    assert wallet.browser_reception_scope(scope) == binding
    with pytest.raises(PermissionError):
        wallet.reception_profile(("tenant", "actor", "other"), binding)
    wallet.save_browser_account(scope, site, None)
    with pytest.raises(PermissionError):
        wallet.reception_profile(scope, binding)

def test_reception_releases_failed_task_without_replaying(store):
    key = ("binding", "dm", "b" * 64)
    assert reception.exchange(key, "admit", "hello")
    assert reception.exchange(key, "review")
    assert not reception.exchange(key, "admit", "hello")
    assert not reception.exchange(key, "complete", reply="late")
    assert "审批" in reception.task_reply({"requires_confirmation": True})
    assert "工具停止" in reception.task_reply({"execution_state": "blocked", "response": "工具停止"})
    assert "待核对" in reception.task_reply({"success": True, "requires_reconciliation": True})


@pytest.mark.asyncio
async def test_chat_contacts_scoped_to_pair_and_current_approval(store, tmp_path, monkeypatch):
    wallet = reception.wallet
    monkeypatch.setattr(wallet, "_store_path", lambda: tmp_path / "binding.json")
    scope, site = ("t", "u", "o"), "https://www.douyin.com"
    peer, friend = "owner_profile_12345", "chat_friend_123456"
    wallet.save_browser_account(scope, site, "service", owner_profile=peer, owner_number="owner")
    binding = wallet.browser_reception_scope(scope)
    monkeypatch.setattr(reception, "account", lambda ctx: (scope, binding))
    monkeypatch.setattr(reception, "primary_admin", lambda ctx: ctx.get("primary"))
    monkeypatch.setattr("app.application.desktop_consent.platform_level", AsyncMock(return_value=5))
    command = dict(action="contacts", scope=binding, operation="add", profile=friend)
    with pytest.raises(PermissionError):
        await reception.respond(None, {}, command)
    assert not wallet.chat_contacts(scope, binding)
    await reception.respond(None, {"primary": True}, command)
    assert wallet.chat_contacts(scope, binding) == [friend]
    with pytest.raises(ValueError):
        wallet.chat_contacts(scope, binding, "add", [peer])
    from app.domain.douyin_follow import chat_contacts_command

    ids = ["contact_example_01", "contact_example_02"]
    resolve = AsyncMock(return_value=ids)
    monkeypatch.setattr("app.application.tools.douyin_follow.resolve_contacts", resolve)
    monkeypatch.setattr("app.application.desktop_consent._host_key", lambda: b"fixture")
    actor = dict(primary=True)
    request = SimpleNamespace(is_disconnected=AsyncMock(return_value=False))
    event = dict(action="draft", channel="dm", event="a"*64, scope=binding, owner="owner",
                 service="service", profile=peer, message="添加聊天好友 示例甲、示例乙")
    assert (await reception.respond(request, actor, event))["action"] == "skip"
    event["proof"] = proof(binding, event["event"], event["message"], "manual")
    result = await reception.respond(request, actor, event)
    assert result["action"] == "send" and "新增 2 位" in result["reply"]
    assert wallet.chat_contacts(scope, binding) == [friend, *ids]
    assert (await reception.respond(request, actor, event))["reply"] == result["reply"]
    resolve.assert_awaited_once_with(actor, binding, ["示例甲", "示例乙"])
    resolve.return_value = ["", *ids]
    natural = chat_contacts_command("添加好友示例甲和示例乙")
    assert "新增 0 位，共 3 位" in await reception.manage_contacts(request, actor, binding, natural)
    resolve.return_value = ["contact_example_03", *ids]
    assert "未修改" in await reception.manage_contacts(request, actor, binding, natural)
    resolve.return_value = ["contact_example_03", ""]
    reply = await reception.manage_contacts(request, actor, binding, ("add", ["丙", "丁"]))
    assert "未修改" in reply and wallet.chat_contacts(scope, binding) == [friend, *ids]
    assert chat_contacts_command("把示例甲加到聊天好友") == ("add", ["示例甲"])
    assert chat_contacts_command("授权给他示例甲回消息啊") == ("add", ["示例甲"])
    for message in ("不要添加聊天好友 示例甲", "看一下能不能加一个关注里面的示例甲", "我的意思是让你可以回复他添加到聊天里面"):
        assert chat_contacts_command(message) == ("hint", [])
    wallet.save_browser_account(scope, site, "changed", owner_profile=peer, owner_number="owner")
    with pytest.raises(PermissionError):
        wallet.chat_contacts(scope, binding)
    assert not wallet.chat_contacts(scope, wallet.browser_reception_scope(scope))


@pytest.mark.asyncio
async def test_follow_uses_authenticated_browser_once_and_keeps_identity_in_current_turn(store, monkeypatch):
    import asyncio
    import json

    from app.application.tools import douyin_follow as follow
    from app.domain.douyin_follow import target_from_message
    from tests.test_application.test_direct_reply_lane import _body, _patch_answer
    from app.application.ai_chat.compat.direct_reply import direct_reply

    monkeypatch.setattr(reception, "account", lambda _: ((), "bound"))
    monkeypatch.setattr(follow, "_session", lambda _: "current")
    monkeypatch.setattr(follow, "_host_key", lambda: b"fixture")
    monkeypatch.setattr(follow, "primary_admin", lambda c: c.get("primary"))
    monkeypatch.setattr("app.infrastructure.auth.agent_mod_scope.primary_admin", follow.primary_admin)
    monkeypatch.setattr(follow, "platform_level", AsyncMock(return_value=5))
    target = "https://www.douyin.com/user/this_is_a_profile"
    command = dict(action="douyin_follow", kind="profile", target=target, check=False)
    message = "关注 " + target
    model = _patch_answer(monkeypatch, json.dumps(command))
    ctx = dict(primary=True, turn_id="one", chat_approval_mode="full")
    token = follow.local_admin_request.set(True)
    try:
        assert not target_from_message(command, "请关注另外一个人")
        assert target_from_message(command, message + " " + target) == ("profile", "this_is_a_profile")
        assert not target_from_message(dict(command, target="wrong123", kind="number"), "昵称 other")
        assert (await follow.execute(None, {}, message, command))[0] == "disabled"
        assert (await follow.execute(None, dict(ctx, chat_approval_mode="manual"), message, command))[0] == "manual"
        async def dispatch(context):
            waiting = asyncio.create_task(follow.receive(context, "bound", {"action": "follow_wait"}))
            await asyncio.sleep(0)
            task = asyncio.create_task(direct_reply(None, _body(message), context))
            request = await asyncio.wait_for(waiting, 2)
            assert request["signature"] == follow._sign(request["payload"])
            action = json.loads(request["payload"])
            assert action["target"] == "this_is_a_profile"
            assert not action["check"]
            current = json.dumps(dict(id=action["id"], state="followed", number="fixture"))
            result = dict(action="follow_result", result=current, signature=follow._sign(current, result=True))
            with pytest.raises(PermissionError):
                await follow.receive(context, "bound", dict(result, signature=request["signature"]))
            await follow.receive(context, "bound", result)
            return await task

        reply = await dispatch(ctx)
        assert reply["data"]["follow_status"] == "followed" and "重新打开主页" in reply["response"]
        assert not follow._calls
        model.assert_awaited()
        assert (await follow.execute(None, ctx, message, command))[0] == "offline"
        waiting = asyncio.create_task(follow.receive(ctx, "bound", {"action": "follow_wait"}))
        await asyncio.sleep(0)
        try:
            assert (await follow.execute(None, ctx, message, command))[0] == "followed"
            assert not waiting.done()
        finally:
            waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)
    finally:
        follow.local_admin_request.reset(token)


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
