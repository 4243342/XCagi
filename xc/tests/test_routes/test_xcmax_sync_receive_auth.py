"""POST /api/xcmax/sync/receive requires the shared node secret and fails closed."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.fastapi_routes.xcmax_admin import router

URL = "/api/xcmax/sync/receive"
ITEM = {"entity_type": "personnel", "entity_id": "1", "operation": "insert"}


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def test_sync_receive_fails_closed_without_configured_secret(monkeypatch) -> None:
    monkeypatch.delenv("XCMAX_SYNC_SHARED_SECRET", raising=False)
    headers = {"X-XCMAX-Sync-Token": "anything"}
    assert _client().post(URL, json=ITEM, headers=headers).status_code == 503


def test_sync_receive_checks_shared_secret(monkeypatch) -> None:
    monkeypatch.setenv("XCMAX_SYNC_SHARED_SECRET", "node-secret")
    client = _client()
    db = MagicMock()
    db.enqueue_inbox.return_value = 1
    with (
        patch("app.db.xcmax_sync.SyncDb", return_value=db),
        patch("app.application.xcmax_sync_app.apply_inbox", return_value={"applied": 1}),
        patch("app.mod_sdk.audit.write_audit_event"),
    ):
        assert client.post(URL, json=ITEM).status_code == 401
        wrong = {"X-XCMAX-Sync-Token": "nope"}
        assert client.post(URL, json=ITEM, headers=wrong).status_code == 401
        db.enqueue_inbox.assert_not_called()
        ok = client.post(URL, json=ITEM, headers={"X-XCMAX-Sync-Token": "node-secret"})
        batch = client.post(URL, json=[ITEM, ITEM], headers={"X-XCMAX-Sync-Token": "node-secret"})
    assert ok.status_code == 200
    assert ok.json()["received"] == 1
    assert batch.status_code == 200


def test_scoped_transport_receipt_and_collision_survive_peer_retry(monkeypatch, tmp_path):
    from uuid import uuid4

    from app.db import xcmax_sync

    monkeypatch.setattr(xcmax_sync, "_db_path", tmp_path / "peer.db")
    monkeypatch.setenv("XCMAX_SYNC_SHARED_SECRET", "synthetic")
    headers = {"X-XCMAX-Sync-Token": "synthetic"}
    event = {
        "delivery_id": str(uuid4()),
        "origin_node": "peer",
        "entity_type": "invalid-kind",
        "entity_id": "record",
        "payload": {"tenant_id": "tenant-a"},
    }
    client = _client()
    with patch("app.mod_sdk.audit.write_audit_event"):
        assert client.post(URL, json=event).status_code == 401
        first = client.post(URL, json=event, headers=headers)
        replay = client.post(URL, json=event, headers=headers)
        mismatch = client.post(
            URL, json={**event, "payload": {"tenant_id": "tenant-b"}}, headers=headers
        )
        invalid = client.post(URL, json={**event, "delivery_id": None}, headers=headers)
    assert first.json()["delivery_ids"] == replay.json()["delivery_ids"] == [event["delivery_id"]]
    assert first.json()["apply_result"]["conflicts"] == 1
    assert replay.json()["apply_result"]["conflicts"] == 0
    assert mismatch.status_code == 409 and "收件记录 1" in mismatch.json()["message"]
    assert invalid.status_code == 400
    assert xcmax_sync.SyncDb().get_conflict(1)["payload_json"] == '{"tenant_id": "tenant-a"}'


@pytest.mark.parametrize("payload", [None, False, [], 0, "text"])
def test_invalid_identified_push_is_not_acknowledged(monkeypatch, tmp_path, payload):
    import sqlite3
    from contextlib import closing
    from uuid import uuid4

    from app.db import xcmax_sync

    path = tmp_path / "peer.db"
    monkeypatch.setattr(xcmax_sync, "_db_path", path)
    monkeypatch.setenv("XCMAX_SYNC_SHARED_SECRET", "synthetic")
    event = {
        "delivery_id": str(uuid4()),
        "origin_node": "peer",
        "entity_type": "ecosystem",
        "entity_id": "record",
        "payload": {"enabled": True},
    }
    with (
        patch("app.application.xcmax_sync_app.apply_inbox") as apply,
        patch("app.mod_sdk.audit.write_audit_event") as audit,
    ):
        response = _client().post(
            URL,
            json=[event, {**event, "delivery_id": str(uuid4()), "payload": payload}],
            headers={"X-XCMAX-Sync-Token": "synthetic"},
        )
    assert response.status_code == 400
    assert response.json()["success"] is False
    assert "delivery_ids" not in response.json()
    apply.assert_not_called()
    audit.assert_not_called()
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT count(*) FROM sync_inbox").fetchone() == (0,)
        assert conn.execute("SELECT count(*) FROM sync_push_receipts").fetchone() == (0,)
