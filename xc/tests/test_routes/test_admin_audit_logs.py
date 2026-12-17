"""管理员审计日志 API。"""

from __future__ import annotations

import csv
import gc
import io
import json
import os
import tempfile
import weakref
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.infrastructure.auth.dependencies import get_logged_in_user
from tests.fixtures.backend_ci_isolation import isolated_login_host_db as isolated_login_host_db


@pytest.fixture(autouse=True)
def _disable_lan_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LAN_GUARD_ENABLED", "0")
    from app.security.lan_config import reset_lan_config_cache
    from app.security.lan_settings_store import LanSettingsOverride

    monkeypatch.setattr(
        "app.security.lan_settings_store.load_overrides",
        lambda: LanSettingsOverride(enabled=False),
    )
    reset_lan_config_cache()


def test_admin_audit_logs_requires_auth(client: TestClient) -> None:
    resp = client.get("/api/admin/audit-logs")
    assert resp.status_code == 401


def test_admin_audit_logs_csv_export(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    log_file = tmp_path / "audit.jsonl"
    log_file.write_text(
        json.dumps({"action": "auth_login", "success": True, "user_id": "u1"}) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("AUDIT_LOG_PATH", str(log_file))

    def _fake_admin(_request=None):
        return SimpleNamespace(id=1, username="admin", role="admin", tier="admin", tenant_id=None)

    client.app.dependency_overrides[get_logged_in_user] = _fake_admin
    try:
        resp = client.get("/api/admin/audit-logs?format=csv&limit=10")
        assert resp.status_code == 200, resp.text
        assert "text/csv" in resp.headers.get("content-type", "")
        assert "auth_login" in resp.text
    finally:
        client.app.dependency_overrides.pop(get_logged_in_user, None)


def test_admin_csv_escapes_headers_and_text_without_changing_receipt(tmp_path, monkeypatch):
    from fastapi import FastAPI

    from app.fastapi_routes.domains.admin_audit.admin_audit_routes import router

    path = tmp_path / "audit.jsonl"
    record = {
        "audit_id": 31,
        "=label": "+first",
        "'=label": "literal",
        "actor": "  @operator",
        "amount": -17,
        "action": "normal, text",
        "note": "-label",
    }
    original = (json.dumps(record) + "\n").encode()
    path.write_bytes(original)
    monkeypatch.setenv("AUDIT_LOG_PATH", str(path))
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_logged_in_user] = lambda: SimpleNamespace(
        role="admin", tier="admin", tenant_id=None
    )
    with TestClient(app) as client:
        response = client.get("/api/admin/audit-logs?format=csv")
        assert response.status_code == 200
        assert list(csv.DictReader(io.StringIO(response.text))) == [
            {
                "audit_id": "31",
                "''=label": "'+first",
                "'=label": "literal",
                "actor": "'  @operator",
                "amount": "-17",
                "action": "normal, text",
                "note": "'-label",
            }
        ]
        receipt = client.get("/api/admin/audit-logs/31")
        assert receipt.status_code == 200
        assert receipt.json()["data"] == record
    assert path.read_bytes() == original


def test_admin_audit_logs_returns_items(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    log_file = tmp_path / "audit.jsonl"
    log_file.write_text(
        json.dumps({"action": "auth_login", "success": True}) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("AUDIT_LOG_PATH", str(log_file))

    def _fake_admin(_request=None):
        return SimpleNamespace(id=1, username="admin", role="admin", tier="admin", tenant_id=None)

    client.app.dependency_overrides[get_logged_in_user] = _fake_admin
    try:
        resp = client.get("/api/admin/audit-logs?limit=10")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body.get("success") is True
        assert body["data"]["total"] >= 1
    finally:
        client.app.dependency_overrides.pop(get_logged_in_user, None)


def test_audit_source_reports_corrupt_or_unavailable(tmp_path, monkeypatch):
    from app.domain.app_pure.audit_log_reader import (
        AuditSourceUnavailable,
        export_audit_log_csv,
        list_audit_log_entries,
    )

    monkeypatch.setenv("AUDIT_LOG_PATH", str(tmp_path))
    assert list_audit_log_entries()["source_status"] == "unavailable"
    path = tmp_path / "audit.jsonl"
    monkeypatch.setenv("AUDIT_LOG_PATH", str(path))
    assert list_audit_log_entries()["source_status"] == "not_found"
    path.write_text('{"action":"valid"}\n{broken', encoding="utf-8")
    data = list_audit_log_entries()
    assert data["source_status"] == "partial" and data["total"] == 1
    with pytest.raises(AuditSourceUnavailable):
        export_audit_log_csv()


def test_audit_list_matches_latest_first_pagination_and_partial_total(tmp_path, monkeypatch):
    from app.domain.app_pure.audit_log_reader import list_audit_log_entries

    path = tmp_path / "audit.jsonl"
    monkeypatch.setenv("AUDIT_LOG_PATH", str(path))
    count = 140
    rows = [{"audit_id": i, "action": f"event-{i}"} for i in range(count)]
    expected_ids = list(reversed(range(count)))

    for corrupt in (False, True):
        payload = bytearray()
        for i, row in enumerate(rows):
            payload.extend(json.dumps(row).encode("utf-8") + b"\n")
            if corrupt and i == 37:
                payload.extend(b"{broken json}\n")
        path.write_bytes(payload)
        expected_status = "partial" if corrupt else "ready"

        for offset, limit in [
            (0, 1),
            (0, 25),
            (17, 13),
            (100, 17),
            (139, 5),
            (140, 5),
            (10_000, 5),
        ]:
            data = list_audit_log_entries(limit=limit, offset=offset)
            assert [row["audit_id"] for row in data["items"]] == expected_ids[
                offset : offset + limit
            ]
            assert data["total"] == count
            assert data["source_status"] == expected_status
            assert data["path_configured"] is True


def test_audit_list_scan_does_not_retain_all_parsed_objects(tmp_path, monkeypatch):
    from app.domain.app_pure import audit_log_reader

    path = tmp_path / "audit.jsonl"
    count = 120
    path.write_bytes(
        b"".join(
            json.dumps({"audit_id": i, "action": "x" * 32}).encode("utf-8") + b"\n"
            for i in range(count)
        )
    )
    monkeypatch.setenv("AUDIT_LOG_PATH", str(path))

    real_loads = json.loads
    refs = []
    scan_calls = 0
    max_live = 0

    class TrackedDict(dict):
        pass

    def tracked_loads(value, **kwargs):
        nonlocal scan_calls, max_live
        if scan_calls < count:
            gc.collect()
            live = sum(ref() is not None for ref in refs)
            max_live = max(max_live, live)
        scan_calls += 1

        def track_object(pairs):
            obj = TrackedDict(pairs)
            refs.append(weakref.ref(obj))
            return obj

        kwargs["object_hook"] = track_object
        return real_loads(value, **kwargs)

    monkeypatch.setattr(audit_log_reader.json, "loads", tracked_loads)
    data = audit_log_reader.list_audit_log_entries(limit=10, offset=80)

    assert data["total"] == count
    assert [row["audit_id"] for row in data["items"]] == list(range(39, 29, -1))
    # At most the previous loop local can remain alive while the next line is decoded.
    assert max_live <= 1


def test_audit_deep_page_reads_only_current_index_window_and_cleans_up(tmp_path, monkeypatch):
    from app.domain.app_pure import audit_log_reader

    path = tmp_path / "audit.jsonl"
    count = 140
    path.write_bytes(
        b"".join(json.dumps({"audit_id": i}).encode("utf-8") + b"\n" for i in range(count))
    )
    monkeypatch.setenv("AUDIT_LOG_PATH", str(path))

    real_temporary_file = tempfile.TemporaryFile
    indices = []
    source_opens = []

    class IndexSpy:
        def __init__(self, stream):
            self.stream = stream
            self.read_sizes = []
            self.closed = False

        def __enter__(self):
            self.stream.__enter__()
            return self

        def __exit__(self, *exc_info):
            self.closed = True
            return self.stream.__exit__(*exc_info)

        def read(self, size=-1):
            self.read_sizes.append(size)
            return self.stream.read(size)

        def seek(self, *args):
            return self.stream.seek(*args)

        def write(self, data):
            return self.stream.write(data)

        def flush(self):
            return self.stream.flush()

        def __getattr__(self, name):
            return getattr(self.stream, name)

    def tracking_temporary_file(*args, **kwargs):
        index = IndexSpy(real_temporary_file(*args, **kwargs))
        indices.append(index)
        return index

    real_path_open = open

    def tracking_path_open(target, *args, **kwargs):
        if target == path:
            source_opens.append((args, kwargs))
        return real_path_open(target, *args, **kwargs)

    monkeypatch.setattr(tempfile, "TemporaryFile", tracking_temporary_file)
    monkeypatch.setattr(audit_log_reader, "open", tracking_path_open, raising=False)

    data = audit_log_reader.list_audit_log_entries(limit=10, offset=120)

    assert [row["audit_id"] for row in data["items"]] == list(range(19, 9, -1))
    assert data["total"] == count
    assert len(source_opens) == 1

    assert len(indices) == 1, "valid line offsets must be spilled to a temporary index"
    index = indices[0]
    assert index.closed is True
    # Never read the offset prefix skipped by a deep page into memory.
    record_size = audit_log_reader._INDEX_RECORD.size
    assert index.read_sizes
    assert all(0 <= size <= 10 * record_size for size in index.read_sizes)
    assert sum(index.read_sizes) <= 10 * record_size


@pytest.mark.parametrize("change", ["overwrite", "truncate", "replace", "unlink", "append"])
def test_audit_readback_rejects_any_source_change_during_request(tmp_path, monkeypatch, change):
    from app.domain.app_pure import audit_log_reader

    path = tmp_path / "audit.jsonl"
    replacement = tmp_path / "replacement.jsonl"
    count = 12
    path.write_bytes(
        b"".join(json.dumps({"audit_id": f"{i:03d}"}).encode("utf-8") + b"\n" for i in range(count))
    )
    monkeypatch.setenv("AUDIT_LOG_PATH", str(path))

    real_index = audit_log_reader._INDEX_RECORD
    changed = False

    def mutate_source() -> None:
        nonlocal changed
        if changed:
            return
        changed = True
        if change == "overwrite":
            needle = b'"011"'
            contents = path.read_bytes()
            position = contents.find(needle)
            assert position >= 0
            with path.open("r+b") as stream:
                stream.seek(position)
                stream.write(b'"999"')
        elif change == "truncate":
            contents = path.read_bytes()
            with path.open("r+b") as stream:
                stream.truncate(len(contents) // 2)
        elif change == "replace":
            replacement.write_bytes(b'{"audit_id":"different"}\n')
            os.replace(replacement, path)
        elif change == "unlink":
            path.unlink()
        else:
            with path.open("ab") as stream:
                stream.write(b'{"audit_id":"appended"}\n')

    class ChangeBeforePageReads:
        size = real_index.size

        def pack(self, *args):
            return real_index.pack(*args)

        def iter_unpack(self, buffer):
            mutate_source()
            return real_index.iter_unpack(buffer)

    monkeypatch.setattr(audit_log_reader, "_INDEX_RECORD", ChangeBeforePageReads())
    data = audit_log_reader.list_audit_log_entries(limit=10, offset=0)

    assert data["source_status"] == "unavailable"
    assert data["items"] == [] and data["total"] == 0


def test_audit_list_malformed_rows_stay_partial_without_changing_total(tmp_path, monkeypatch):
    from app.domain.app_pure.audit_log_reader import (
        AuditSourceUnavailable,
        export_audit_log_csv,
        list_audit_log_entries,
        read_audit_receipt,
    )

    path = tmp_path / "audit.jsonl"
    monkeypatch.setenv("AUDIT_LOG_PATH", str(path))
    path.write_bytes(
        b'{"audit_id":0}\n'
        b"{broken}\n"
        b"[1,2,3]\n"
        b"null\n"
        b'"scalar"\n'
        b"\xff\xfe\n"
        b'{"audit_id":1}\n'
        b" \t\r\n"
        b'{"audit_id":2}'
    )

    data = list_audit_log_entries()
    assert data["items"] == [{"audit_id": 1}, {"audit_id": 0}]
    assert data["total"] == 2
    assert data["source_status"] == "partial"
    with pytest.raises(AuditSourceUnavailable, match="partial"):
        read_audit_receipt(1)
    with pytest.raises(AuditSourceUnavailable, match="partial"):
        export_audit_log_csv()


def test_audit_list_keeps_not_configured_missing_and_non_file_semantics(tmp_path, monkeypatch):
    from app.domain.app_pure.audit_log_reader import list_audit_log_entries

    monkeypatch.delenv("AUDIT_LOG_PATH", raising=False)
    assert list_audit_log_entries() == {
        "items": [],
        "total": 0,
        "path_configured": False,
        "source_status": "not_configured",
    }

    path = tmp_path / "missing.jsonl"
    monkeypatch.setenv("AUDIT_LOG_PATH", str(path))
    missing = list_audit_log_entries()
    assert missing["source_status"] == "not_found"
    assert missing["path_configured"] is True
    assert missing["items"] == [] and missing["total"] == 0

    monkeypatch.setenv("AUDIT_LOG_PATH", str(tmp_path))
    directory = list_audit_log_entries()
    assert directory["source_status"] == "unavailable"
    assert directory["path_configured"] is True
    assert directory["items"] == [] and directory["total"] == 0


def test_audit_not_configured_does_not_require_temporary_index(monkeypatch):
    from app.domain.app_pure import audit_log_reader

    monkeypatch.delenv("AUDIT_LOG_PATH", raising=False)

    def fail_temporary_file(*args, **kwargs):
        raise AssertionError("no index is needed without a configured source")

    monkeypatch.setattr(tempfile, "TemporaryFile", fail_temporary_file)
    data = audit_log_reader.list_audit_log_entries()
    assert data["source_status"] == "not_configured"
    assert data["items"] == [] and data["total"] == 0


def test_audit_scan_detects_mutation_outside_requested_page(tmp_path, monkeypatch):
    from app.domain.app_pure import audit_log_reader

    path = tmp_path / "audit.jsonl"
    original = b"".join(
        json.dumps({"audit_id": f"{i:03d}"}).encode("utf-8") + b"\n" for i in range(20)
    )
    path.write_bytes(original)
    monkeypatch.setenv("AUDIT_LOG_PATH", str(path))
    real_open = open
    mutated = False

    class MutatingDuringScan:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            self.stream.__enter__()
            return self

        def __exit__(self, *exc_info):
            return self.stream.__exit__(*exc_info)

        def __iter__(self):
            return self

        def __next__(self):
            nonlocal mutated
            line = next(self.stream)
            if not mutated:
                mutated = True
                with path.open("r+b") as writer:
                    writer.seek(0)
                    writer.write(b'{"audit_id":999}')
            return line

        def __getattr__(self, name):
            return getattr(self.stream, name)

    def mutating_open(target, *args, **kwargs):
        stream = real_open(target, *args, **kwargs)
        if target == path and "rb" in args:
            return MutatingDuringScan(stream)
        return stream

    monkeypatch.setattr(audit_log_reader, "open", mutating_open, raising=False)
    data = audit_log_reader.list_audit_log_entries()
    assert data["source_status"] == "unavailable"
    assert data["items"] == [] and data["total"] == 0


def test_audit_source_read_oserror_remains_unavailable(tmp_path, monkeypatch):
    from app.domain.app_pure import audit_log_reader

    path = tmp_path / "audit.jsonl"
    path.write_bytes(b'{"audit_id":1}\n{"audit_id":2}\n')
    monkeypatch.setenv("AUDIT_LOG_PATH", str(path))
    real_open = open

    class FailingAfterFirstRead:
        def __init__(self, stream):
            self.stream = stream
            self.reads = 0

        def __enter__(self):
            self.stream.__enter__()
            return self

        def __exit__(self, *exc_info):
            return self.stream.__exit__(*exc_info)

        def __iter__(self):
            return self

        def __next__(self):
            self.reads += 1
            if self.reads == 2:
                raise OSError("simulated read failure")
            return next(self.stream)

        def __getattr__(self, name):
            return getattr(self.stream, name)

    def failing_open(target, *args, **kwargs):
        stream = real_open(target, *args, **kwargs)
        if target == path and "rb" in args:
            return FailingAfterFirstRead(stream)
        return stream

    monkeypatch.setattr(audit_log_reader, "open", failing_open, raising=False)
    data = audit_log_reader.list_audit_log_entries()
    assert data["source_status"] == "unavailable"
    assert data["items"] == [] and data["total"] == 0


def test_audit_index_io_errors_are_reported_as_unavailable(tmp_path, monkeypatch):
    from app.domain.app_pure.audit_log_reader import (
        AuditSourceUnavailable,
        export_audit_log_csv,
        list_audit_log_entries,
    )

    path = tmp_path / "audit.jsonl"
    path.write_bytes(b'{"audit_id":1}\n')
    monkeypatch.setenv("AUDIT_LOG_PATH", str(path))

    def fail_temporary_file(*args, **kwargs):
        raise OSError("index unavailable")

    monkeypatch.setattr(tempfile, "TemporaryFile", fail_temporary_file)
    assert list_audit_log_entries()["source_status"] == "unavailable"
    with pytest.raises(AuditSourceUnavailable, match="unavailable"):
        export_audit_log_csv()


def test_audit_csv_still_caps_latest_first_export_at_2000_rows(tmp_path, monkeypatch):
    from app.domain.app_pure.audit_log_reader import export_audit_log_csv

    path = tmp_path / "audit.jsonl"
    count = 2005
    path.write_bytes(
        b"".join(
            json.dumps({"audit_id": i, "action": f"event-{i}"}).encode("utf-8") + b"\n"
            for i in range(count)
        )
    )
    monkeypatch.setenv("AUDIT_LOG_PATH", str(path))

    rows = list(csv.DictReader(io.StringIO(export_audit_log_csv(limit=5000))))
    assert len(rows) == 2000
    assert rows[0]["audit_id"] == "2004"
    assert rows[-1]["audit_id"] == "5"


def test_audit_readback_refuses_whitespace_only_partial_tail(tmp_path, monkeypatch):
    from app.domain.app_pure.audit_log_reader import (
        AuditSourceUnavailable,
        export_audit_log_csv,
        list_audit_log_entries,
        read_audit_receipt,
    )

    path = tmp_path / "audit.jsonl"
    monkeypatch.setenv("AUDIT_LOG_PATH", str(path))
    path.write_bytes(b'{"audit_id":17}\r\n \t\r\n')
    assert read_audit_receipt(17) == {"audit_id": 17}
    with path.open("ab") as stream:
        stream.write(b" \t")
    data = list_audit_log_entries()
    assert data["items"] == [{"audit_id": 17}]
    assert data["source_status"] == "partial"
    with pytest.raises(AuditSourceUnavailable, match="partial"):
        read_audit_receipt(17)
    with pytest.raises(AuditSourceUnavailable, match="partial"):
        export_audit_log_csv()


def test_admin_audit_csv_honors_export_and_list_limits(tmp_path, monkeypatch):
    from fastapi import FastAPI

    from app.fastapi_routes.domains.admin_audit.admin_audit_routes import router

    path = tmp_path / "audit.jsonl"
    path.write_text("".join(json.dumps({"audit_id": i}) + "\n" for i in range(501)))
    monkeypatch.setenv("AUDIT_LOG_PATH", str(path))
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_logged_in_user] = lambda: SimpleNamespace(
        role="admin", tier="admin", tenant_id=None
    )
    with TestClient(app) as client:
        endpoint = "/api/admin/audit-logs"
        for query, count in [
            ("format=csv&limit=500", 500),
            ("format=csv", 500),
            ("format=csv&limit=1", 1),
        ]:
            response = client.get(endpoint + "?" + query)
            assert response.status_code == 200
            rows = list(csv.DictReader(io.StringIO(response.text)))
            assert len(rows) == count
            assert rows[0]["audit_id"] == "500"
        assert client.get(endpoint + "?limit=201").status_code == 422
        assert client.get(endpoint + "?format=csv&limit=2001").status_code == 422


def test_admin_audit_routes_match_published_openapi():
    from fastapi import FastAPI

    from app.fastapi_routes.domains.admin_audit.admin_audit_routes import router

    app = FastAPI()
    app.include_router(router)
    spec = Path(__file__).resolve().parents[2] / "assets/contracts/openapi.json"
    published = json.loads(spec.read_text(encoding="utf-8"))
    for path, operations in app.openapi()["paths"].items():
        assert published["paths"][path] == operations


def test_admin_audit_csv_refuses_incomplete_source(client, tmp_path, monkeypatch):
    path = tmp_path / "audit.jsonl"
    path.write_text('{"action":"valid"}\n{broken', encoding="utf-8")
    monkeypatch.setenv("AUDIT_LOG_PATH", str(path))
    client.app.dependency_overrides[get_logged_in_user] = lambda: SimpleNamespace(
        id=1, username="admin", role="admin", tier="admin", tenant_id=None
    )
    try:
        listed = client.get("/api/admin/audit-logs")
        assert listed.json()["data"]["source_status"] == "partial"
        exported = client.get("/api/admin/audit-logs?format=csv")
        assert exported.status_code == 503
    finally:
        client.app.dependency_overrides.pop(get_logged_in_user, None)


def test_read_persisted_receipt_by_id(tmp_path, monkeypatch, isolated_login_host_db):
    from fastapi import FastAPI

    from app.db.models.user import User
    from app.db.session import get_host_db
    from app.fastapi_routes.domains.admin_audit.admin_audit_routes import router
    from app.infrastructure.session.session_manager import SessionManager
    from app.utils.logging.audit_logger import audit_log

    path = tmp_path / "audit.jsonl"
    monkeypatch.setenv("AUDIT_LOG_PATH", str(path))
    receipt = audit_log("tool.revoked", actor_id="operator", details={"password": "test-only"})
    assert isinstance(receipt, int)
    app = FastAPI()
    app.include_router(router)
    manager = SessionManager()
    monkeypatch.setattr(
        "app.application.facades.session_facade.get_session_service", lambda: manager
    )
    with get_host_db() as db:
        account = User(username="audit-admin", password="unused", role="admin", tier="admin")
        db.add(account)
        db.flush()
        user_id = account.id
        session_id = manager.create_session_with_db(db, user_id)["session_id"]
    with TestClient(app, headers={"X-Session-ID": session_id}) as client:
        url = f"/api/admin/audit-logs/{receipt}"
        response = client.get(url)
        assert response.status_code == 200
        assert response.json()["audit_id"] == str(receipt)
        assert response.json()["data"] == json.loads(path.read_bytes())
        listed = client.get("/api/admin/audit-logs").json()["data"]["items"]
        assert listed == [response.json()["data"]]
        assert listed[0]["actor"] == "operator"
        assert listed[0]["details"] == {}
        assert client.get("/api/admin/audit-logs/0").status_code == 404

        record = path.read_bytes()
        path.write_bytes(record * 2)
        response = client.get(url)
        assert response.status_code == 503
        assert response.json()["source_status"] == "ambiguous_receipt"
        path.write_bytes(record + b"{")
        response = client.get(url)
        assert response.status_code == 503
        assert response.json()["source_status"] == "partial"
        path.unlink()
        assert client.get(url).status_code == 503
        path.write_bytes(record)
        with get_host_db() as db:
            db.get(User, user_id).tier = "enterprise"
        assert client.get(url).status_code == 403
        assert manager.delete_session(session_id)
        assert client.get(url).status_code == 401


@pytest.mark.parametrize("suffix", ["", "?format=csv", "/1", "/ai_action_audit/1"])
def test_global_audit_requires_platform_scope(suffix, tmp_path, monkeypatch):
    from fastapi import FastAPI

    from app.fastapi_routes.domains.admin_audit.admin_audit_routes import router

    monkeypatch.setenv("AUDIT_LOG_PATH", str(tmp_path / "audit.jsonl"))
    app = FastAPI()
    app.include_router(router)
    actor = SimpleNamespace(role="admin", tier="enterprise", tenant_id=17)
    app.dependency_overrides[get_logged_in_user] = lambda: actor
    with TestClient(app) as client:
        assert client.get("/api/admin/audit-logs" + suffix).status_code == 403


def test_admin_sql_audit_read_uses_exact_host_source(tmp_path, monkeypatch):
    from contextlib import contextmanager

    from fastapi import FastAPI
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import Session

    from app.domain.shared_services.ai_action_audit_service import (
        ensure_ai_action_audit_table,
        write_ai_action,
    )
    from app.fastapi_routes.domains.admin_audit.admin_audit_routes import router

    engine = create_engine("sqlite:///" + str(tmp_path / "audit.db"))
    ensure_ai_action_audit_table(engine)

    @contextmanager
    def database():
        with Session(engine) as db, db.begin():
            yield db

    monkeypatch.setattr("app.db.session.get_host_db", database)
    with database() as db:
        receipt = write_ai_action(
            db,
            "4",
            "approval.submit_ai_workflow",
            {"request_no": "approved", "api_key": "not-returned"},
            return_id=True,
        )
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_logged_in_user] = lambda: SimpleNamespace(
        role="admin", tier="admin", tenant_id=None
    )
    with TestClient(app) as reader:
        path = "/api/admin/audit-logs/" + receipt.replace(":", "/")
        body = reader.get(path).json()
        assert body["audit_id"] == receipt
        assert body["data"]["payload"] == {"request_no": "approved"}
        assert reader.get("/api/admin/audit-logs/ai_action_audit/999").status_code == 404
        with database() as db:
            db.execute(text("DROP TABLE ai_action_audit"))
        assert reader.get(path).status_code == 503
    engine.dispose()


def test_audit_first_page_indexes_only_its_window_and_preserves_large_rows(tmp_path, monkeypatch):
    from app.domain.app_pure import audit_log_reader as reader

    path = tmp_path / "audit.jsonl"
    monkeypatch.setenv("AUDIT_LOG_PATH", str(path))
    rows = [{"audit_id": i, "detail": "货" * (2048 if i == 99 else 2)} for i in range(100)]
    path.write_bytes(
        b"not-json\n"
        + b"".join((json.dumps(item, ensure_ascii=False) + "\n").encode() for item in rows)
    )
    real_file = tempfile.TemporaryFile
    sizes = []

    class MeasuredIndex:
        def __init__(self, file):
            self.file = file

        def __enter__(self):
            return self.file

        def __exit__(self, *exc):
            self.file.seek(0, os.SEEK_END)
            sizes.append(self.file.tell())
            self.file.close()

    monkeypatch.setattr(tempfile, "TemporaryFile", lambda **kw: MeasuredIndex(real_file(**kw)))
    result = reader.list_audit_log_entries(limit=5)
    assert result["total"] == 100 and result["source_status"] == "partial"
    assert result["items"] == rows[-5:][::-1]
    assert sizes == [5 * reader._INDEX_RECORD_SIZE]
    assert reader.list_audit_log_entries(limit=5, offset=90)["items"] == rows[5:10][::-1]
    with pytest.raises(reader.AuditSourceUnavailable, match="partial"):
        reader.export_audit_log_csv()


def test_audit_receipt_rejects_rotated_parent_directory(tmp_path, monkeypatch):
    from app.domain.app_pure import audit_log_reader as reader

    directory = tmp_path / "current"
    directory.mkdir()
    path = directory / "audit.jsonl"
    path.write_bytes(b'{"audit_id":1}\n')
    monkeypatch.setenv("AUDIT_LOG_PATH", str(path))
    loads = json.loads

    def rotate(line):
        record = loads(line)
        directory.rename(tmp_path / "previous")
        directory.mkdir()
        path.write_bytes(b'{"audit_id":2}\n')
        return record

    monkeypatch.setattr(reader.json, "loads", rotate)
    with pytest.raises(reader.AuditSourceUnavailable, match="unavailable"):
        reader.read_audit_receipt(1)
