"""Tests for app.domain.shared_services.xcmax_sync_service — sync service coverage ramp."""

from __future__ import annotations

import contextlib
import json
import sqlite3
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import pytest

from app.domain.shared_services.xcmax_sync_service import (
    _ENTITY_APPLIERS,
    _peer_base_url,
    apply_inbox,
    pull_from_remote,
    push_outbox,
    record_change,
    register_entity_applier,
    utc_now_ms,
)


@contextlib.contextmanager
def _shared_scope_push_0(opener, mock_db):
    with (
        patch(
            "app.domain.shared_services.xcmax_sync_service._direct_cookie_opener",
            return_value=(opener, MagicMock()),
        ),
        patch("app.domain.shared_services.xcmax_sync_service._prime_csrf_cookie", return_value=""),
        patch("app.db.xcmax_sync.SyncDb", return_value=mock_db),
    ):
        yield None


def _mock_http_opener(response=None, side_effect=None):
    opener = MagicMock()
    if side_effect is not None:
        opener.open.side_effect = side_effect
    else:
        opener.open.return_value = response
    return opener


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class TestUtcNowMs:
    def test_returns_positive_int(self):
        val = utc_now_ms()
        assert isinstance(val, int)
        assert val > 0

    def test_returns_millisecond_precision(self):
        val = utc_now_ms()
        now_s = datetime.now(UTC).timestamp()
        assert abs(val / 1000 - now_s) < 2  # within 2 seconds


# ---------------------------------------------------------------------------
# _read_sync_meta / _write_sync_meta — use real temp SQLite
# ---------------------------------------------------------------------------


class TestReadSyncMeta:
    def test_returns_empty_when_key_missing(self, tmp_path):
        db_path = tmp_path / "test_sync.db"
        with (
            patch("app.db.xcmax_sync._resolve_db_path", return_value=db_path),
            patch("app.db.xcmax_sync._db_path", None),
        ):
            from app.domain.shared_services.xcmax_sync_service import _read_sync_meta

            result = _read_sync_meta("nonexistent_key")
        assert result == {}

    def test_reads_written_value(self, tmp_path):
        db_path = tmp_path / "test_sync.db"
        with (
            patch("app.db.xcmax_sync._resolve_db_path", return_value=db_path),
            patch("app.db.xcmax_sync._db_path", None),
        ):
            from app.domain.shared_services.xcmax_sync_service import (
                _read_sync_meta,
                _write_sync_meta,
            )

            _write_sync_meta("test_key", {"foo": "bar"})
            result = _read_sync_meta("test_key")
        assert result == {"foo": "bar"}

    def test_handles_corrupt_json(self, tmp_path):
        db_path = tmp_path / "test_sync.db"
        with (
            patch("app.db.xcmax_sync._resolve_db_path", return_value=db_path),
            patch("app.db.xcmax_sync._db_path", None),
        ):
            from app.domain.shared_services.xcmax_sync_service import (
                _read_sync_meta,
                _write_sync_meta,
            )

            _write_sync_meta("bad_key", {"a": 1})
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "UPDATE sync_meta SET value=? WHERE key=?",
                ("not-json{{{", "bad_key"),
            )
            conn.commit()
            conn.close()
            result = _read_sync_meta("bad_key")
        assert result == {}


class TestWriteSyncMeta:
    def test_write_and_read_roundtrip(self, tmp_path):
        db_path = tmp_path / "test_sync.db"
        with (
            patch("app.db.xcmax_sync._resolve_db_path", return_value=db_path),
            patch("app.db.xcmax_sync._db_path", None),
        ):
            from app.domain.shared_services.xcmax_sync_service import (
                _read_sync_meta,
                _write_sync_meta,
            )

            _write_sync_meta("k1", {"x": 1})
            _write_sync_meta("k1", {"x": 2})  # overwrite
            result = _read_sync_meta("k1")
        assert result == {"x": 2}


# ---------------------------------------------------------------------------
# record_change
# ---------------------------------------------------------------------------


