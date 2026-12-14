"""Outbox delivery identity, concurrent ownership and restart recovery."""

from __future__ import annotations

import contextlib
import json
import sqlite3
from unittest.mock import MagicMock, patch

import pytest

from app.domain.shared_services.xcmax_sync_service import push_outbox
from tests.test_services.test_xcmax_sync_service import (
    _echo_delivery,
    _mock_http_opener,
    _shared_scope_push_0,
)


@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"delivery_ids": None},
        {"delivery_ids": []},
        {"delivery_ids": [None]},
        {"delivery_ids": ["invalid"]},
        {"delivery_ids": "unknown"},
    ],
)
def test_unidentified_success_stops_batch_without_replaying_or_overtaking(
    tmp_path, monkeypatch, extra
):
    from io import BytesIO

    from app.db import xcmax_sync

    path = tmp_path / "sync.db"
    monkeypatch.setattr(xcmax_sync, "_db_path", path)
    db = xcmax_sync.SyncDb()
    first = db.append_change("stock", "item", "insert", {"v": 1})
    db.append_change("stock", "item", "update", {"v": 2})
    other = db.append_change("stock", "other", "insert", {"v": 1})
    legacy = _mock_http_opener(
        BytesIO(json.dumps({"success": True, "received": 1, **extra}).encode())
    )
    with _shared_scope_push_0(legacy, db):
        assert push_outbox("127.0.0.1", 9999) == {"sent": 0, "failed": 1, "total_pending": 2}
    legacy.open.assert_called_once()
    assert not db.outbox_change_was_sent(first)
    with contextlib.closing(sqlite3.connect(path)) as conn:
        assert conn.execute(
            "SELECT status,retry_count FROM sync_outbox ORDER BY id"
        ).fetchall() == [("failed", 1), ("pending", 0), ("pending", 0)]

    restarted = xcmax_sync.SyncDb()
    assert [r["change_id"] for r in restarted.get_pending_outbox()] == [other]
    current = _mock_http_opener(side_effect=_echo_delivery)
    with _shared_scope_push_0(current, restarted):
        assert push_outbox("127.0.0.1", 9999) == {"sent": 1, "failed": 0, "total_pending": 1}
    current.open.assert_called_once()
    assert restarted.outbox_change_was_sent(other)
    assert restarted.get_status()["outbox_failed_count"] == 1
    assert restarted.get_status()["outbox_count"] == 1


