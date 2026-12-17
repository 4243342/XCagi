"""Physical SQLite checks for peer page replay and recovery across transactions."""

import json
import multiprocessing
import sqlite3
import threading
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app.db import xcmax_sync


def _change(number):
    return {"id": number, "entity_id": str(number), "entity_type": "stock", "payload": {"qty": 7}}


def _physical_state(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        ids = [r[0] for r in db.execute("SELECT entity_id FROM sync_inbox ORDER BY id")]
        cursor = db.execute("SELECT value FROM sync_meta WHERE key='remote_cursor'").fetchone()
    return ids, int(cursor[0]) if cursor else 0


@pytest.fixture
def store(tmp_path, monkeypatch):
    path = tmp_path / "peer.db"
    monkeypatch.setattr(xcmax_sync, "_db_path", path)
    return xcmax_sync.SyncDb(), path


def test_cursor_write_failure_rolls_back_inbox_before_retry(store):
    db, path = store
    page = [_change(1), _change(3)]
    with closing(sqlite3.connect(path)) as raw, raw:
        raw.execute(
            "CREATE TRIGGER unavailable BEFORE INSERT ON sync_meta "
            "WHEN NEW.key='remote_cursor' BEGIN SELECT RAISE(ABORT, 'cursor unavailable'); END"
        )
    with pytest.raises(sqlite3.IntegrityError, match="cursor unavailable"):
        db.store_pulled_changes(page)
    assert _physical_state(path) == ([], 0)
    with closing(sqlite3.connect(path)) as raw, raw:
        raw.execute("DROP TRIGGER unavailable")
    assert db.store_pulled_changes(page) == 2
    assert db.store_pulled_changes(page) == 0
    assert db.store_pulled_changes([_change(3), _change(5)]) == 1
    assert _physical_state(path) == (["1", "3", "5"], 5)
    assert db.enqueue_inbox([_change(1)]) == 1
    assert _physical_state(path) == (["1", "3", "5", "1"], 5)


@pytest.mark.parametrize("page", [[_change(1), _change(1)], [_change(3), _change(1)], [{}]])
def test_invalid_or_unordered_pages_leave_original_checkpoint(store, page):
    db, path = store
    with pytest.raises(ValueError):
        db.store_pulled_changes(page)
    assert _physical_state(path) == ([], 0)


def _init_barrier(barrier):
    # Both spawned workers must reach the real SQLite operation together.
    # Pass a shared synchronization primitive at spawn, without a third server process.
    global _start_barrier
    _start_barrier = barrier


def _worker(path):
    xcmax_sync._db_path = path
    db = xcmax_sync.SyncDb()
    _start_barrier.wait(timeout=20)
    return db.store_pulled_changes([_change(1), _change(4)])


def test_two_processes_commit_same_received_page_once(store):
    _, path = store
    ctx = multiprocessing.get_context("spawn")
    with ProcessPoolExecutor(
        max_workers=2, mp_context=ctx, initializer=_init_barrier, initargs=(ctx.Barrier(2),)
    ) as workers:
        futures = [workers.submit(_worker, path) for _ in range(2)]
        assert sorted(f.result(timeout=30) for f in futures) == [0, 2]
    assert _physical_state(path) == (["1", "4"], 4)


def test_remote_pull_rejects_unconfirmed_pages_and_replays_after_recovery(store):
    from app.domain.shared_services.xcmax_sync_service import pull_from_remote

    db, path = store
    assert db.store_pulled_changes([_change(1)]) == 1
    responses = [
        (503, b"unavailable"),
        (403, b"denied"),
        (200, b"not json"),
        (200, b'{"success":false,"data":[]}'),
        (200, b'{"success":true,"data":[],"note":"unavailable"}'),
        (200, b'{"success":true,"data":{}}'),
        (200, b'{"data":[]}'),
        (200, b'{"success":true,"data":[]}'),
        (200, json.dumps({"success": True, "data": [_change(3)]}).encode()),
        (200, json.dumps({"success": True, "data": [_change(3)]}).encode()),
    ]
    requests = []

    class Peer(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            status, body = responses.pop(0)
            self.send_response(status)
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Peer) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            for _ in range(7):
                result = pull_from_remote("127.0.0.1", server.server_port)
                assert result["pulled"] == 0
                assert "error" in result
                assert _physical_state(path) == (["1"], 1)
            result = pull_from_remote("127.0.0.1", server.server_port)
            assert result == {"pulled": 0, "since_cursor": 1}
            assert _physical_state(path) == (["1"], 1)
            assert pull_from_remote("127.0.0.1", server.server_port)["pulled"] == 1
            assert _physical_state(path) == (["1", "3"], 3)
            assert pull_from_remote("127.0.0.1", server.server_port, since_cursor=1)["pulled"] == 0
            assert _physical_state(path) == (["1", "3"], 3)
            assert all("since_cursor=1" in request for request in requests)
        finally:
            server.shutdown()
            worker.join()


def test_push_identity_survives_reopen_and_distinct_identical_events(store, monkeypatch):
    db, _ = store
    monkeypatch.setenv("XCMAX_NODE_ID", "source-a")
    db.append_change("ecosystem", "same", "sync", {"enabled": True})
    db.append_change("ecosystem", "same", "sync", {"enabled": True})
    original = db.get_pending_outbox()[0]
    monkeypatch.setenv("XCMAX_NODE_ID", "renamed-after-enqueue")
    assert xcmax_sync.SyncDb().get_pending_outbox()[0]["delivery_id"] == original["delivery_id"]
    assert xcmax_sync.SyncDb().get_pending_outbox()[0]["delivery_origin"] == "source-a"
    db.mark_outbox_sent(original["id"])
    assert db.get_pending_outbox()[0]["delivery_id"] != original["delivery_id"]


def test_pushed_batch_replay_and_content_conflict_are_atomic(store):
    from uuid import uuid4

    db, path = store
    event = {
        "delivery_id": str(uuid4()),
        "entity_type": "ecosystem",
        "entity_id": "same",
        "origin_node": "node",
        "payload": {"enabled": True},
    }
    distinct = {**event, "delivery_id": str(uuid4())}
    assert db.enqueue_inbox([event, event, distinct]) == 3
    assert xcmax_sync.SyncDb().enqueue_inbox([event, distinct]) == 2
    changed = {**event, "payload": {"enabled": False}}
    with pytest.raises(xcmax_sync.DeliveryConflict, match="收件记录 1"):
        db.enqueue_inbox([{**event, "delivery_id": str(uuid4())}, changed])
    with pytest.raises(xcmax_sync.InvalidDeliveryId):
        db.enqueue_inbox([{**event, "delivery_id": ""}])
    assert db.enqueue_inbox([{**event, "origin_node": "another-peer"}]) == 1
    legacy = {k: v for k, v in event.items() if k != "delivery_id"}
    assert db.enqueue_inbox([legacy, legacy]) == 2
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("select count(*) from sync_push_receipts").fetchone()[0] == 3
    assert _physical_state(path) == (["same"] * 5, 0)


def test_restarted_consumer_retains_unconfirmed_nonreplayable_effect(store, monkeypatch):
    from unittest.mock import Mock

    from app.domain.shared_services import xcmax_sync_service as svc

    db, _ = store
    db.enqueue_inbox([{"entity_type": "synthetic_effect", "entity_id": "same", "payload": {}}])
    assert db.begin_inbox_effect(1)
    apply = Mock()
    monkeypatch.setitem(svc._ENTITY_APPLIERS, "synthetic_effect", apply)
    assert svc.apply_inbox() == {"applied": 0, "errors": 1, "conflicts": 1}
    assert "前次应用中断" in db.list_conflicts(1)[0]["conflict_note"]
    apply.assert_not_called()


def _push_worker(path, event):
    from app.domain.shared_services.xcmax_sync_service import apply_inbox

    xcmax_sync._db_path = path
    db = xcmax_sync.SyncDb()
    _start_barrier.wait(timeout=20)
    acknowledged = db.enqueue_inbox([event])
    return acknowledged, apply_inbox()["applied"]


def test_two_push_consumers_replay_one_business_effect(store):
    from uuid import uuid4

    _, path = store
    event = {
        "entity_type": "ecosystem",
        "entity_id": "probe",
        "delivery_id": str(uuid4()),
        "payload": {"enabled": True},
        "origin_node": "peer",
    }
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(
            "CREATE TABLE observed_writes (id INTEGER PRIMARY KEY);"
            "CREATE TRIGGER writes AFTER INSERT ON sync_meta WHEN NEW.key='ecosystem:probe' "
            "BEGIN INSERT INTO observed_writes VALUES (NULL); END;"
        )
    ctx = multiprocessing.get_context("spawn")
    with ProcessPoolExecutor(
        max_workers=2, mp_context=ctx, initializer=_init_barrier, initargs=(ctx.Barrier(2),)
    ) as pool:
        workers = [pool.submit(_push_worker, path, event) for _ in range(2)]
        assert sorted(worker.result(timeout=30) for worker in workers) == [(1, 0), (1, 1)]
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT status FROM sync_inbox").fetchall() == [("applied",)]
        assert conn.execute("SELECT count(*) FROM observed_writes").fetchone() == (1,)


def test_mismatched_echoed_id_keeps_outbox_pending(store, monkeypatch):
    from io import BytesIO
    from uuid import uuid4

    from app.domain.shared_services import xcmax_sync_service as service

    db, _ = store
    db.append_change("ecosystem", "same", "sync", {"enabled": True})
    event_id = db.get_pending_outbox()[0]["delivery_id"]
    echoed = str(uuid4())

    def peer(opener, request, *, timeout):
        if request.get_method() == "GET":
            return BytesIO(b"{}")
        assert json.loads(request.data)["delivery_id"] == event_id
        return BytesIO(
            json.dumps({"success": True, "received": 1, "delivery_ids": [echoed]}).encode()
        )

    monkeypatch.setattr(service, "_open_sync_request", peer)
    assert service.push_outbox(remote_host="127.0.0.1", remote_port=9999)["sent"] == 0
    assert db.get_pending_outbox()[0]["delivery_id"] == event_id
    echoed = event_id
    assert service.push_outbox(remote_host="127.0.0.1", remote_port=9999)["sent"] == 1


@pytest.mark.parametrize(
    "invalid",
    ["{", "", "null", "[]", "false", "1", '"string"', pytest.param("[" * 2000, id="deep")],
)
def test_corrupt_source_page_cannot_publish_a_substitute_payload(store, invalid):
    db, path = store
    for number in range(3):
        db.append_change("stock", str(number), "sync", {"qty": number})
    with closing(sqlite3.connect(path)) as raw, raw:
        raw.execute("UPDATE sync_changes SET payload_json=? WHERE id=2", (invalid,))
    assert db.get_changes(limit=1)[0]["payload"] == {"qty": 0}
    with pytest.raises(ValueError, match="invalid sync change payload"):
        db.get_changes()
    with closing(sqlite3.connect(path)) as raw, raw:
        assert raw.execute("SELECT payload_json FROM sync_changes WHERE id=2").fetchone() == (
            invalid,
        )
        raw.execute("UPDATE sync_changes SET payload_json='{}' WHERE id=2")
    page = xcmax_sync.SyncDb().get_changes()
    assert [row["payload"] for row in page] == [{"qty": 0}, {}, {"qty": 2}]


@pytest.mark.parametrize("invalid", [None, False, [], [1], 0, "text"])
def test_invalid_peer_payload_cannot_advance_past_unapplied_change(store, invalid):
    db, path = store
    assert db.store_pulled_changes([_change(1)]) == 1
    with pytest.raises(ValueError, match="invalid sync change payload"):
        db.store_pulled_changes([_change(2), {**_change(3), "payload": invalid}, _change(4)])
    assert _physical_state(path) == (["1"], 1)
    page = [_change(2), {**_change(3), "payload": {}}, _change(4)]
    assert xcmax_sync.SyncDb().store_pulled_changes(page) == 3
    assert db.store_pulled_changes(page) == 0
    assert _physical_state(path) == (["1", "2", "3", "4"], 4)


@pytest.mark.parametrize(
    "body",
    [
        b'{"success":false,"success":true,"data":[{"id":2}]}',
        b'{"success":true,"data":[{"id":2,"payload":{"qty":8,"qty":2}}]}',
        b'{"success":true,"data":[{"id":2,"payload":{"qty":1e999}}]}',
        b'{"success":true,"data":[{"id":2,"payload":{"name":"\xff"}}]}',
        b'{"success":true,"data":[{"id":2}]}'.ljust(512 * 1024) + b"x",
    ],
    ids=["contradictory", "duplicate", "nonfinite", "invalid-utf8", "truncated"],
)
def test_changed_peer_page_cannot_advance_cursor(store, monkeypatch, body):
    from io import BytesIO

    from app.domain.shared_services import xcmax_sync_service as svc

    db, path = store
    assert db.store_pulled_changes([_change(1)]) == 1
    replies = iter([body, json.dumps({"success": True, "data": [_change(2)]}).encode()])
    monkeypatch.setattr(svc, "_open_sync_request", lambda *a, **k: BytesIO(next(replies)))
    result = svc.pull_from_remote("127.0.0.1", 9999)
    assert result["pulled"] == 0 and result.get("error")
    assert _physical_state(path) == (["1"], 1)
    assert svc.pull_from_remote("127.0.0.1", 9999)["pulled"] == 1
    assert _physical_state(path) == (["1", "2"], 2)


@pytest.mark.parametrize(
    "body",
    [
        b'{"success":false,"success":true,"received":1}',
        b'{"success":true,"received":0,"received":1}',
        b'{"success":true,"received":1}'.ljust(64 * 1024) + b"x",
    ],
    ids=["success", "received", "truncated"],
)
def test_ambiguous_ack_keeps_original_delivery(store, monkeypatch, body):
    from io import BytesIO

    from app.domain.shared_services import xcmax_sync_service as svc

    db, _ = store
    db.append_change("ecosystem", "same", "sync", {"enabled": True})
    original = db.get_pending_outbox()[0]
    monkeypatch.setattr(svc, "_prime_csrf_cookie", lambda *a: "")
    monkeypatch.setattr(svc, "_open_sync_request", lambda *a, **k: BytesIO(body))
    result = svc.push_outbox("127.0.0.1", 9999)
    assert result["sent"] == 0 and result["failed"] == 1
    assert xcmax_sync.SyncDb().get_pending_outbox()[0] == original


@pytest.mark.parametrize(
    "raw", ["", '{"qty":1,"qty":2}', '{"qty":NaN}', '{"qty":1e999}', r'{"s":"\ud800"}']
)
def test_invalid_inbox_original_cannot_reach_applier(store, monkeypatch, raw):
    from unittest.mock import Mock

    from app.domain.shared_services import xcmax_sync_service as svc

    db, path = store
    apply = Mock(return_value=None)
    monkeypatch.setitem(svc._ENTITY_APPLIERS, "stock", apply)
    db.enqueue_inbox([_change(1), _change(2)])
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("UPDATE sync_inbox SET payload_json=? WHERE id=1", (raw,))
    assert svc.apply_inbox() == {"applied": 1, "errors": 1, "conflicts": 1}
    apply.assert_called_once()
    assert apply.call_args.args[0]["entity_id"] == "2"
    assert xcmax_sync.SyncDb().get_conflict(1)["payload_json"] == raw


@pytest.mark.parametrize(
    "alter",
    [
        "DELETE FROM sync_inbox",
        "UPDATE sync_inbox SET origin_node='other'",
        "UPDATE sync_inbox SET entity_type='other'",
        "UPDATE sync_inbox SET entity_id='other'",
        "UPDATE sync_inbox SET operation='delete'",
        """UPDATE sync_inbox SET payload_json='{"v":true}'""",
        """UPDATE sync_inbox SET payload_json='{"v":2,"v":1}'""",
    ],
)
def test_replay_requires_matching_durable_inbox(store, alter):
    from uuid import uuid4

    db, path = store
    event = {**_change(1), "delivery_id": str(uuid4()), "origin_node": "peer", "payload": {"v": 1}}
    assert db.enqueue_inbox([event]) == 1
    with closing(sqlite3.connect(path)) as raw, raw:
        raw.execute(alter)
    before = _physical_state(path)
    with pytest.raises(xcmax_sync.DeliveryConflict, match="收件记录 1"):
        xcmax_sync.SyncDb().enqueue_inbox([{**event, "delivery_id": str(uuid4())}, event])
    assert _physical_state(path) == before
    with closing(sqlite3.connect(path)) as raw:
        assert raw.execute("SELECT inbox_id FROM sync_push_receipts").fetchall() == [(1,)]


@pytest.mark.parametrize(
    "alter",
    [
        "DELETE FROM sync_changes WHERE id=1",
        "UPDATE sync_changes SET origin_node=' ' WHERE id=1",
        "UPDATE sync_changes SET entity_type='other' WHERE id=1",
        "UPDATE sync_changes SET entity_id='other' WHERE id=1",
        "UPDATE sync_changes SET operation='delete' WHERE id=1",
        "UPDATE sync_outbox SET entity_id='other' WHERE id=1",
        "UPDATE sync_outbox SET entity_type='other' WHERE id=1",
        """UPDATE sync_outbox SET payload_json='{"v":true}' WHERE id=1""",
        """UPDATE sync_changes SET payload_json='{"v":2,"v":1}' WHERE id=1""",
    ],
)
def test_pending_delivery_requires_matching_original_change(store, alter, monkeypatch):
    db, path = store
    monkeypatch.setenv("XCMAX_NODE_ID", "peer")
    db.append_change("stock", "blocked", "sync", {"v": 1})
    db.append_change("stock", "blocked", "sync", {"v": 2})
    db.append_change("stock", "healthy", "sync", {"a": 1, "b": 2})
    original = db.get_pending_outbox()[0]
    with closing(sqlite3.connect(path)) as raw, raw:
        raw.execute("PRAGMA foreign_keys=OFF")
        raw.execute(alter)
        raw.execute("""UPDATE sync_outbox SET payload_json='{"b":2,"a":1}' WHERE id=3""")
    monkeypatch.setenv("XCMAX_NODE_ID", "renamed")
    blocked, healthy = xcmax_sync.SyncDb().get_pending_outbox()
    assert blocked["delivery_id"] == original["delivery_id"]
    assert blocked["payload"] is None
    assert healthy["delivery_origin"] == "peer"
    assert healthy["payload"] == {"a": 1, "b": 2}


@pytest.mark.parametrize("direction", ["push", "pull"])
@pytest.mark.parametrize("framing", ["length", "chunked", "complete", "complete-chunked"])
def test_incomplete_response_cannot_confirm_sync(store, monkeypatch, direction, framing):
    from app.domain.shared_services.xcmax_sync_service import pull_from_remote, push_outbox

    monkeypatch.delenv("XCMAX_SYNC_SHARED_SECRET", raising=False)
    db, path = store
    db.append_change("stock", "1", "insert", {"qty": 7})
    db.append_change("stock", "2", "insert", {"qty": 8})
    original = [r["delivery_id"] for r in db.get_pending_outbox()]
    assert len(original) == 2
    deliveries = []
    cursors = []
    broken = framing in {"length", "chunked"}

    class Peer(BaseHTTPRequestHandler):
        def respond(self, obj):
            raw = json.dumps(obj).encode()
            self.send_response(200)
            if framing.endswith("chunked"):
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                self.wfile.write(f"{len(raw):x}\r\n".encode() + raw + b"\r\n")
                if not broken:
                    self.wfile.write(b"0\r\n\r\n")
                return
            self.send_header("Content-Length", str(len(raw) + int(broken)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if self.path == "/api/health":
                self.send_response(204)
                self.end_headers()
                return
            cursors.append(self.path)
            self.respond({"success": True, "data": [_change(3)]})

        def do_POST(self):
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            deliveries.append(data["delivery_id"])
            self.respond({"success": True, "received": 1, "delivery_ids": deliveries[-1:]})

    with ThreadingHTTPServer(("127.0.0.1", 0), Peer) as server:
        worker = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        worker.start()
        peer = ("127.0.0.1", server.server_port)
        try:
            if direction == "push":
                if broken:
                    assert push_outbox(*peer) == {"sent": 0, "failed": 1, "total_pending": 2}
                    assert deliveries == original[:1]
                    assert {r["delivery_id"] for r in db.get_pending_outbox()} == set(original)
                broken = False
                assert push_outbox(*peer)["sent"] == 2
                assert sorted(deliveries[-2:]) == sorted(original)
                assert not db.get_pending_outbox()
            else:
                if broken:
                    result = pull_from_remote(*peer)
                    assert result["pulled"] == 0 and "error" in result
                    assert _physical_state(path) == ([], 0)
                broken = False
                assert pull_from_remote(*peer)["pulled"] == 1
                assert _physical_state(path) == (["3"], 3)
                assert all("since_cursor=0" in url for url in cursors)
        finally:
            server.shutdown()
            worker.join()


def test_incomplete_health_probe_does_not_consume_pending_rows(store, monkeypatch):
    from http.client import IncompleteRead
    from unittest.mock import MagicMock

    from app.domain.shared_services import xcmax_sync_service as service

    db, _ = store
    db.append_change("stock", "1", "insert", {"qty": 7})
    original = db.get_pending_outbox()[0]["delivery_id"]
    probe = MagicMock()
    probe.__enter__.return_value.read.side_effect = IncompleteRead(b"")
    request = MagicMock(side_effect=[probe, TimeoutError()])
    monkeypatch.setattr(service, "_open_sync_request", request)
    assert service.push_outbox("127.0.0.1", 9999) == {"sent": 0, "failed": 1, "total_pending": 1}
    assert request.call_count == 2
    assert db.get_pending_outbox()[0]["delivery_id"] == original


@pytest.mark.parametrize(
    "payload",
    [
        None,
        False,
        [],
        0,
        "text",
        {"x": float("nan")},
        {"x": float("inf")},
        {"x": "\ud800"},
    ],
)
def test_identified_push_rejects_unreplayable_payload_before_ack(store, payload):
    from uuid import uuid4

    db, path = store
    event = {
        "delivery_id": str(uuid4()),
        "entity_type": "ecosystem",
        "entity_id": "sample",
        "origin_node": "peer",
        "payload": {"enabled": True},
    }
    assert db.enqueue_inbox([event]) == 1
    with pytest.raises(xcmax_sync.InvalidDeliveryPayload, match="invalid sync change payload"):
        db.enqueue_inbox(
            [
                {**event, "delivery_id": str(uuid4()), "entity_id": "valid-first"},
                {**event, "delivery_id": str(uuid4()), "payload": payload},
            ]
        )
    assert _physical_state(path) == (["sample"], 0)
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT count(*) FROM sync_push_receipts").fetchone() == (1,)
    assert xcmax_sync.SyncDb().enqueue_inbox([event]) == 1
    assert _physical_state(path) == (["sample"], 0)


def test_identified_push_omitted_payload_remains_replayable(store):
    from uuid import uuid4

    db, path = store
    event = {
        "delivery_id": str(uuid4()),
        "entity_type": "ecosystem",
        "entity_id": "sample",
        "origin_node": "peer",
    }
    assert db.enqueue_inbox([event]) == 1
    assert xcmax_sync.SyncDb().enqueue_inbox([event]) == 1
    assert _physical_state(path) == (["sample"], 0)
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT payload_json FROM sync_inbox").fetchall() == [("{}",)]
        assert conn.execute("SELECT count(*) FROM sync_push_receipts").fetchone() == (1,)


@pytest.mark.parametrize("direction", ["push", "pull"])
@pytest.mark.parametrize("framing", ["status", "version", "header", "chunk_size", "trailer"])
def test_invalid_http_response_preserves_sync_state(store, monkeypatch, direction, framing):
    from app.domain.shared_services.xcmax_sync_service import pull_from_remote, push_outbox

    monkeypatch.delenv("XCMAX_SYNC_SHARED_SECRET", raising=False)
    db, path = store
    db.append_change("stock", "1", "insert", {"qty": 7})
    db.append_change("stock", "2", "insert", {"qty": 8})
    original = [row["delivery_id"] for row in db.get_pending_outbox()]
    assert len(original) == 2
    chunk_header = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
    invalid = {
        "chunk_size": chunk_header + b"1;" + b"x" * 66000 + b"\r\n",
        "trailer": chunk_header + b"2\r\n{}\r\n0\r\nX: " + b"x" * 66000 + b"\r\n\r\n",
        "status": b"NOT HTTP\r\n\r\n",
        "version": b"HTTP/9.9 200 OK\r\n\r\n",
        "header": b"HTTP/1.1 200 OK\r\nX-Fill: " + b"x" * 66000 + b"\r\n\r\n",
    }[framing]
    broken = True
    deliveries = []

    class Peer(BaseHTTPRequestHandler):
        def respond(self, obj):
            if broken:
                self.wfile.write(invalid)
                return
            raw = json.dumps(obj).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if self.path == "/api/health":
                self.send_response(204)
                self.end_headers()
                return
            self.respond({"success": True, "data": [_change(3)]})

        def do_POST(self):
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            deliveries.append(data["delivery_id"])
            self.respond({"success": True, "received": 1, "delivery_ids": deliveries[-1:]})

    with ThreadingHTTPServer(("127.0.0.1", 0), Peer) as server:
        worker = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        worker.start()
        peer = ("127.0.0.1", server.server_port)
        try:
            if direction == "push":
                assert push_outbox(*peer) == {"sent": 0, "failed": 1, "total_pending": 2}
                assert deliveries == original[:1]
                assert {row["delivery_id"] for row in db.get_pending_outbox()} == set(original)
                broken = False
                assert push_outbox(*peer)["sent"] == 2
                assert sorted(deliveries[-2:]) == sorted(original)
                assert not db.get_pending_outbox()
            else:
                result = pull_from_remote(*peer)
                assert result == {"pulled": 0, "error": "invalid sync HTTP response"}
                assert _physical_state(path) == ([], 0)
                broken = False
                assert pull_from_remote(*peer)["pulled"] == 1
                assert _physical_state(path) == (["3"], 3)
        finally:
            server.shutdown()
            worker.join()


@pytest.mark.parametrize("line_type", ["chunk size", "trailer line"])
def test_overlong_health_probe_does_not_consume_pending_rows(store, monkeypatch, line_type):
    from http.client import LineTooLong
    from unittest.mock import MagicMock

    from app.domain.shared_services import xcmax_sync_service as service

    db, _ = store
    db.append_change("stock", "1", "insert", {"qty": 7})
    original = db.get_pending_outbox()[0]["delivery_id"]
    probe = MagicMock()
    probe.__enter__.return_value.read.side_effect = LineTooLong(line_type)
    request = MagicMock(side_effect=[probe, TimeoutError()])
    monkeypatch.setattr(service, "_open_sync_request", request)
    assert service.push_outbox("127.0.0.1", 9999) == {"sent": 0, "failed": 1, "total_pending": 1}
    assert request.call_count == 2
    assert db.get_pending_outbox()[0]["delivery_id"] == original


@pytest.mark.parametrize("direction", ["push", "pull"])
@pytest.mark.parametrize("failure", ["network-down", "network-unreachable", "tls"])
def test_response_transport_failure_preserves_sync_state(store, monkeypatch, direction, failure):
    import errno
    import ssl
    from unittest.mock import MagicMock

    from app.domain.shared_services import xcmax_sync_service as service

    db, path = store
    db.append_change("stock", "1", "insert", {"qty": 7})
    db.append_change("stock", "2", "insert", {"qty": 8})
    original = {row["delivery_id"] for row in db.get_pending_outbox()}
    assert len(original) == 2
    errors = {
        "network-down": OSError(errno.ENETDOWN, "network down"),
        "network-unreachable": OSError(errno.ENETUNREACH, "network unreachable"),
        "tls": ssl.SSLError("TLS read failed"),
    }
    response = MagicMock()
    response.__enter__.return_value.length = None
    response.__enter__.return_value.read.side_effect = errors[failure]
    request = MagicMock(side_effect=[response, AssertionError("unexpected second request")])
    monkeypatch.setattr(service, "_open_sync_request", request)
    monkeypatch.setattr(service, "_prime_csrf_cookie", lambda *args: "")
    if direction == "push":
        assert service.push_outbox("127.0.0.1", 9999) == {
            "sent": 0,
            "failed": 1,
            "total_pending": 2,
        }
    else:
        result = service.pull_from_remote("127.0.0.1", 9999)
        assert result["pulled"] == 0 and "error" in result
        assert _physical_state(path) == ([], 0)
    assert request.call_count == 1
    assert {row["delivery_id"] for row in db.get_pending_outbox()} == original


@pytest.mark.parametrize("direction", ["push", "pull"])
@pytest.mark.parametrize("failure", ["network-down", "network-unreachable", "tls"])
def test_request_open_transport_failure_preserves_sync_state(
    store, monkeypatch, direction, failure
):
    import errno
    import http.client
    import ssl

    from app.domain.shared_services import xcmax_sync_service as service

    db, path = store
    db.append_change("stock", "1", "insert", {"qty": 7})
    db.append_change("stock", "2", "insert", {"qty": 8})
    original = {row["delivery_id"] for row in db.get_pending_outbox()}
    assert len(original) == 2
    errors = {
        "network-down": OSError(errno.ENETDOWN, "network down"),
        "network-unreachable": OSError(errno.ENETUNREACH, "network unreachable"),
        "tls": ssl.SSLError("TLS read failed"),
    }
    requests = []

    def request(*args, **kwargs):
        requests.append(args)

    def getresponse(*args, **kwargs):
        raise errors[failure]

    monkeypatch.setattr(http.client.HTTPConnection, "request", request)
    monkeypatch.setattr(http.client.HTTPConnection, "getresponse", getresponse)
    monkeypatch.setattr(service, "_prime_csrf_cookie", lambda *args: "")
    if direction == "push":
        assert service.push_outbox("127.0.0.1", 9999) == {
            "sent": 0,
            "failed": 1,
            "total_pending": 2,
        }
    else:
        assert service.pull_from_remote("127.0.0.1", 9999) == {
            "pulled": 0,
            "error": "sync request transport failed",
        }
        assert _physical_state(path) == ([], 0)
    assert len(requests) == 1
    assert {row["delivery_id"] for row in db.get_pending_outbox()} == original


def test_open_sync_request_preserves_http_error_identity(monkeypatch):
    import urllib.error
    import urllib.request
    from unittest.mock import Mock

    from app.domain.shared_services import xcmax_sync_service as service

    req = urllib.request.Request("http://127.0.0.1:9999")
    error = urllib.error.HTTPError(req.full_url, 403, "denied", {}, None)
    opener = Mock()
    opener.open.side_effect = error
    monkeypatch.setattr(urllib.request, "urlopen", service._DEFAULT_URLOPEN)
    with pytest.raises(urllib.error.HTTPError) as caught:
        service._open_sync_request(opener, req, timeout=10)
    assert caught.value is error


@pytest.mark.parametrize("invalid", [2**63, str(2**63), 10**100, str(10**100)])
def test_out_of_range_pull_cursor_preserves_checkpoint_and_recovers(store, monkeypatch, invalid):
    from io import BytesIO

    from app.domain.shared_services import xcmax_sync_service as svc

    db, path = store
    assert db.store_pulled_changes([_change(1)]) == 1
    page = [_change(2), _change(invalid)]
    with pytest.raises(ValueError, match="signed-64-bit"):
        db.store_pulled_changes(page)
    assert _physical_state(path) == (["1"], 1)
    replies = iter([page, [_change(2)]])
    monkeypatch.setattr(
        svc,
        "_open_sync_request",
        lambda *a, **k: BytesIO(json.dumps({"success": True, "data": next(replies)}).encode()),
    )
    result = svc.pull_from_remote("127.0.0.1", 9999)
    assert result["pulled"] == 0 and "signed-64-bit" in result["error"]
    assert _physical_state(path) == (["1"], 1)
    assert svc.pull_from_remote("127.0.0.1", 9999)["pulled"] == 1
    assert _physical_state(path) == (["1", "2"], 2)


@pytest.mark.parametrize("cursor", [2**63 - 1, str(2**63 - 1)])
def test_maximum_sqlite_pull_cursor_is_durable_and_replay_safe(store, cursor):
    db, path = store
    page = [_change(cursor)]
    assert db.store_pulled_changes(page) == 1
    assert xcmax_sync.SyncDb().store_pulled_changes(page) == 0
    assert _physical_state(path) == ([str(cursor)], int(cursor))