class TestRecordChange:
    def test_returns_positive_id_on_success(self, tmp_path):
        db_path = tmp_path / "test_sync.db"
        with (
            patch("app.db.xcmax_sync._resolve_db_path", return_value=db_path),
            patch("app.db.xcmax_sync._db_path", None),
        ):
            result = record_change("personnel", "123", "insert", {"name": "张三"})
        assert isinstance(result, int)
        assert result > 0

    def test_returns_negative_on_recoverable_error(self):
        with patch("app.db.xcmax_sync.SyncDb") as MockSyncDb:
            MockSyncDb.side_effect = OSError("disk full")
            result = record_change("personnel", "123", "insert", {"name": "张三"})
        assert result == -1

    def test_passes_all_params_to_sync_db(self):
        mock_db = MagicMock()
        mock_db.append_change.return_value = 42
        with patch("app.db.xcmax_sync.SyncDb", return_value=mock_db):
            record_change(
                "attendance",
                "456",
                "update",
                {"status": "done"},
                actor="admin",
                version=2,
            )
        mock_db.append_change.assert_called_once_with(
            entity_type="attendance",
            entity_id="456",
            operation="update",
            payload={"status": "done"},
            version=2,
            actor="admin",
            enqueue_outbox=True,
        )


# ---------------------------------------------------------------------------
# push_outbox
# ---------------------------------------------------------------------------


class TestPushOutbox:
    def test_empty_pending_returns_zeros(self):
        mock_db = MagicMock()
        mock_db.get_pending_outbox.return_value = []
        with patch("app.db.xcmax_sync.SyncDb", return_value=mock_db):
            result = push_outbox(remote_host="127.0.0.1", remote_port=9999)
        assert result == {"sent": 0, "failed": 0, "total_pending": 0}

    def test_push_marks_sent_on_success(self):
        mock_db = MagicMock()
        mock_db.get_pending_outbox.return_value = [
            {
                "id": 1,
                "entity_type": "personnel",
                "entity_id": "1",
                "operation": "insert",
                "payload": {"name": "test"},
            },
        ]
        mock_resp = MagicMock()
        mock_resp.read.return_value = b'{"success": true, "received": 1}'
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)

        opener = _mock_http_opener(mock_resp)
        with _shared_scope_push_0(opener, mock_db):
            result = push_outbox(remote_host="127.0.0.1", remote_port=8080)

        assert result["sent"] == 1
        assert result["failed"] == 0
        mock_db.mark_outbox_sent.assert_called_once_with(1)

    def test_push_sends_shared_sync_secret(self, monkeypatch):
        monkeypatch.setenv("XCMAX_SYNC_SHARED_SECRET", "node-secret")
        mock_db = MagicMock()
        mock_db.get_pending_outbox.return_value = [
            {"id": 1, "entity_type": "personnel", "entity_id": "1", "operation": "insert", "payload": {}},
        ]
        mock_resp = MagicMock()
        mock_resp.read.return_value = b'{"success":true,"received":1}'
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)
        opener = _mock_http_opener(mock_resp)
        with _shared_scope_push_0(opener, mock_db):
            result = push_outbox(remote_host="sync.example", remote_port=9443)

        assert result["sent"] == 1
        mock_db.mark_outbox_sent.assert_called_once_with(1)
        req = opener.open.call_args.args[0]
        assert req.full_url == "https://sync.example:9443/api/xcmax/sync/receive"
        assert req.get_header("X-xcmax-sync-token") == "node-secret"

    def test_push_marks_failed_on_http_5xx_error(self):
        import urllib.error

        mock_db = MagicMock()
        mock_db.get_pending_outbox.return_value = [
            {
                "id": 1,
                "entity_type": "personnel",
                "entity_id": "1",
                "operation": "insert",
                "payload": {},
            },
        ]
        opener = _mock_http_opener(
            side_effect=urllib.error.HTTPError("url", 500, "Internal", {}, None)
        )
        with _shared_scope_push_0(opener, mock_db):
            result = push_outbox(remote_host="127.0.0.1", remote_port=9999)

        assert result["failed"] == 1
        assert result["sent"] == 0
        # 5xx should retry
        mock_db.mark_outbox_failed.assert_called_once_with(1, "HTTP 500: Internal", retry=True)

    def test_push_marks_failed_on_4xx_no_retry(self):
        import urllib.error

        mock_db = MagicMock()
        mock_db.get_pending_outbox.return_value = [
            {
                "id": 1,
                "entity_type": "personnel",
                "entity_id": "1",
                "operation": "insert",
                "payload": {},
            },
        ]
        opener = _mock_http_opener(
            side_effect=urllib.error.HTTPError("url", 404, "Not Found", {}, None)
        )
        with _shared_scope_push_0(opener, mock_db):
            result = push_outbox(remote_host="127.0.0.1", remote_port=9999)

        assert result["failed"] == 1
        # 4xx should NOT retry
        mock_db.mark_outbox_failed.assert_called_once_with(1, "HTTP 404: Not Found", retry=False)

    def test_push_marks_failed_on_recoverable_error(self):
        mock_db = MagicMock()
        mock_db.get_pending_outbox.return_value = [
            {
                "id": 1,
                "entity_type": "personnel",
                "entity_id": "1",
                "operation": "insert",
                "payload": {},
            },
        ]
        opener = _mock_http_opener(side_effect=ConnectionError("refused"))
        with _shared_scope_push_0(opener, mock_db):
            result = push_outbox(remote_host="127.0.0.1", remote_port=9999)

        assert result["failed"] == 1
        mock_db.mark_outbox_failed.assert_called_once()

    def test_push_multiple_items(self):
        mock_db = MagicMock()
        mock_db.get_pending_outbox.return_value = [
            {
                "id": 1,
                "entity_type": "personnel",
                "entity_id": "1",
                "operation": "insert",
                "payload": {},
            },
            {
                "id": 2,
                "entity_type": "department",
                "entity_id": "2",
                "operation": "update",
                "payload": {},
            },
        ]
        mock_resp = MagicMock()
        mock_resp.read.return_value = b'{"success": true, "received": 1}'
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)

        opener = _mock_http_opener(mock_resp)
        with _shared_scope_push_0(opener, mock_db):
            result = push_outbox(remote_host="127.0.0.1", remote_port=9999)

        assert result["sent"] == 2
        assert result["total_pending"] == 2


