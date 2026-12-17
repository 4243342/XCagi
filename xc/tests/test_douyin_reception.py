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
    monkeypatch.setattr(reception, "account", lambda ctx: (("t", "u", "o"), "bound"))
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
    level.return_value["level"] = 5
    assert (await reception.respond(None, {}, data))["action"] == "listen"
    key = ("bound", "comment", "a" * 64)
    event = dict(data, action="draft", channel=key[1], event=key[2], message="hi")
    assert reception.exchange(key, "draft", "hi", "hello")
    assert reception.exchange(key, "claim", reply="hello")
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
