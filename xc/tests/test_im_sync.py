"""IM 消息漫游 + xcmax sync 协议扩展。"""

from __future__ import annotations

import sqlite3

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.application.im_app_service import (
    ENTERPRISE_DEDICATED_CS_DISPLAY_NAME,
    ENTERPRISE_DEDICATED_CS_USERNAME,
    ImApplicationService,
)
from app.db.models.im import ImConversation, ImConversationMember, ImMessage
from app.db.models.user import User
from app.domain.shared_services.xcmax_sync_service import (
    apply_inbox,
)


@pytest.fixture()
def im_db(tmp_path, monkeypatch: pytest.MonkeyPatch):
    sync_db = tmp_path / "xcmax_sync.db"
    monkeypatch.delenv("DATABASE_PATH", raising=False)
    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path))
    monkeypatch.setattr("app.db.xcmax_sync._db_path", None)

    db_file = tmp_path / "im_sync_test.db"
    engine = create_engine(f"sqlite:///{db_file}")
    User.__table__.create(engine, checkfirst=True)
    ImConversation.__table__.create(engine, checkfirst=True)
    ImConversationMember.__table__.create(engine, checkfirst=True)
    ImMessage.__table__.create(engine, checkfirst=True)
    Session = sessionmaker(bind=engine)
    session = Session()
    for uid, name in ((1, "alice"), (2, "bob")):
        session.add(
            User(
                id=uid,
                username=name,
                password="test",
                display_name=name,
                is_active=True,
            )
        )
    session.commit()
    yield session
    session.close()


@pytest.fixture(autouse=True)
def _reset_sync_path(monkeypatch: pytest.MonkeyPatch, tmp_path):
    monkeypatch.delenv("DATABASE_PATH", raising=False)
    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path))
    monkeypatch.setattr("app.db.xcmax_sync._db_path", None)


def test_sync_db_archives_incompatible_sidecar_and_recreates(tmp_path):
    db_path = tmp_path / "mod_dbs" / "xcmax_sync.db"
    db_path.parent.mkdir(parents=True)
    incompatible_bytes = b"encrypted-or-incompatible-sync-sidecar"
    db_path.write_bytes(incompatible_bytes)

    from app.db.xcmax_sync import SyncDb

    SyncDb()

    with sqlite3.connect(db_path) as conn:
        assert conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
    assert {"sync_changes", "sync_outbox", "sync_inbox", "sync_meta"} <= tables
    backups = list(db_path.parent.glob("xcmax_sync.db.incompatible-*.bak"))
    assert len(backups) == 1
    assert backups[0].read_bytes() == incompatible_bytes


def test_record_change_on_send_message(im_db):
    svc = ImApplicationService(im_db)
    conv = svc.get_or_create_direct(1, 2)
    result = svc.send_message(conv["id"], 1, "sync hello")
    from app.db.xcmax_sync import SyncDb

    changes = SyncDb().get_changes(since_cursor=0, limit=10)
    im_rows = [c for c in changes if c.get("entity_type") == "im_message"]
    assert im_rows, "send_message 应写入 im_message 变更"
    payload = im_rows[-1]["payload"]
    assert payload.get("conversation_id") == conv["id"]
    assert payload.get("body") == "sync hello"
    assert int((payload.get("meta") or {}).get("updated_at_ms") or 0) > 0
    assert result.get("updated_at_ms") == int((payload.get("meta") or {}).get("updated_at_ms") or 0)


def test_record_change_on_mark_read(im_db):
    svc = ImApplicationService(im_db)
    conv = svc.get_or_create_direct(1, 2)
    sent = svc.send_message(conv["id"], 1, "read me")
    msg_id = sent["message"]["id"]
    result = svc.mark_read(conv["id"], 2, msg_id)
    from app.db.xcmax_sync import SyncDb

    changes = SyncDb().get_changes(since_cursor=0, limit=20)
    read_rows = [c for c in changes if c.get("entity_type") == "im_read_state"]
    assert read_rows
    payload = read_rows[-1]["payload"]
    assert payload.get("conversation_id") == conv["id"]
    assert payload.get("user_id") == 2
    assert payload.get("last_read_message_id") == msg_id
    assert int((payload.get("meta") or {}).get("updated_at_ms") or 0) > 0
    assert result["last_read_message_id"] == msg_id


@pytest.mark.parametrize("status", ["pending", "sent", "failed", "missing"])
def test_read_replay_reuses_only_deliverable_or_sent_changes(im_db, status, monkeypatch):
    from app.db.xcmax_sync import SyncDb

    db = SyncDb()
    svc = ImApplicationService(im_db)
    conv = svc.get_or_create_direct(1, 2)["id"]
    first = svc.send_message(conv, 1, "first")["message"]["id"]
    second = svc.send_message(conv, 1, "second")["message"]["id"]
    ticks = iter(range(100, 110))
    monkeypatch.setattr(
        "app.domain.shared_services.xcmax_sync_service.utc_now_ms", lambda: next(ticks)
    )

    def reads():
        return [row for row in db.get_changes() if row["entity_type"] == "im_read_state"]

    svc.mark_read(conv, 2, second, record_sync=status != "missing")
    if status in ("sent", "failed"):
        item = next(row for row in db.get_pending_outbox() if row["entity_type"] == "im_read_state")
        if status == "sent":
            db.mark_outbox_sent(item["id"])
        else:
            db.mark_outbox_failed(item["id"], "offline", retry=False)
    svc.mark_read(conv, 2, second)
    svc.mark_read(conv, 2, first)
    assert len(reads()) == (2 if status == "failed" else 1)
    assert reads()[-1]["payload"]["last_read_message_id"] == second

    third = svc.send_message(conv, 1, "third")["message"]["id"]
    svc.mark_read(conv, 2, third)
    assert reads()[-1]["payload"]["last_read_message_id"] == third