# ---------------------------------------------------------------------------
# pull_from_remote
# ---------------------------------------------------------------------------


class TestPullFromRemote:
    def test_pull_writes_changes_to_inbox(self):
        mock_db = MagicMock()
        mock_db.store_pulled_changes.return_value = 1
        mock_db.get_status.return_value = {"remote_cursor": 0}

        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps(
            {
                "success": True,
                "data": [
                    {
                        "id": 10,
                        "entity_type": "personnel",
                        "entity_id": "1",
                        "operation": "insert",
                        "payload": {"name": "test"},
                    }
                ]
            }
        ).encode("utf-8")
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)

        with (
            patch(
                "app.domain.shared_services.xcmax_sync_service._DIRECT_HTTP_OPENER.open",
                return_value=mock_resp,
            ),
            patch("app.db.xcmax_sync.SyncDb", return_value=mock_db),
        ):
            result = pull_from_remote(remote_host="127.0.0.1", remote_port=8080)

        assert result["pulled"] == 1
        mock_db.store_pulled_changes.assert_called_once_with(
            json.loads(mock_resp.read.return_value)["data"]
        )

    def test_pull_sends_shared_sync_secret(self, monkeypatch):
        monkeypatch.setenv("XCMAX_SYNC_SHARED_SECRET", "node-secret")
        mock_resp = MagicMock()
        mock_resp.read.return_value = b'{"success": true, "data": []}'
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)
        with (
            patch(
                "app.domain.shared_services.xcmax_sync_service._DIRECT_HTTP_OPENER.open",
                return_value=mock_resp,
            ) as opener,
            patch("app.db.xcmax_sync.SyncDb", return_value=MagicMock()),
        ):
            pull_from_remote(remote_host="127.0.0.1", remote_port=8080, since_cursor=0)

        req = opener.call_args.args[0]
        assert req.get_header("X-xcmax-sync-token") == "node-secret"

    def test_pull_returns_zero_on_empty_data(self):
        mock_db = MagicMock()
        mock_db.get_status.return_value = {"remote_cursor": 0}

        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps({"success": True, "data": []}).encode("utf-8")
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)

        with (
            patch(
                "app.domain.shared_services.xcmax_sync_service._DIRECT_HTTP_OPENER.open",
                return_value=mock_resp,
            ),
            patch("app.db.xcmax_sync.SyncDb", return_value=mock_db),
        ):
            result = pull_from_remote(remote_host="127.0.0.1", remote_port=9999)

        assert result["pulled"] == 0

    def test_pull_returns_error_on_failure(self):
        mock_db = MagicMock()
        mock_db.get_status.return_value = {"remote_cursor": 0}

        with (
            patch(
                "app.domain.shared_services.xcmax_sync_service._DIRECT_HTTP_OPENER.open",
                side_effect=ConnectionError("timeout"),
            ),
            patch("app.db.xcmax_sync.SyncDb", return_value=mock_db),
        ):
            result = pull_from_remote(remote_host="127.0.0.1", remote_port=9999)

        assert result["pulled"] == 0
        assert "error" in result

    def test_pull_uses_since_cursor(self):
        mock_db = MagicMock()
        mock_db.get_status.return_value = {"remote_cursor": 0}

        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps({"success": True, "data": []}).encode("utf-8")
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)

        with (
            patch(
                "app.domain.shared_services.xcmax_sync_service._DIRECT_HTTP_OPENER.open",
                return_value=mock_resp,
            ),
            patch("app.db.xcmax_sync.SyncDb", return_value=mock_db),
        ):
            result = pull_from_remote(remote_host="127.0.0.1", remote_port=9999, since_cursor=42)

        assert result["since_cursor"] == 42

    def test_pull_uses_remote_cursor_from_status(self):
        mock_db = MagicMock()
        mock_db.get_status.return_value = {"remote_cursor": 100}

        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps({"success": True, "data": []}).encode("utf-8")
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)

        with (
            patch(
                "app.domain.shared_services.xcmax_sync_service._DIRECT_HTTP_OPENER.open",
                return_value=mock_resp,
            ),
            patch("app.db.xcmax_sync.SyncDb", return_value=mock_db),
        ):
            result = pull_from_remote(remote_host="127.0.0.1", remote_port=9999)

        assert result["since_cursor"] == 100