def _push_while_sending(path):
    from filelock import Timeout

    from app.db import xcmax_sync

    xcmax_sync._db_path = path
    # A sender may own the batch but must never block unrelated business writes.
    with contextlib.closing(sqlite3.connect(path, timeout=0)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.rollback()
    xcmax_sync.SyncDb().append_change("stock", "new", "insert", {"v": 2})
    with (
        patch.object(xcmax_sync.SyncDb, "get_pending_outbox", side_effect=AssertionError),
        pytest.raises(Timeout),
    ):
        push_outbox("127.0.0.1", 9999)


def test_concurrent_process_cannot_capture_or_send_an_inflight_batch(
    tmp_path, monkeypatch, spawn_context
):
    from concurrent.futures import ProcessPoolExecutor
    from io import BytesIO

    from app.db import xcmax_sync

    path = tmp_path / "sync.db"
    monkeypatch.setattr(xcmax_sync, "_db_path", path)
    db = xcmax_sync.SyncDb()
    first = db.append_change("stock", "first", "insert", {"v": 1})

    def old_peer(request, **kwargs):
        assert json.loads(request.data)["entity_id"] == "first"
        with ProcessPoolExecutor(max_workers=1, mp_context=spawn_context) as pool:
            pool.submit(_push_while_sending, path).result(timeout=30)
        return BytesIO(b'{"success":true,"received":1}')

    opener = _mock_http_opener(side_effect=old_peer)
    with _shared_scope_push_0(opener, db):
        assert push_outbox("127.0.0.1", 9999) == {"sent": 0, "failed": 1, "total_pending": 1}
    opener.open.assert_called_once()
    assert not db.outbox_change_was_sent(first)
    assert [row["entity_id"] for row in db.get_pending_outbox()] == ["new"]
    with _shared_scope_push_0(_mock_http_opener(side_effect=_echo_delivery), db):
        assert push_outbox("127.0.0.1", 9999) == {"sent": 1, "failed": 0, "total_pending": 1}


@pytest.mark.parametrize(
    "alter",
    [
        "UPDATE sync_outbox SET status='failed' WHERE id=2",
        "UPDATE sync_outbox SET remote_host='other' WHERE id=2",
        "UPDATE sync_changes SET origin_node='other' WHERE id=2",
        """UPDATE sync_changes SET payload_json='{"v":true}' WHERE id=2""",
        """UPDATE sync_outbox SET payload_json='{"v":true}' WHERE id=2""",
        "UPDATE sync_outbox SET status='failed' WHERE id=1",
    ],
)
def test_changed_snapshot_before_post_is_not_sent_or_mutated(tmp_path, monkeypatch, alter):
    from app.db import xcmax_sync
    from app.domain.shared_services import xcmax_sync_service as service

    path = tmp_path / "sync.db"
    monkeypatch.setattr(xcmax_sync, "_db_path", path)
    db = xcmax_sync.SyncDb()
    db.append_change("stock", "item", "insert", {"v": 0})
    db.mark_outbox_sent(1)
    db.append_change("stock", "item", "update", {"v": 1})

    def prime(*args):
        with contextlib.closing(sqlite3.connect(path, timeout=0)) as conn, conn:
            conn.execute(alter)
        return ""

    post = MagicMock(side_effect=AssertionError)
    monkeypatch.setattr(service, "_prime_csrf_cookie", prime)
    monkeypatch.setattr(service, "_open_sync_request", post)
    assert push_outbox("127.0.0.1", 9999) == {"sent": 0, "failed": 1, "total_pending": 1}
    post.assert_not_called()
    with contextlib.closing(sqlite3.connect(path)) as conn:
        assert conn.execute(
            "SELECT sent_at,retry_count,last_error FROM sync_outbox WHERE id=2"
        ).fetchone() == (None, 0, None)


@pytest.mark.parametrize(
    "alter",
    [
        "UPDATE sync_outbox SET status='skipped'",
        "UPDATE sync_outbox SET status='failed'",
        "UPDATE sync_outbox SET remote_host='other'",
        "UPDATE sync_changes SET origin_node='other'",
        "UPDATE sync_changes SET entity_id='other'",
        """UPDATE sync_changes SET payload_json='{"v":true}'""",
        """UPDATE sync_outbox SET payload_json='{"v":true}'""",
        "UPDATE sync_meta SET value='1593cd97-4b1a-4c94-8ba5-c6f22a43a97c' "
        "WHERE key='outbox_delivery_namespace_v1'",
    ],
)
@pytest.mark.parametrize("success", [True, False])
def test_late_peer_reply_cannot_change_a_different_outbox_record(
    tmp_path, monkeypatch, alter, success
):
    import urllib.error

    from app.db import xcmax_sync

    path = tmp_path / "sync.db"
    monkeypatch.setattr(xcmax_sync, "_db_path", path)
    db = xcmax_sync.SyncDb()
    original = db.append_change("stock", "item", "insert", {"v": 1})
    expected = None

    def state(conn):
        return conn.execute(
            "SELECT status, sent_at, retry_count, last_error, payload_json FROM sync_outbox"
        ).fetchone()

    def peer(request, **kwargs):
        nonlocal expected
        with contextlib.closing(sqlite3.connect(path)) as conn, conn:
            conn.execute(alter)
            expected = state(conn)
        if not success:
            raise urllib.error.HTTPError("url", 409, "record conflict", {}, None)
        return _echo_delivery(request)

    with _shared_scope_push_0(_mock_http_opener(side_effect=peer), db):
        assert push_outbox("127.0.0.1", 9999) == {"sent": 0, "failed": 1, "total_pending": 1}
    assert not db.outbox_change_was_sent(original)
    with contextlib.closing(sqlite3.connect(path)) as conn:
        assert expected is not None and state(conn) == expected


def test_reconcile_two_sidecars_after_lost_ack_and_restart(tmp_path, monkeypatch):
    from app.db import xcmax_sync
    from app.domain.shared_services import xcmax_sync_service as service
    from scripts.sync_recovery_audit import reconcile

    source, peer = tmp_path / "source.db", tmp_path / "peer.db"
    monkeypatch.setattr(xcmax_sync, "_db_path", peer)
    xcmax_sync.SyncDb()
    with contextlib.closing(sqlite3.connect(peer)) as conn:
        conn.executescript(
            "CREATE TABLE effects (id INTEGER PRIMARY KEY);"
            "CREATE TRIGGER inserted AFTER INSERT ON sync_meta WHEN NEW.key='ecosystem:item' "
            "BEGIN INSERT INTO effects VALUES(NULL); END;"
        )
    monkeypatch.setattr(xcmax_sync, "_db_path", source)
    monkeypatch.setenv("XCMAX_NODE_ID", "source")
    xcmax_sync.SyncDb().append_change("ecosystem", "item", "sync", {"enabled": True})
    deliveries = []

    def receive(opener, request, **kwargs):
        message = json.loads(request.data)
        deliveries.append(message["delivery_id"])
        with monkeypatch.context() as destination:
            destination.setattr(xcmax_sync, "_db_path", peer)
            assert xcmax_sync.SyncDb().enqueue_inbox([message]) == 1
            assert service.apply_inbox()["applied"] == int(len(deliveries) == 1)
        if len(deliveries) == 1:
            raise TimeoutError("lost response after remote commit")
        return _echo_delivery(request)

    monkeypatch.setattr(service, "_prime_csrf_cookie", lambda *args: "")
    monkeypatch.setattr(service, "_open_sync_request", receive)
    assert push_outbox("127.0.0.1", 9999)["failed"] == 1
    before = reconcile(source, peer, "host", "")
    assert before["source_status_totals"] == {"pending": 1}
    assert before["page_counts"] == {"receipt_verified_applied": 1}
    monkeypatch.setenv("XCMAX_NODE_ID", "renamed-after-restart")
    assert push_outbox("127.0.0.1", 9999)["sent"] == 1
    assert len(deliveries) == 2 and deliveries[0] == deliveries[1]
    after = reconcile(source, peer, "host", "")
    assert after["source_status_totals"] == {"sent": 1}
    assert after["peer_sha256"] == before["peer_sha256"]
    assert after["business_verified"] is False
    with contextlib.closing(sqlite3.connect(peer)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM effects").fetchone() == (1,)


def test_bound_outbox_destination_is_not_overridden_by_current_host(tmp_path, monkeypatch):
    from app.db import xcmax_sync
    from app.domain.shared_services import xcmax_sync_service as service

    path = tmp_path / "sync.db"
    monkeypatch.setattr(xcmax_sync, "_db_path", path)
    db = xcmax_sync.SyncDb()
    db.append_change("stock", "item", "update", {"v": 1})
    with contextlib.closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("UPDATE sync_outbox SET remote_host='original.test'")
    original = db.get_pending_outbox()[0]
    peer = MagicMock()
    monkeypatch.setattr(service, "_open_sync_request", peer)
    assert push_outbox("other.test", 9999) == {"sent": 0, "failed": 1, "total_pending": 1}
    peer.assert_not_called()
    assert xcmax_sync.SyncDb().get_pending_outbox() == [original]
    monkeypatch.setenv("XCMAX_REMOTE_HOST", "original.test")
    monkeypatch.setattr(service, "_prime_csrf_cookie", lambda *args: "")
    monkeypatch.setattr(service, "_open_sync_request", lambda _, req, **kw: _echo_delivery(req))
    assert push_outbox()["sent"] == 1
