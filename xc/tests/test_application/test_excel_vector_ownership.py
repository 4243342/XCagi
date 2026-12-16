"""Persistent object ownership with real host sessions and the original Excel services."""

import json
import os
import sqlite3
import uuid
from pathlib import Path
from urllib.parse import quote

import pandas as pd
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

from app.application.ai_chat.context_enrichment import inject_excel_vector_context
from app.application.excel_vector_app_service import (
    ExcelVectorIngestApplicationService,
    ExcelVectorSearchApplicationService,
    HashEmbedder,
)
from app.db.models.permission import Role
from app.domain.excel.vector_scope import ExcelVectorOwner
from app.infrastructure.persistence.pg_vector_store import PgVectorStore
from app.infrastructure.persistence.sqlite_vector_store import SQLiteVectorStore
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor


@pytest.fixture
def owners(trusted_actor):
    permissions = [
        f"tool.excel_vector_index.{action}" for action in ("execute", "query", "list", "delete")
    ]
    return [
        trusted_actor(tenant_id=tenant, role="excel-owner", permissions=permissions)
        for tenant in (7, 7, 8)
    ]


@pytest.fixture(params=("sqlite", "postgres"))
def native_store_factory(request, tmp_path):
    if request.param == "sqlite":
        yield lambda: SQLiteVectorStore(str(tmp_path / "vectors.db"))
        return
    url = os.environ.get("XCAGI_EXCEL_VECTOR_TEST_PG_URL", "")
    if not url:
        if os.environ.get("XCAGI_EXCEL_VECTOR_REQUIRE_PG") == "1":
            pytest.fail("Owned PostgreSQL acceptance is required")
        pytest.skip("Set XCAGI_EXCEL_VECTOR_TEST_PG_URL for native pgvector acceptance")
    control = create_engine(url)
    schema = "excel_owner_" + uuid.uuid4().hex
    with control.begin() as db:
        db.execute(text("CREATE SCHEMA " + schema))
    target = (
        url
        + ("&" if "?" in url else "?")
        + "options="
        + quote("-csearch_path=" + schema + ",public")
    )
    stores = []

    def create():
        store = PgVectorStore(target)
        stores.append(store)
        return store

    try:
        yield create
    finally:
        for store in stores:
            store._engine.dispose()
        with control.begin() as db:
            db.execute(text("DROP SCHEMA " + schema + " CASCADE"))
        control.dispose()


def _snapshot(store):
    if isinstance(store, SQLiteVectorStore):
        with store._get_conn() as db:
            return [
                tuple(row)
                for row in db.execute("SELECT * FROM excel_vector_chunks ORDER BY chunk_id")
            ]
    with store._engine.connect() as db:
        return [
            tuple(row)
            for row in db.execute(
                text(
                    "SELECT chunk_id,index_id,content,embedding::text,metadata::text,created_at FROM excel_vector_chunks ORDER BY chunk_id"
                )
            )
        ]


def test_native_services_reopen_and_enforce_actor_tenant_and_mod(
    tmp_path, owners, native_store_factory
):
    file = tmp_path / "owned.xlsx"
    pd.DataFrame({"item": ["private alpha", "private beta"]}).to_excel(file, index=False)
    store = native_store_factory()
    ingest = ExcelVectorIngestApplicationService(store, HashEmbedder(256))
    search = ExcelVectorSearchApplicationService(store, HashEmbedder(256))
    a, b, c = owners
    result = ingest.ingest_excel(str(file), index_id="original", runtime_context=a.context)
    assert result["success"], result
    assert search.query("original", "alpha", runtime_context=a.context)["hits"]
    for outsider in (b, c):
        assert (
            search.query("original", "alpha", runtime_context=outsider.context)["success"] is False
        )
        assert search.list_indexes(runtime_context=outsider.context)["indexes"] == []
        assert search.delete_index("original", runtime_context=outsider.context)["success"] is False
        assert (
            ingest.ingest_excel(str(file), index_id="original", runtime_context=outsider.context)[
                "success"
            ]
            is False
        )
    reopened = ExcelVectorSearchApplicationService(native_store_factory(), HashEmbedder(256))
    assert reopened.query("original", "alpha", runtime_context=a.context)["hits"]
    assert len(reopened.list_indexes(runtime_context=a.context)["indexes"]) == 1
    assert reopened.query("original", "alpha")["success"] is False
    assert reopened.list_indexes()["success"] is False
    assert reopened.delete_index("original")["success"] is False


