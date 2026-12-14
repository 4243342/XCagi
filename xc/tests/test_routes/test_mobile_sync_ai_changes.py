"""Exercise per-account mobile deliveries and old node cursors through the real HTTP routes."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from app.application import ai_circle_service
from app.application.auth_app_service import get_auth_app_service
from app.application.im_app_service import ImApplicationService
from app.db.models.ai import AIConversation, AIConversationSession
from app.db.models.ai_circle import AiCircleComment, AiCirclePost, AiCircleReaction
from app.db.models.approval import ApprovalFlow, ApprovalFlowNode, ApprovalRequest
from app.db.models.im import ImConversation, ImConversationMember, ImMessage
from app.db.models.shipment import ShipmentRecord
from app.db.models.user import User
from app.db.xcmax_sync import SyncDb
from app.fastapi_routes import mobile_api_extensions as ext
from app.fastapi_routes.mobile_api import get_mobile_user
from app.infrastructure.tenant_scope import owned_tenant_scope


@pytest.fixture()
def mobile_sync(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'host.db'}")
    for model in (
        User,
        ImConversation,
        ImConversationMember,
        ImMessage,
        AIConversationSession,
        AIConversation,
        ApprovalFlow,
        ApprovalFlowNode,
        ApprovalRequest,
        ShipmentRecord,
        AiCirclePost,
        AiCircleComment,
        AiCircleReaction,
    ):
        model.__table__.create(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr("app.db.HostSessionLocal", factory)
    monkeypatch.setattr("app.db.session.get_db", factory.begin)
    monkeypatch.setattr(ai_circle_service, "get_db", factory.begin)
    monkeypatch.setattr(ai_circle_service, "ensure_ai_circle_tables", lambda: None)
    monkeypatch.delenv("DATABASE_PATH", raising=False)
    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path))
    monkeypatch.setattr("app.db.xcmax_sync._db_path", None)
    viewer = SimpleNamespace(id=1, tenant_id=11)
    app = FastAPI()
    app.include_router(ext._sync.router)
    app.dependency_overrides[get_mobile_user] = lambda: viewer

    with factory.begin() as session:
        for uid, tenant in ((1, 11), (2, 11), (3, 22), (4, 22)):
            session.add(
                User(
                    id=uid,
                    username=f"reader{uid}",
                    password="test",
                    tenant_id=tenant,
                    is_active=True,
                )
            )
        session.add(ApprovalFlow(id=1, flow_key="orders", flow_name="orders"))
    for uid, tenant in ((1, 11), (2, 11), (3, 22)):
        with owned_tenant_scope(tenant), factory.begin() as session:
            session.add(
                ApprovalRequest(
                    id=uid,
                    tenant_id=tenant,
                    request_no=f"A{uid}",
                    flow_id=1,
                    business_type="sales",
                    applicant_id=uid,
                    title=f"request{uid}",
                )
            )
            session.add(
                ShipmentRecord(
                    id=uid,
                    tenant_id=tenant,
                    purchase_unit="customer",
                    product_name=f"product{uid}",
                    quantity_kg=1,
                    quantity_tins=1,
                )
            )
            session.add(
                AIConversationSession(
                    session_id=f"S{uid}",
                    public_session_id=f"S{uid}",
                    scope_tenant_id=str(tenant),
                    scope_mod_id="",
                    user_id=uid,
                )
            )
            session.add(
                AIConversation(
                    session_id=f"S{uid}", user_id=uid, role="user", content=f"transcript{uid}"
                )
            )
        ai_circle_service.create_user_post(
            user_id=uid, author_name="user", avatar=None, body=f"post{uid}"
        )

    with factory() as session:
        im = ImApplicationService(session)
        conv = im.get_or_create_direct(1, 2)["id"]
        im.send_message(conv, 1, "team one")
        other = im.get_or_create_direct(3, 4)["id"]
        im.send_message(other, 3, "team two")
    db = SyncDb()
    db.update_remote_cursor(902)
    with patch.object(
        get_auth_app_service(),
        "has_permission",
        side_effect=lambda user, permission: user.id == 1 and permission == "shipment.view",
    ):
        with TestClient(app) as client:
            yield client, viewer, db, factory
    engine.dispose()


def test_scoped_pull_rebases_legacy_cursor_and_never_advances_node_cursor(mobile_sync):
    client, viewer, db, factory = mobile_sync
    gu = client.post("/sync/pull", json={"since_cursor": 900})
    assert gu.status_code == 200, gu.text
    first = gu.json()["data"]
    status = client.get("/sync/status").json()["data"]
    assert status["source"] == first["source"] == "host"
    assert status["runtime_scope"] == first["runtime_scope"] == "enterprise_life"
    for key in (
        "sync_mode",
        "desktop_required",
        "executor_required",
        "standalone_supported",
        "mobile_flow_parity",
        "desktop_executor",
    ):
        assert status[key] == first[key]
    assert first["desktop_required"] is True
    assert first["standalone_supported"] is False
    assert first["mobile_flow_parity"] is False
    assert first["cursor_scope"] == "account"
    assert 0 < first["cursor"] < 900
    assert [r["payload"]["body"] for r in first["changes"]] == ["team one"]
    assert first["im_changes"] == first["changes"]
    assert [r["id"] for r in first["approvals"]] == [1]
    assert {r["id"] for r in first["shipments"]} == {1, 2}
    assert [r["content"] for r in first["ai_changes"]] == ["transcript1"]
    assert [r["body"] for r in first["circle_posts"]] == ["post1"]

    assert client.post("/sync/pull", json={"since_cursor": 900}).json()["data"]["changes"] == []
    assert client.post("/sync/ack", json={"cursor": first["cursor"] + 1}).status_code == 409
    assert (
        client.post("/sync/ack", json={"cursor": first["cursor"]}).json()["data"]["acked"]
        == first["cursor"]
    )
    assert client.post("/sync/ack", json={"cursor": 0}).json()["data"]["acked"] == first["cursor"]
    assert db.get_status()["remote_cursor"] == 902
    viewer.id, viewer.tenant_id = 3, 22
    assert client.get("/sync/status").json()["data"]["remote_cursor"] == 0
    assert client.post("/sync/ack", json={"cursor": first["cursor"]}).status_code == 409
    second = client.post("/sync/pull", json={"since_cursor": 900}).json()["data"]
    assert [r["payload"]["body"] for r in second["changes"]] == ["team two"]
    assert [r["id"] for r in second["approvals"]] == [3]
    assert second["shipments"] == []
    assert [r["content"] for r in second["ai_changes"]] == ["transcript3"]
    assert [r["body"] for r in second["circle_posts"]] == ["post3"]
    viewer.tenant_id = 11
    assert client.get("/sync/status").status_code == 403


def test_empty_sync_handshake_requires_current_host_identity(mobile_sync):
    client, viewer, db, factory = mobile_sync
    before = db.get_status()
    response = client.post("/sync/push", json={"items": []})
    assert response.status_code == 200
    assert response.json()["data"] == {"written": 0, "apply": {}}
    assert db.get_status() == before

    viewer.tenant_id = 22
    assert client.post("/sync/push", json={"items": []}).status_code == 403
    viewer.tenant_id = 11
    with factory.begin() as session:
        session.get(User, viewer.id).is_active = False
    assert client.post("/sync/push", json={"items": []}).status_code == 403

    viewer.id = 999
    assert client.post("/sync/push", json={"items": []}).status_code == 403
    with patch("app.db.session.get_host_db", side_effect=OSError("unavailable")):
        response = client.post("/sync/push", json={"items": []})
    assert response.status_code == 503
    assert response.json()["success"] is False
    assert db.get_status() == before


def test_mobile_conflicts_require_current_membership_and_original_local_receipt(mobile_sync):
    client, viewer, db, factory = mobile_sync
    originals = db.get_changes()
    db.enqueue_inbox(
        [*originals, {"entity_type": "approval", "entity_id": "17", "payload": {"id": 17}}]
    )
    for row in db.get_pending_inbox():
        db.mark_inbox_conflict(row["id"], "internal reason")
    items = client.get("/sync/conflicts").json()["data"]["items"]
    assert len(items) == 1
    assert items[0]["entity_id"] == originals[0]["entity_id"]
    assert "internal reason" not in str(items)
    assert client.get("/sync/status").json()["data"]["conflict_count"] == 1
    with factory.begin() as session:
        session.query(ImConversationMember).filter_by(user_id=viewer.id).delete()
    assert client.get("/sync/conflicts").json()["data"]["items"] == []
    assert len(db.list_conflicts(10)) == 3


def test_mobile_conflict_preview_counts_all_current_originals_in_one_pass(mobile_sync, monkeypatch):
    client, viewer, db, factory = mobile_sync
    own, foreign = db.get_changes()
    conv = own["payload"]["conversation_id"]
    mismatch = {**own, "payload": {**own["payload"], "body": "different from original"}}

    def add_conflicts(rows):
        db.enqueue_inbox(rows)
        for row in db.get_pending_inbox():
            db.mark_inbox_conflict(row["id"], "internal reason")

    scans = []
    read_rows = SyncDb.mobile_im_rows

    def track_scan(store, conversations, **kwargs):
        scans.append((tuple(conversations), kwargs["since"]))
        yield from read_rows(store, conversations, **kwargs)

    monkeypatch.setattr(SyncDb, "mobile_im_rows", track_scan)
    add_conflicts([foreign, mismatch])
    cursor = foreign["id"]
    expected_ids = []
    for total in (0, 49, 50, 51, 80):
        with factory() as session:
            service = ImApplicationService(session)
            for number in range(len(expected_ids), total):
                message = service.send_message(conv, viewer.id, f"conflict {number}")
                expected_ids.append(str(message["message"]["id"]))
        rows = db.get_changes(since_cursor=cursor)
        if rows:
            cursor = rows[-1]["id"]
            add_conflicts(rows)
        scans.clear()
        response = client.get("/sync/conflicts")
        assert response.status_code == 200
        page = response.json()["data"]
        assert page["total"] == total
        assert page["truncated"] is (total > 50)
        assert [item["entity_id"] for item in page["items"]] == expected_ids[::-1][:50]
        assert len(scans) == 1
    assert client.get("/sync/status").json()["data"]["conflict_count"] == 80
    with factory.begin() as session:
        session.query(ImConversationMember).filter_by(user_id=viewer.id).delete()
    revoked = client.get("/sync/conflicts").json()["data"]
    assert revoked == {"items": [], "total": 0, "truncated": False}
    assert len(db.list_conflicts(100)) == 82


def test_sync_store_unavailable_reports_failure_to_each_mobile_operation(mobile_sync):
    client, viewer, db, factory = mobile_sync
    with patch("app.db.xcmax_sync.SyncDb", side_effect=OSError("unavailable")):
        for method, path, data in (
            ("GET", "/sync/status", None),
            ("GET", "/sync/conflicts", None),
            ("POST", "/sync/pull", {}),
            ("POST", "/sync/ack", {"cursor": 0}),
        ):
            response = client.request(method, path, json=data)
            assert response.status_code == 503
            assert response.json()["success"] is False


def test_transcript_read_failure_preserves_delivery_until_full_page_can_replay(mobile_sync):
    client, viewer, db, factory = mobile_sync
    engine = factory.kw["bind"]
    scope = (viewer.id, viewer.tenant_id)
    before = db.mobile_progress(*scope)
    request = {"since_cursor": before["delivered"]}
    failures = []

    def fail_transcript_read(conn, cursor, statement, parameters, context, executemany):
        if f"FROM {AIConversation.__tablename__} JOIN " in statement:
            failures.append(statement)
            raise OSError("transcript temporarily unavailable")

    event.listen(engine, "before_cursor_execute", fail_transcript_read)
    try:
        response = client.post("/sync/pull", json=request)
        assert failures
        assert response.status_code == 503, response.text
        assert response.json()["success"] is False
        assert db.mobile_progress(*scope) == before
    finally:
        event.remove(engine, "before_cursor_execute", fail_transcript_read)

    replay = client.post("/sync/pull", json=request)
    assert replay.status_code == 200, replay.text
    page = replay.json()["data"]
    assert [item["content"] for item in page["ai_changes"]] == ["transcript1"]
    assert [item["payload"]["body"] for item in page["im_changes"]] == ["team one"]
    assert db.mobile_progress(*scope)["delivered"] == page["cursor"]
    ack = client.post("/sync/ack", json={"cursor": page["cursor"]})
    assert ack.json()["data"]["acked"] == page["cursor"]
    following = client.post("/sync/pull", json={"since_cursor": page["cursor"]})
    assert following.json()["data"]["im_changes"] == []