# ---------------------------------------------------------------------------
# register_entity_applier
# ---------------------------------------------------------------------------


class TestRegisterEntityApplier:
    def test_registers_function(self):
        @register_entity_applier("test_entity_type_xyz")
        def my_applier(item):
            return "applied"

        assert "test_entity_type_xyz" in _ENTITY_APPLIERS
        assert _ENTITY_APPLIERS["test_entity_type_xyz"] is my_applier

    def test_registered_applier_is_callable(self):
        @register_entity_applier("test_entity_type_abc")
        def my_applier2(item):
            return item

        result = _ENTITY_APPLIERS["test_entity_type_abc"]({"key": "val"})
        assert result == {"key": "val"}


# ---------------------------------------------------------------------------
# apply_inbox
# ---------------------------------------------------------------------------


class TestApplyInbox:
    def test_applies_pending_items(self, tmp_path):
        db_path = tmp_path / "test_sync.db"
        with (
            patch("app.db.xcmax_sync._resolve_db_path", return_value=db_path),
            patch("app.db.xcmax_sync._db_path", None),
        ):
            # Create schema and insert a pending inbox item
            from app.db.xcmax_sync import _ensure_schema

            conn = sqlite3.connect(str(db_path))
            _ensure_schema(conn)
            conn.execute(
                "INSERT INTO sync_inbox (remote_cursor, entity_type, entity_id, operation, payload_json, origin_node, received_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    1,
                    "test_supported_entity",
                    "99",
                    "insert",
                    json.dumps({"name": "test"}),
                    "remote",
                    datetime.now().isoformat(),
                ),
            )
            conn.commit()
            conn.close()

            # Patch the applier to avoid real DB access
            mock_applier = MagicMock()
            with (
                patch.dict(_ENTITY_APPLIERS, {"test_supported_entity": mock_applier}, clear=False),
            ):
                result = apply_inbox()

        assert result["applied"] == 1
        assert result["errors"] == 0

    @pytest.mark.parametrize("entity", ["personnel", "department"])
    @pytest.mark.parametrize("operation", ["insert", "update", "delete"])
    def test_unverified_legacy_people_changes_preserved_as_conflicts(
        self, tmp_path, entity, operation
    ):
        from app.db.xcmax_sync import _ensure_schema

        db_path = tmp_path / "test_sync.db"
        payload = json.dumps({"name": "test", "department": "test"})
        with sqlite3.connect(str(db_path)) as conn:
            _ensure_schema(conn)
            conn.execute(
                "INSERT INTO sync_inbox (remote_cursor, entity_type, entity_id, operation, "
                "payload_json, origin_node, received_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (1, entity, "99", operation, payload, "remote", datetime.now().isoformat()),
            )

        # A stale legacy applier must not be called, even if registered.
        stale_writer = MagicMock()
        with (
            patch("app.db.xcmax_sync._resolve_db_path", return_value=db_path),
            patch("app.db.xcmax_sync._db_path", None),
            patch.dict(_ENTITY_APPLIERS, {entity: stale_writer}, clear=False),
            patch("app.mod_sdk.private_sqlite.resolve_mod_private_sqlite_path") as old_db,
        ):
            assert apply_inbox() == {"applied": 0, "conflicts": 1, "errors": 1}
            assert apply_inbox() == {"applied": 0, "conflicts": 0, "errors": 0}
        stale_writer.assert_not_called()
        old_db.assert_not_called()
        with sqlite3.connect(str(db_path)) as conn:
            row = conn.execute(
                "SELECT status, conflict_note, payload_json, applied_at FROM sync_inbox"
            ).fetchone()
        assert row == ("conflict", "Authoritative business receipt required", payload, None)

    def test_preserves_unknown_entity_as_conflict(self, tmp_path):
        db_path = tmp_path / "test_sync.db"
        with (
            patch("app.db.xcmax_sync._resolve_db_path", return_value=db_path),
            patch("app.db.xcmax_sync._db_path", None),
        ):
            from app.db.xcmax_sync import _ensure_schema

            conn = sqlite3.connect(str(db_path))
            _ensure_schema(conn)
            conn.execute(
                "INSERT INTO sync_inbox (remote_cursor, entity_type, entity_id, operation, payload_json, origin_node, received_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (1, "unknown_type_xyz", "99", "sync", "{}", "remote", datetime.now().isoformat()),
            )
            conn.commit()
            conn.close()

            result = apply_inbox()

        assert result == {"applied": 0, "conflicts": 1, "errors": 1}

    def test_returns_error_on_db_failure(self, tmp_path):
        db_path = tmp_path / "test_sync.db"
        # SyncDb() needs to succeed, but the subsequent _resolve_db_path call inside
        # the try block should fail
        from app.db.xcmax_sync import _ensure_schema

        conn = sqlite3.connect(str(db_path))
        _ensure_schema(conn)
        conn.close()

        call_count = 0

        def resolve_side_effect():
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return db_path  # For SyncDb() init
            raise OSError("db error")  # For the try block

        with (
            patch("app.db.xcmax_sync._resolve_db_path", side_effect=resolve_side_effect),
            patch("app.db.xcmax_sync._db_path", None),
        ):
            result = apply_inbox()

        assert result["applied"] == 0
        assert result["errors"] == 1