def test_unbound_historical_rows_are_preserved_and_never_adopted(tmp_path):
    path = str(tmp_path / "legacy.db")
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE excel_vector_indexes(index_id TEXT PRIMARY KEY,name TEXT NOT NULL,source_file TEXT NOT NULL,created_at REAL NOT NULL,updated_at REAL NOT NULL,chunk_count INTEGER NOT NULL DEFAULT 0)"
        )
        db.execute(
            "CREATE TABLE excel_vector_chunks(chunk_id TEXT PRIMARY KEY,index_id TEXT NOT NULL,content TEXT NOT NULL,embedding TEXT NOT NULL,metadata TEXT NOT NULL,created_at REAL NOT NULL)"
        )
        db.execute(
            "INSERT INTO excel_vector_indexes VALUES('original','legacy','original.xlsx',1,1,1)"
        )
        db.execute(
            "INSERT INTO excel_vector_chunks VALUES('old','original','original payload','[1,0]','{}',1)"
        )
    store = SQLiteVectorStore(path)
    owner = ExcelVectorOwner("7", "1", "")
    assert store.list_indexes(owner=owner) == []
    assert store.delete_index("original", owner=owner) is False
    with pytest.raises(PermissionError):
        store.query("original", [1, 0], owner=owner)
    with pytest.raises(PermissionError):
        store.replace_index(
            "original",
            "adopted",
            "new.xlsx",
            [{"chunk_id": "new", "content": "new", "embedding": [1, 0]}],
            owner=owner,
        )
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT * FROM excel_vector_chunks").fetchone() == (
            "old",
            "original",
            "original payload",
            "[1,0]",
            "{}",
            1,
        )
        row = db.execute(
            "SELECT name,source_file,owner_tenant,owner_actor,owner_mod FROM excel_vector_indexes"
        ).fetchone()
        assert row == ("legacy", "original.xlsx", None, None, None)


def test_revocation_during_embedding_does_not_replace_original(
    tmp_path, owners, native_store_factory
):
    a = owners[0]
    file = tmp_path / "owned.xlsx"
    pd.DataFrame({"item": ["original"]}).to_excel(file, index=False)
    store = native_store_factory()
    ingest = ExcelVectorIngestApplicationService(store, HashEmbedder(256))
    assert ingest.ingest_excel(str(file), index_id="original", runtime_context=a.context)["success"]
    original = _snapshot(store)

    class RevokingEmbedder(HashEmbedder):
        def embed_texts(self, texts):
            with a.factory.begin() as db:
                role = db.query(Role).filter_by(name="excel-owner").one()
                role.permissions.clear()
            return super().embed_texts(texts)

    result = ExcelVectorIngestApplicationService(store, RevokingEmbedder(256)).ingest_excel(
        str(file), index_id="original", runtime_context=a.context
    )
    assert result["success"] is False
    assert _snapshot(store) == original


def test_chat_clears_stale_evidence_on_absent_or_denied_index():
    old = {"excel_vector_context": {"hits": [{"content": "stale"}]}}
    assert "excel_vector_context" not in inject_excel_vector_context("query", old)
    assert old["excel_vector_context"]["hits"]

    class Denied:
        def query(self, **kwargs):
            return {"success": False}

    assert "excel_vector_context" not in inject_excel_vector_context(
        "query", {**old, "excel_index_id": "original"}, search_service=Denied()
    )


