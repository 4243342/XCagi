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
    run.assert_not_awaited()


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
async def test_chat_contacts_scoped_to_pair_and_current_approval(tmp_path, monkeypatch):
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
    wallet.save_browser_account(scope, site, "changed", owner_profile=peer, owner_number="owner")
    with pytest.raises(PermissionError):
        wallet.chat_contacts(scope, binding)
    assert not wallet.chat_contacts(scope, wallet.browser_reception_scope(scope))