# ---------------------------------------------------------------------------
# Entity appliers — lightweight unit tests (mock DB access)
# ---------------------------------------------------------------------------


def test_legacy_people_writers_are_not_registered():
    assert "personnel" not in _ENTITY_APPLIERS
    assert "department" not in _ENTITY_APPLIERS


class TestApplyEcosystem:
    def test_writes_to_sync_meta(self, tmp_path):
        db_path = tmp_path / "test_sync.db"
        applier = _ENTITY_APPLIERS.get("ecosystem")
        assert applier is not None
        with (
            patch("app.db.xcmax_sync._resolve_db_path", return_value=db_path),
            patch("app.db.xcmax_sync._db_path", None),
        ):
            from app.db.xcmax_sync import _ensure_schema

            conn = sqlite3.connect(str(db_path))
            _ensure_schema(conn)
            conn.close()
            applier({"payload": {"enabled": True}, "entity_id": "eco1", "operation": "sync"})


class TestApplyWorkflowEmployee:
    def test_delete_operation(self, tmp_path):
        db_path = tmp_path / "test_sync.db"
        applier = _ENTITY_APPLIERS.get("workflow_employee")
        assert applier is not None
        with (
            patch("app.db.xcmax_sync._resolve_db_path", return_value=db_path),
            patch("app.db.xcmax_sync._db_path", None),
        ):
            from app.db.xcmax_sync import _ensure_schema

            conn = sqlite3.connect(str(db_path))
            _ensure_schema(conn)
            conn.close()
            applier(
                {"payload": {"employee_id": "emp1"}, "entity_id": "emp1", "operation": "delete"}
            )

    def test_upsert_operation(self, tmp_path):
        db_path = tmp_path / "test_sync.db"
        applier = _ENTITY_APPLIERS.get("workflow_employee")
        with (
            patch("app.db.xcmax_sync._resolve_db_path", return_value=db_path),
            patch("app.db.xcmax_sync._db_path", None),
        ):
            from app.db.xcmax_sync import _ensure_schema

            conn = sqlite3.connect(str(db_path))
            _ensure_schema(conn)
            conn.close()
            applier(
                {
                    "payload": {"employee_id": "emp2", "status": "active"},
                    "entity_id": "emp2",
                    "operation": "sync",
                }
            )

    def test_skips_when_employee_id_empty(self):
        applier = _ENTITY_APPLIERS.get("workflow_employee")
        applier({"payload": {}, "entity_id": "", "operation": "sync"})