def test_scoped_store_rejects_missing_owner_and_cross_mod(native_store_factory):
    store = native_store_factory()
    owner = ExcelVectorOwner("7", "1", "mod-a")
    other = ExcelVectorOwner("7", "1", "mod-b")
    vector = [1.0, *([0.0] * 255)]
    chunk = {"chunk_id": "one", "content": "original", "embedding": vector}
    store.replace_index("original", "name", "owned.xlsx", [chunk], owner=owner)
    with pytest.raises(PermissionError):
        store.query("original", vector)
    with pytest.raises(PermissionError):
        store.upsert_chunks("original", [chunk], owner=other)
    assert store.query("original", vector, owner=owner)[0]["content"] == "original"


def test_owned_replace_failure_preserves_both_indexes(native_store_factory):
    store = native_store_factory()
    owner = ExcelVectorOwner("7", "1", "mod-a")
    vector = [1.0, *([0.0] * 255)]
    store.replace_index(
        "original",
        "original",
        "original.xlsx",
        [{"chunk_id": "one", "content": "original", "embedding": vector}],
        owner=owner,
    )
    store.replace_index(
        "other",
        "other",
        "other.xlsx",
        [{"chunk_id": "two", "content": "other", "embedding": vector}],
        owner=owner,
    )
    before, indexes = _snapshot(store), store.list_indexes(owner=owner)
    with pytest.raises((sqlite3.IntegrityError, IntegrityError)):
        store.replace_index(
            "original",
            "changed",
            "changed.xlsx",
            [{"chunk_id": "two", "content": "replacement", "embedding": vector}],
            owner=owner,
        )
    assert _snapshot(store) == before
    assert store.list_indexes(owner=owner) == indexes


def test_concurrent_new_owners_cannot_replace_each_other(native_store_factory):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    store = native_store_factory()
    barrier = Barrier(2)
    vector = [1.0, *([0.0] * 255)]
    owners = [ExcelVectorOwner("7", actor, "mod-a") for actor in ("1", "2")]

    def publish(owner):
        barrier.wait(timeout=10)
        try:
            store.replace_index(
                "original",
                owner.actor_id,
                "owned.xlsx",
                [{"chunk_id": owner.actor_id, "content": owner.actor_id, "embedding": vector}],
                owner=owner,
            )
            return True
        except PermissionError:
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(publish, owners))
    assert sum(results) == 1
    winner = owners[results.index(True)]
    assert store.query("original", vector, owner=winner)[0]["content"] == winner.actor_id
    assert store.list_indexes(owner=owners[results.index(False)]) == []


def test_guarded_serving_validates_existing_columns_without_schema_writes(
    native_store_factory, monkeypatch
):
    store = native_store_factory()
    before = _snapshot(store)
    monkeypatch.setenv("XCAGI_OWNED_SOURCE_PROFILE", "guarded-host-v1")

    def forbidden(*args, **kwargs):
        raise AssertionError("guarded serving attempted a schema write")

    monkeypatch.setattr(type(store), "_ensure_tables", forbidden)
    reopened = native_store_factory()
    assert _snapshot(reopened) == before


def test_guarded_legacy_sqlite_never_migrates_or_claims_rows(tmp_path, monkeypatch):
    path = tmp_path / "unbound.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE excel_vector_indexes(index_id TEXT PRIMARY KEY)")
        db.execute("INSERT INTO excel_vector_indexes VALUES('original')")
    before = path.read_bytes()
    monkeypatch.setenv("XCAGI_OWNED_SOURCE_PROFILE", "guarded-host-v1")
    with pytest.raises(PermissionError, match="migration"):
        SQLiteVectorStore(str(path))
    assert path.read_bytes() == before


def test_query_revocation_cannot_retain_old_chat_evidence(
    tmp_path, owners, native_store_factory, monkeypatch
):
    a = owners[0]
    file = tmp_path / "owned.xlsx"
    pd.DataFrame({"item": ["original"]}).to_excel(file, index=False)
    store = native_store_factory()
    assert ExcelVectorIngestApplicationService(store, HashEmbedder(256)).ingest_excel(
        str(file), index_id="original", runtime_context=a.context
    )["success"]
    query = store.query

    def revoked(*args, **kwargs):
        result = query(*args, **kwargs)
        with a.factory.begin() as db:
            role = db.query(Role).filter_by(name="excel-owner").one()
            role.permissions.clear()
        return result

    monkeypatch.setattr(store, "query", revoked)
    result = inject_excel_vector_context(
        "original",
        {
            **a.context,
            "excel_index_id": "original",
            "excel_vector_context": {"hits": [{"content": "stale"}]},
        },
        search_service=ExcelVectorSearchApplicationService(store, HashEmbedder(256)),
    )
    assert "excel_vector_context" not in result