def test_concurrent_read_replay_respects_origin_and_extra_fields(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    from app.db.xcmax_sync import SyncDb

    db = SyncDb()
    monkeypatch.setenv("XCMAX_NODE_ID", "host-a")

    def emit(tick, **extra):
        payload = {
            "conversation_id": 1,
            "user_id": 2,
            "last_read_message_id": 3,
            "meta": {"updated_at_ms": tick},
            **extra,
        }
        return db.append_change("im_read_state", "1:2", "update", payload, actor="2")

    with ThreadPoolExecutor(max_workers=4) as pool:
        ids = set(pool.map(emit, range(1, 17)))
    assert len(ids) == 1
    assert len(db.get_changes()) == 1
    assert len(db.get_pending_outbox()) == 1
    monkeypatch.setenv("XCMAX_NODE_ID", "host-b")
    other = emit(17)
    assert other not in ids
    assert emit(18) == other
    assert emit(19, tenant_id=5) != other
    assert emit(20) != other
    assert len(db.get_changes()) == 4


def test_list_contacts_includes_enterprise_dedicated_cs(im_db):
    svc = ImApplicationService(im_db)
    contacts = svc.list_contacts(1)

    cs = next((c for c in contacts if c.get("is_enterprise_dedicated_cs")), None)
    assert cs is not None
    assert cs["display_name"] == ENTERPRISE_DEDICATED_CS_DISPLAY_NAME
    assert cs["username"] == ENTERPRISE_DEDICATED_CS_USERNAME

    row = im_db.execute(
        select(User).where(User.username == ENTERPRISE_DEDICATED_CS_USERNAME)
    ).scalar_one()
    assert row.is_active is True
    assert row.role == "support"


def test_list_contacts_can_exclude_enterprise_dedicated_cs_for_admin_side(im_db):
    svc = ImApplicationService(im_db)
    svc.list_contacts(1)

    contacts = svc.list_contacts(1, include_enterprise_dedicated_cs=False)

    assert not any(c.get("is_enterprise_dedicated_cs") for c in contacts)
    assert not any(c.get("username") == ENTERPRISE_DEDICATED_CS_USERNAME for c in contacts)


def test_direct_conversation_with_enterprise_cs_is_pinned(im_db):
    svc = ImApplicationService(im_db)
    cs = next(c for c in svc.list_contacts(1) if c.get("is_enterprise_dedicated_cs"))
    conv = svc.get_or_create_direct(1, int(cs["id"]))

    conversations = svc.list_conversations(1)
    pinned = next(c for c in conversations if c["id"] == conv["id"])
    assert pinned["title"] == ENTERPRISE_DEDICATED_CS_DISPLAY_NAME
    assert pinned["is_enterprise_dedicated_cs"] is True


def test_list_conversations_can_exclude_enterprise_dedicated_cs_for_admin_side(im_db):
    svc = ImApplicationService(im_db)
    cs = next(c for c in svc.list_contacts(1) if c.get("is_enterprise_dedicated_cs"))
    conv = svc.get_or_create_direct(1, int(cs["id"]))

    conversations = svc.list_conversations(1, include_enterprise_dedicated_cs=False)

    assert not any(c["id"] == conv["id"] for c in conversations)
    assert not any(c.get("is_enterprise_dedicated_cs") for c in conversations)


def test_inbox_requires_locally_emitted_receipt_and_matching_host_fact(im_db, monkeypatch):
    from app.db.xcmax_sync import SyncDb

    db = SyncDb()
    monkeypatch.setattr("app.db.HostSessionLocal", sessionmaker(bind=im_db.get_bind()))
    svc = ImApplicationService(im_db)
    conversation = svc.get_or_create_direct(1, 2)
    sent = svc.send_message(conversation["id"], 1, "canonical")
    original = next(
        change
        for change in db.get_changes(limit=100)
        if change["entity_type"] == "im_message"
        and change["entity_id"] == str(sent["message"]["id"])
    )
    db.enqueue_inbox([original, original])
    assert apply_inbox() == {"applied": 2, "errors": 0, "conflicts": 0}
    other = {**original, "payload": {**original["payload"], "body": "unverified"}}
    db.enqueue_inbox([other])
    assert apply_inbox() == {"applied": 0, "errors": 1, "conflicts": 1}
    assert im_db.get(ImMessage, sent["message"]["id"]).body == "canonical"
    conflict = db.list_conflicts(10)[0]
    row = db.get_conflict(conflict["id"])
    import json

    assert json.loads(row["payload_json"]) == other["payload"]
    assert db.resolve_conflict(conflict["id"], applied=False)
    assert not db.resolve_conflict(conflict["id"], applied=True)

    # The outbox alone cannot confirm a business fact that has since changed.
    message = im_db.get(ImMessage, sent["message"]["id"])
    message.body = "host edit"
    im_db.commit()
    db.enqueue_inbox([original])
    assert apply_inbox() == {"applied": 0, "errors": 1, "conflicts": 1}
    assert im_db.get(ImMessage, message.id).body == "host edit"


def test_read_receipt_confirms_only_the_current_authoritative_cursor(im_db, monkeypatch):
    from app.db.xcmax_sync import SyncDb

    db = SyncDb()
    monkeypatch.setattr("app.db.HostSessionLocal", sessionmaker(bind=im_db.get_bind()))
    svc = ImApplicationService(im_db)
    conv = svc.get_or_create_direct(1, 2)["id"]
    first = svc.send_message(conv, 1, "first")["message"]["id"]
    svc.mark_read(conv, 2, first)
    receipt = next(
        change for change in db.get_changes() if change["entity_type"] == "im_read_state"
    )
    db.enqueue_inbox([receipt, receipt])
    assert apply_inbox() == {"applied": 2, "conflicts": 0, "errors": 0}

    second = svc.send_message(conv, 1, "second")["message"]["id"]
    svc.mark_read(conv, 2, second)
    db.enqueue_inbox([receipt])
    assert apply_inbox() == {"applied": 0, "conflicts": 1, "errors": 1}
    assert (
        im_db.scalar(
            select(ImConversationMember.last_read_message_id).where(
                ImConversationMember.conversation_id == conv, ImConversationMember.user_id == 2
            )
        )
        == second
    )


def test_named_node_receipts_reconcile_persisted_history_and_refuse_other_origins(
    im_db, monkeypatch
):
    from app.db.xcmax_sync import SyncDb, _get_conn
    from app.domain.shared_services.xcmax_sync_service import mobile_im_events

    monkeypatch.setenv("XCMAX_NODE_ID", "named-host")
    monkeypatch.setattr("app.db.HostSessionLocal", sessionmaker(bind=im_db.get_bind()))
    im = ImApplicationService(im_db)
    conversation = im.get_or_create_direct(1, 2)["id"]
    im.send_message(conversation, 1, "named receipt")
    db = SyncDb()
    original = db.get_changes()[0]
    assert original["origin_node"] == "named-host"
    assert db.get_pending_outbox()[0]["change_id"] == original["id"]
    db.enqueue_inbox([original])
    assert apply_inbox()["applied"] == 1
    assert [entry["origin_node"] for entry in mobile_im_events(db, 1, None, since=0)[0]] == [
        "named-host"
    ]
    with _get_conn() as conn:
        conn.execute("DELETE FROM sync_outbox WHERE change_id=?", (original["id"],))
        conn.commit()
    # Pre-upgrade named hosts persisted the change but did not create an outbox row.
    db.enqueue_inbox([original])
    assert apply_inbox()["applied"] == 1
    monkeypatch.setenv("XCMAX_NODE_ID", "another-host")
    db.enqueue_inbox([original])
    assert apply_inbox()["conflicts"] == 1
    assert mobile_im_events(db, 1, None, since=0)[0] == []


@pytest.mark.parametrize(
    ("stored", "incoming", "expected"),
    [
        (['{"v":0,"v":1}'], '{"v":1}', False),
        (['{"v":1}'], '{"v":0,"v":1}', False),
        (['{"v":NaN}'], '{"v":NaN}', False),
        (["[]"], "[]", False),
        (['{"v":1e999}'], '{"v":1e999}', False),
        (['{"v":"\\ud800"}'], '{"v":"\\ud800"}', False),
        (["{", '{"v":1}'], '{"v":1}', True),
        (['{"v":1,"x":2}'], '{"x":2,"v":1}', True),
        (['{"v":true}'], '{"v":1}', False),
        (['{"v":1}'], '{"v":2}', False),
    ],
)
def test_local_receipt_requires_unambiguous_objects(monkeypatch, stored, incoming, expected):
    from app.db.xcmax_sync import SyncDb, _get_conn

    monkeypatch.setenv("XCMAX_NODE_ID", "named-host")
    db = SyncDb()
    for raw in stored:
        change_id = db.append_change(
            "im_message", "7", "insert", {}, origin_node="named-host", enqueue_outbox=False
        )
        with _get_conn() as conn:
            conn.execute("UPDATE sync_changes SET payload_json=? WHERE id=?", (raw, change_id))
            conn.commit()

    row = {
        "entity_type": "im_message",
        "entity_id": "7",
        "operation": "insert",
        "payload_json": incoming,
    }
    assert db.matches_local_change(row) is expected
    with _get_conn() as conn:
        assert [
            result[0] for result in conn.execute("SELECT payload_json FROM sync_changes ORDER BY id")
        ] == stored