@pytest.mark.parametrize("status", [408, 429])
def test_push_transient_http_status_keeps_original_outbox_pending(status):
    import urllib.error

    db = MagicMock()
    db.get_pending_outbox.return_value = [
        {"id": 1, "entity_type": "personnel", "entity_id": "1", "operation": "insert", "payload": {}}
    ]
    opener = _mock_http_opener(side_effect=urllib.error.HTTPError("url", status, "retry", {}, None))
    with _shared_scope_push_0(opener, db):
        result = push_outbox(remote_host="127.0.0.1", remote_port=9999)
    assert result["sent"] == 0
    db.mark_outbox_failed.assert_called_once_with(1, f"HTTP {status}: retry", retry=True)
    db.mark_outbox_sent.assert_not_called()


@pytest.mark.parametrize(
    "status", [401, 403, 408, 429, 502, 503, 504, "url", "timeout", "connection"]
)
def test_peer_authorization_failure_preserves_batch_until_recovery(status, tmp_path, monkeypatch):
    import urllib.error

    from app.db.xcmax_sync import SyncDb

    monkeypatch.setattr("app.db.xcmax_sync._db_path", tmp_path / "sync.db")
    db = SyncDb()
    db.append_change("personnel", "1", "insert", {"v": 1})
    db.append_change("department", "2", "insert", {"v": 1})
    original_ids = {row["id"] for row in db.get_pending_outbox(limit=10)}
    assert len(original_ids) == 2

    if isinstance(status, int):
        error = urllib.error.HTTPError("url", status, "peer unavailable", {}, None)
    else:
        error = {
            "url": urllib.error.URLError("peer unavailable"),
            "timeout": TimeoutError("peer timeout"),
            "connection": ConnectionError("peer disconnected"),
        }[status]
    rejected = _mock_http_opener(side_effect=error)
    with _shared_scope_push_0(rejected, db):
        result = push_outbox(remote_host="127.0.0.1", remote_port=9999)
    assert result == {"sent": 0, "failed": 1, "total_pending": 2}
    assert rejected.open.call_count == 1
    assert {row["id"] for row in db.get_pending_outbox(limit=10)} == original_ids
    assert db.get_status()["outbox_count"] == 2
    with contextlib.closing(sqlite3.connect(str(tmp_path / "sync.db"))) as conn:
        assert conn.execute(
            "SELECT status, retry_count FROM sync_outbox ORDER BY id"
        ).fetchall() == [("pending", 1), ("pending", 0)]

    accepted = _mock_http_opener(side_effect=_echo_delivery)
    with _shared_scope_push_0(accepted, db):
        result = push_outbox(remote_host="127.0.0.1", remote_port=9999)
    assert result == {"sent": 2, "failed": 0, "total_pending": 2}
    assert accepted.open.call_count == 2
    assert db.get_pending_outbox(limit=10) == []
    assert db.get_status()["outbox_count"] == 0


def test_record_specific_rejection_does_not_stop_other_entities():
    import urllib.error

    db = MagicMock()
    db.get_pending_outbox.return_value = [
        {"id": 1, "entity_type": "personnel", "entity_id": "1", "operation": "insert", "payload": {}},
        {"id": 2, "entity_type": "department", "entity_id": "2", "operation": "insert", "payload": {}},
    ]
    response = MagicMock()
    response.read.return_value = b'{"success": true, "received": 1}'
    response.__enter__.return_value = response
    opener = _mock_http_opener(side_effect=[
        urllib.error.HTTPError("url", 409, "record conflict", {}, None),
        response,
    ])
    with _shared_scope_push_0(opener, db):
        result = push_outbox(remote_host="127.0.0.1", remote_port=9999)
    assert result == {"sent": 1, "failed": 1, "total_pending": 2}
    db.mark_outbox_failed.assert_called_once_with(1, "HTTP 409: record conflict", retry=False)
    db.mark_outbox_sent.assert_called_once_with(2)