def test_original_http_approval_and_read_paths_keep_object_ownership(
    tmp_path, owners, native_store_factory, monkeypatch, local_tools
):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.application import excel_vector_app_service as services
    from app.application.agent_orchestrator import InMemoryAgentRunRepository
    from app.db.models.tenant import Tenant
    from app.fastapi_routes.excel_vector import router
    from tests.fixtures.approved_capability_client import ApprovedCapabilityClient

    a, b, _ = owners
    with a.factory.begin() as db:
        db.add(Tenant(id=7, code="owned-excel-http", owner_user_id=a.user_id))
    store = native_store_factory()
    ingest = ExcelVectorIngestApplicationService(store, HashEmbedder(256))
    search = ExcelVectorSearchApplicationService(store, HashEmbedder(256))
    monkeypatch.setattr(services, "_excel_vector_ingest_service_instance", ingest)
    monkeypatch.setattr(services, "_excel_vector_search_service_instance", search)
    repository = InMemoryAgentRunRepository()
    monkeypatch.setattr(
        "app.application.agent_orchestrator.orchestrator.get_agent_run_repository",
        lambda: repository,
    )
    monkeypatch.setenv("MODEL_USAGE_WALLET_BACKEND", "audit")
    monkeypatch.setenv("MODEL_USAGE_WALLET_REQUIRED", "0")
    monkeypatch.setenv("MODEL_USAGE_LEDGER_PATH", str(tmp_path / "usage.json"))
    file = tmp_path / "original.xlsx"
    pd.DataFrame({"item": ["owned original receipt"]}).to_excel(file, index=False)
    host = FastAPI()
    host.include_router(router)
    with TestClient(host, headers=a.headers) as client:
        approved = ApprovedCapabilityClient(client, repository, a)
        response = approved.post(
            "/api/excel/vector/ingest",
            json={"file_path": str(file), "index_id": "original"},
            headers={"Idempotency-Key": "native-owned-excel-ingest"},
        )
        assert response.status_code == 200 and response.json()["success"], response.text
        assert response.json()["run_id"]
        query = client.post(
            "/api/excel/vector/query", json={"index_id": "original", "query": "original"}
        )
        assert query.status_code == 200 and query.json()["hits"], query.text
        with TestClient(host, headers=b.headers) as other:
            denied = other.post(
                "/api/excel/vector/query", json={"index_id": "original", "query": "original"}
            )
            assert denied.json()["success"] is False, denied.text
            assert not denied.json().get("hits")
            listing = other.get("/api/excel/vector/indexes")
            assert listing.status_code == 200 and listing.json()["indexes"] == [], listing.text
        assert search.query("original", "original", runtime_context=a.context)["hits"]
        deleted = approved.delete("/api/excel/vector/indexes/original")
        assert deleted.status_code == 200 and deleted.json()["success"], deleted.text
        assert search.list_indexes(runtime_context=a.context)["indexes"] == []


def test_native_legacy_schema_migration_preserves_unbound_originals(native_store_factory):
    store = native_store_factory()
    owner = ExcelVectorOwner("7", "1", "mod-a")
    vector = [1.0, *([0.0] * 255)]
    store.replace_index(
        "original",
        "legacy",
        "legacy.xlsx",
        [{"chunk_id": "old", "content": "unbound original", "embedding": vector}],
        owner=owner,
    )
    before = _snapshot(store)
    statements = ["DROP INDEX idx_excel_vector_owner"] + [
        "ALTER TABLE excel_vector_indexes DROP COLUMN " + column
        for column in ("owner_tenant", "owner_actor", "owner_mod")
    ]
    if isinstance(store, SQLiteVectorStore):
        with store._get_conn() as db:
            for statement in statements:
                db.execute(statement)
    else:
        with store._engine.begin() as db:
            for statement in statements:
                db.execute(text(statement))
    reopened = native_store_factory()
    assert _snapshot(reopened) == before
    assert reopened.list_indexes(owner=owner) == []
    assert reopened.read_index_receipt("original", owner=owner) is None
    assert reopened.delete_index("original", owner=owner) is False
    with pytest.raises(PermissionError):
        reopened.replace_index(
            "original",
            "claimed",
            "new.xlsx",
            [{"chunk_id": "new", "content": "claim", "embedding": vector}],
            owner=owner,
        )
    assert _snapshot(reopened) == before


@pytest.mark.parametrize(
    "defect", ["none", "baseline", "owner", "target", "content", "count", "missing"]
)
@pytest.mark.parametrize(
    "workbook",
    [
        {"item": ["original content"]},
        {"item": ["00123", "00045"]},
        {"item": ["NA", "N/A", "NULL"]},
        {"id": [123, None], "item": ["a", "b"]},
    ],
    ids=["plain", "leading-zero", "literal-na", "numeric-with-blank"],
)
def test_independent_readback_rejects_changed_or_unavailable_evidence(
    tmp_path, owners, monkeypatch, defect, workbook
):
    from types import SimpleNamespace

    from app.application import excel_vector_app_service as services
    from app.application.excel_vector_verification import capture_excel_vector, verify_excel_vector

    store = SQLiteVectorStore(str(tmp_path / "verification.db"))
    ingest = ExcelVectorIngestApplicationService(store, HashEmbedder(256))
    search = ExcelVectorSearchApplicationService(store, HashEmbedder(256))
    monkeypatch.setattr(services, "_excel_vector_ingest_service_instance", ingest)
    monkeypatch.setattr(services, "_excel_vector_search_service_instance", search)
    file = tmp_path / "original.xlsx"
    pd.DataFrame(workbook).to_excel(file, index=False)
    context = owners[0].context
    step = SimpleNamespace(
        action="execute", params={"file_path": str(file), "index_id": "original"}
    )
    baseline = capture_excel_vector(step, context)
    output = ingest.ingest_excel(str(file), index_id="original", runtime_context=context)
    assert output["success"]
    if defect == "baseline":
        baseline = {}
    elif defect == "owner":
        baseline["owner_sha256"] = "untrusted"
    elif defect == "target":
        output["index_id"] = "another"
    elif defect == "content":
        with store._get_conn() as db:
            db.execute("UPDATE excel_vector_chunks SET content='changed'")
    elif defect == "count":
        output["chunk_count"] += 1
    elif defect == "missing":
        assert search.delete_index("original", runtime_context=context)["success"]
    call = SimpleNamespace(metadata={"verification_contract": {"excel_vector_baseline": baseline}})
    report = verify_excel_vector(step, call, output, context)
    assert report["status"] == (
        "verified" if defect == "none" else "inconclusive" if defect == "baseline" else "failed"
    ), report


@pytest.mark.parametrize("replace", [False, True], ids=["stale-receipt", "fresh-replacement"])
def test_independent_readback_requires_current_index_write(tmp_path, owners, monkeypatch, replace):
    from types import SimpleNamespace

    from app.application import excel_vector_app_service as services
    from app.application.excel_vector_verification import capture_excel_vector, verify_excel_vector

    store = SQLiteVectorStore(str(tmp_path / "verification.db"))
    ingest = ExcelVectorIngestApplicationService(store, HashEmbedder(256))
    search = ExcelVectorSearchApplicationService(store, HashEmbedder(256))
    monkeypatch.setattr(services, "_excel_vector_ingest_service_instance", ingest)
    monkeypatch.setattr(services, "_excel_vector_search_service_instance", search)
    file = tmp_path / "original.xlsx"
    pd.DataFrame({"item": ["identical content"]}).to_excel(file, index=False)
    context = owners[0].context
    step = SimpleNamespace(
        action="execute", params={"file_path": str(file), "index_id": "original"}
    )
    output = ingest.ingest_excel(str(file), index_id="original", runtime_context=context)
    assert output["success"]
    with store._get_conn() as db:
        db.execute("UPDATE excel_vector_indexes SET updated_at=1 WHERE index_id='original'")
    baseline = capture_excel_vector(step, context)
    assert baseline["captured_at"] > 1
    if replace:
        output = ingest.ingest_excel(str(file), index_id="original", runtime_context=context)
        assert output["success"]
    call = SimpleNamespace(metadata={"verification_contract": {"excel_vector_baseline": baseline}})
    report = verify_excel_vector(step, call, output, context)
    assert report["status"] == ("verified" if replace else "failed"), report