@pytest.mark.parametrize("body", [b'{"success": false, "received": 1}', b'{"success": true, "received": 0}', b"not json"])
def test_push_rejects_missing_durable_acknowledgement(body):
    db = MagicMock()
    db.get_pending_outbox.return_value = [
        {"id": 1, "entity_type": "personnel", "entity_id": "1", "operation": "insert", "payload": {}}
    ]
    response = MagicMock()
    response.read.return_value = body
    response.__enter__ = lambda self: self
    response.__exit__ = MagicMock(return_value=False)
    with _shared_scope_push_0(_mock_http_opener(response), db):
        result = push_outbox(remote_host="127.0.0.1", remote_port=9999)
    assert result["sent"] == 0 and result["failed"] == 1
    db.mark_outbox_sent.assert_not_called()
    assert db.mark_outbox_failed.call_args.kwargs["retry"] is True


def test_outbox_retry_does_not_starve_unrelated_entity_or_overtake_same_entity(tmp_path, monkeypatch):
    from app.db.xcmax_sync import SyncDb

    monkeypatch.setattr("app.db.xcmax_sync._db_path", tmp_path / "sync.db")
    db = SyncDb()
    for i in range(200):
        db.append_change("personnel", str(i), "insert", {"v": 1})
    for row in db.get_pending_outbox(limit=200):
        db.mark_outbox_failed(row["id"], "temporarily unavailable", retry=True)
    db.append_change("personnel", "0", "update", {"v": 2})
    db.append_change("personnel", "new", "insert", {"v": 1})
    next_row = db.get_pending_outbox(limit=1)[0]
    assert next_row["entity_id"] == "new"
    rows = db.get_pending_outbox(limit=500)
    assert not any(row["entity_id"] == "0" and row["operation"] == "update" for row in rows)
    first = next(row for row in rows if row["entity_id"] == "0")
    db.mark_outbox_sent(first["id"])
    db.mark_outbox_failed(first["id"], "late failure", retry=True)
    assert any(
        row["entity_id"] == "0" and row["operation"] == "update"
        for row in db.get_pending_outbox(limit=500)
    )


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("sync.example", "https://sync.example:9443"),
        ("192.0.2.4", "https://192.0.2.4:9443"),
        ("2001:db8::10", "https://[2001:db8::10]:9443"),
        ("127.0.0.1", "http://127.0.0.1:9443"),
        ("[::1]", "http://[::1]:9443"),
    ],
)
def test_sync_peer_transport(host, expected):
    assert _peer_base_url(host, 9443) == expected


@pytest.mark.parametrize("host", ["user@peer.example", "peer.example/path", "host:9999"])
def test_sync_peer_rejects_embedded_url_components(host):
    with pytest.raises(ValueError):
        _peer_base_url(host, 9443)


def test_ecosystem_locked_inbox_preserves_original_order(tmp_path, monkeypatch):
    from app.db import xcmax_sync
    from app.domain.shared_services import xcmax_sync_service as service

    path = tmp_path / "inbox-lock.db"
    monkeypatch.setattr(xcmax_sync, "_db_path", path)
    db = xcmax_sync.SyncDb()
    db.enqueue_inbox(
        [
            {
                "entity_type": "ecosystem",
                "entity_id": "eco",
                "operation": "sync",
                "payload": {"enabled": enabled},
                "origin_node": "remote",
            }
            for enabled in (True, False)
        ]
    )
    original_ids = [row["id"] for row in db.get_pending_inbox()]
    assert len(original_ids) == 2
    attempts = []
    real_write = service._write_sync_meta

    @contextlib.contextmanager
    def no_wait_connection():
        conn = sqlite3.connect(str(path), timeout=0)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    def write_with_first_lock(key, value):
        attempts.append(value["enabled"])
        if len(attempts) != 1:
            return real_write(key, value)
        with no_wait_connection() as other:
            other.execute("BEGIN IMMEDIATE")
            try:
                with patch.object(xcmax_sync, "_get_conn", no_wait_connection):
                    real_write(key, value)
            finally:
                other.rollback()

    monkeypatch.setattr(service, "_write_sync_meta", write_with_first_lock)
    assert service.apply_inbox() == {"applied": 0, "conflicts": 0, "errors": 1}
    assert [row["id"] for row in db.get_pending_inbox()] == original_ids
    assert xcmax_sync.SyncDb.read_meta("ecosystem:eco") == {}
    assert attempts == [True]
    assert service.apply_inbox() == {"applied": 2, "conflicts": 0, "errors": 0}
    assert db.get_pending_inbox() == []
    assert xcmax_sync.SyncDb.read_meta("ecosystem:eco") == {"enabled": False}
    assert attempts == [True, True, False]
    assert service.apply_inbox() == {"applied": 0, "conflicts": 0, "errors": 0}


@pytest.mark.parametrize("origin", ["remote", "mobile"])
def test_ecosystem_non_lock_failure_remains_conflict(tmp_path, monkeypatch, origin):
    from app.db import xcmax_sync
    from app.domain.shared_services import xcmax_sync_service as service

    path = tmp_path / "inbox-conflict.db"
    monkeypatch.setattr(xcmax_sync, "_db_path", path)
    db = xcmax_sync.SyncDb()
    db.enqueue_inbox(
        [
            {
                "entity_type": "ecosystem",
                "entity_id": "eco",
                "operation": "sync",
                "payload": {"enabled": True},
                "origin_node": origin,
            }
        ]
    )
    writer = MagicMock(side_effect=sqlite3.OperationalError("unclassified failure"))
    monkeypatch.setattr(service, "_write_sync_meta", writer)
    assert service.apply_inbox() == {"applied": 0, "conflicts": 1, "errors": 1}
    assert db.get_pending_inbox() == []
    if origin == "mobile":
        writer.assert_not_called()
    else:
        writer.assert_called_once()


@pytest.mark.parametrize(
    "raw",
    [
        "{bad",
        "[]",
        "null",
        "false",
        "0",
        '""',
        "",
        "[1]",
        '"text"',
        "[" * 1100 + "]" * 1100,
        '{"a":{"qty":1,"qty":2}}',
        '{"n":NaN}',
        '{"n":1e999}',
        r'{"s":"\ud800"}',
    ],
)
def test_invalid_outbox_payload_preserves_original_and_entity_order(tmp_path, monkeypatch, raw):
    from app.db.xcmax_sync import SyncDb

    path = tmp_path / "sync.db"
    monkeypatch.setattr("app.db.xcmax_sync._db_path", path)
    db = SyncDb()
    db.append_change("personnel", "blocked", "insert", {"v": 1})
    db.append_change("personnel", "blocked", "update", {"v": 2})
    db.append_change("department", "healthy", "insert", {})
    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.execute("UPDATE sync_outbox SET payload_json=? WHERE id=1", (raw,))
        conn.commit()

    blocked = next(item for item in db.get_pending_outbox() if item["id"] == 1)
    assert blocked["payload"] is None
    opener = _mock_http_opener(side_effect=_echo_delivery)
    with _shared_scope_push_0(opener, db):
        assert push_outbox("127.0.0.1", 9999) == {
            "sent": 1,
            "failed": 1,
            "total_pending": 2,
        }
        assert push_outbox("127.0.0.1", 9999) == {
            "sent": 0,
            "failed": 1,
            "total_pending": 1,
        }
    opener.open.assert_called_once()
    body = json.loads(opener.open.call_args.args[0].data)
    assert body["entity_id"] == "healthy"
    assert body["payload"] == {}
    assert db.get_pending_outbox()[0]["delivery_id"] == blocked["delivery_id"]
    with contextlib.closing(sqlite3.connect(path)) as conn:
        assert conn.execute(
            "SELECT payload_json,status,retry_count,last_error FROM sync_outbox WHERE id=1"
        ).fetchone() == (raw, "pending", 2, "invalid outbox payload; requires review")
        assert conn.execute(
            "SELECT status FROM sync_outbox ORDER BY id"
        ).fetchall() == [("pending",), ("pending",), ("sent",)]


def _echo_delivery(request, **kwargs):
    from io import BytesIO

    delivery_id = json.loads(request.data)["delivery_id"]
    return BytesIO(
        json.dumps({"success": True, "received": 1, "delivery_ids": [delivery_id]}).encode()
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