def test_native_smart_search_preserves_original_authority(
    native_store_factory, owners, tmp_path, monkeypatch
):
    from app.application import excel_vector_app_service as services
    from app.application.smart_search_app_service import SmartSearchApplicationService

    a, b, c = owners
    store = native_store_factory()
    ingest = ExcelVectorIngestApplicationService(store, HashEmbedder(256))
    search = ExcelVectorSearchApplicationService(store, HashEmbedder(256))
    monkeypatch.setattr(services, "_excel_vector_search_service_instance", search)
    file = tmp_path / "smart-search.xlsx"
    pd.DataFrame({"item": ["original receipt"]}).to_excel(file, index=False)
    assert ingest.ingest_excel(
        str(file), index_id="smart-search", runtime_context=a.context
    )["success"]
    smart = SmartSearchApplicationService()
    direct = smart.search_excel_vector("original", runtime_context=a.context)
    assert direct["success"] and direct["hits"]
    result = smart.search("original", scope="excel", runtime_context=a.context)
    assert result["success"] and result["results"]["excel_vector"]["hits"]
    for other in (b, c):
        result = smart.search("original", scope="excel", runtime_context=other.context)
        assert result["results"]["excel_vector"]["hits"] == []
    denied = smart.search("original", scope="excel")
    assert denied["success"] is False
    block = denied["results"]["excel_vector"]
    assert block["error_code"] == "excel_index_access_denied"
    assert block["http_status_code"] == 403 and block["hits"] == []

@pytest.mark.parametrize(
    "before,after,expected",
    [
        ({"A": ["x | B: y"], "B": [""]}, {"A": ["x"], "B": ["y"]}, "failed"),
        ({"A": ["x"], "B": ["y"]}, {"A": ["x | B: y"], "B": [""]}, "failed"),
        (
            {"A": ["中文 | B: 价格"], "B": [""]},
            {"A": ["中文"], "B": ["价格"]},
            "failed",
        ),
        ({"A": ["x | B: y"], "B": [""]}, None, "verified"),
    ],
)
def test_independent_readback_binds_cell_boundaries(
    tmp_path, owners, monkeypatch, before, after, expected
):
    from types import SimpleNamespace

    from app.application import excel_vector_app_service as services
    from app.application.excel_vector_verification import capture_excel_vector, verify_excel_vector

    store = SQLiteVectorStore(str(tmp_path / "verification.db"))
    ingest = ExcelVectorIngestApplicationService(store, HashEmbedder(256))
    search = ExcelVectorSearchApplicationService(store, HashEmbedder(256))
    monkeypatch.setattr(services, "_excel_vector_ingest_service_instance", ingest)
    monkeypatch.setattr(services, "_excel_vector_search_service_instance", search)
    file = tmp_path / "original.xlsx"
    pd.DataFrame(before).to_excel(file, index=False)
    context = owners[0].context
    step = SimpleNamespace(
        action="execute", params={"file_path": str(file), "index_id": "original"}
    )
    baseline = capture_excel_vector(step, context)
    assert not baseline.get("unavailable"), baseline
    if after is not None:
        pd.DataFrame(after).to_excel(file, index=False)
    output = ingest.ingest_excel(str(file), index_id="original", runtime_context=context)
    assert output["success"]
    call = SimpleNamespace(metadata={"verification_contract": {"excel_vector_baseline": baseline}})
    report = verify_excel_vector(step, call, output, context)
    assert report["status"] == expected, report

