"""本机文件索引任务：增量扫描授权目录并写入 local-files 知识库。

单后台线程串行处理，避免整机扫描时并发打爆磁盘与向量库；撤销授权后由
``request_purge`` 清理已入库文档。
"""

from __future__ import annotations

import hashlib
import json
import logging
import queue
import threading
from collections.abc import Iterator
from datetime import timedelta
from itertools import islice
from pathlib import Path
from typing import Any, cast

from sqlalchemy import func, or_, select

from app.application.local_file_access.paths import CandidateFile, iter_candidate_files
from app.application.local_file_access.service import DATASET_ID, LocalFileAccessError
from app.db.models.local_file import LocalFileDocument, LocalFileGrant
from app.db.models.neuro_event_log import NeuroEventLog
from app.db.session import get_db, get_host_db
from app.infrastructure.document_parsing.local_text import extract_text
from app.infrastructure.tenant_scope import tenant_scope
from app.utils.logging.audit_logger import audit_log
from app.utils.operational_errors import RECOVERABLE_ERRORS
from app.utils.time import utc_now_naive

logger = logging.getLogger(__name__)

_QUEUE: queue.Queue[tuple[str, int, int, int]] = queue.Queue()
_PENDING: set[tuple[str, int]] = set()
_LOCK = threading.Lock()
_WORKER: threading.Thread | None = None


def _ensure_worker() -> None:
    global _WORKER
    with _LOCK:
        if _WORKER is not None and _WORKER.is_alive():
            return
        _WORKER = threading.Thread(target=_loop, name="local-file-indexer", daemon=True)
        _WORKER.start()


def _enqueue(action: str, grant_id: int, owner_id: int, tenant: int) -> bool:
    key = (action, int(grant_id))
    with _LOCK:
        queued = key not in _PENDING
        if queued:
            _PENDING.add(key)
    if queued:
        _QUEUE.put((action, int(grant_id), int(owner_id), int(tenant)))
    # A queued item may survive a failed worker thread; retry the same queue.
    _ensure_worker()
    return queued


def request_sync(grant_id: int, owner_id: int, tenant: int) -> bool:
    """请求增量同步；同一授权已在队列中时返回 False。"""
    return _enqueue("sync", grant_id, owner_id, tenant)


def request_purge(grant_id: int, owner_id: int, tenant: int) -> bool:
    """请求清理某个授权已入库的内容。"""
    return _enqueue("purge", grant_id, owner_id, tenant)


def schedule_local_file_observations(*, limit: int = 20) -> dict[str, Any]:
    """Discover only this desktop's explicit grants on the existing indexer."""
    from app.db.models.user import User
    from app.utils.deployment import is_desktop_mode
    from app.utils.device_system.device_identity import get_stable_device_id

    if not is_desktop_mode():
        return {"status": "not_desktop", "queued": 0}
    device = get_stable_device_id()
    if not device:
        return {"status": "device_binding_required", "queued": 0}
    from app.infrastructure.enterprise_cognition_events import install_source_observer

    install_source_observer()
    recovered = reconcile_file_observations()
    # Read routing identities, not file contents, across the current host.
    # Every worker restores tenant_scope and revalidates the original owner.
    grants = LocalFileGrant.__table__.c
    users = User.__table__.c
    eligible = (
        (grants.tenant_id > 0)
        & (users.id == grants.owner_user_id)
        & (users.tenant_id == grants.tenant_id)
        & (users.is_active.is_(True))
    )
    with get_host_db() as db:
        unbound = db.scalar(
            select(func.count())
            .select_from(
                LocalFileGrant.__table__.join(User.__table__, users.id == grants.owner_user_id)
            )
            .where(eligible, grants.is_active.is_(True), grants.device_id == "")
        )
        rows = db.execute(
            select(grants.id, grants.owner_user_id, grants.tenant_id)
            .join(User.__table__, users.id == grants.owner_user_id)
            .where(
                eligible,
                grants.is_active.is_(True),
                grants.device_id == device,
                or_(
                    grants.last_scan_at.is_(None),
                    grants.last_scan_at <= utc_now_naive() - timedelta(minutes=5),
                ),
            )
            .order_by(grants.last_scan_at.asc(), grants.id.asc())
            .limit(max(1, min(int(limit), 100)))
        ).all()
        documents = LocalFileDocument.__table__.c
        residual = select(documents.id).where(
            documents.grant_id == grants.id,
            documents.owner_user_id == grants.owner_user_id,
            documents.tenant_id == grants.tenant_id,
        ).exists()
        purge_rows = db.execute(
            select(grants.id, grants.owner_user_id, grants.tenant_id)
            .join(User.__table__, users.id == grants.owner_user_id)
            .where(
                eligible,
                grants.is_active.is_(False),
                grants.device_id == device,
                or_(grants.scan_status.in_(("purge_pending", "purge_error")), residual),
                or_(
                    grants.last_scan_at.is_(None),
                    grants.last_scan_at <= utc_now_naive() - timedelta(minutes=5),
                ),
            )
            .order_by(grants.last_scan_at.asc().nulls_first(), grants.id.asc())
            .limit(max(1, min(int(limit), 100)))
        ).all()
    purge_queued = sum(request_purge(int(g), int(o), int(t)) for g, o, t in purge_rows)
    queued = sum(request_sync(int(grant), int(owner), int(tenant)) for grant, owner, tenant in rows)
    return {
        "status": "device_binding_required" if unbound else "active",
        "unbound_grants": int(unbound or 0),
        "queued": queued,
        "purge_queued": purge_queued,
        "observations_recovered": recovered,
    }


def _loop() -> None:
    while True:
        action, grant_id, owner_id, tenant = _QUEUE.get()
        try:
            if action == "sync":
                _sync_grant(grant_id, owner_id, tenant)
            else:
                _purge_grant(grant_id, owner_id, tenant)
        except RECOVERABLE_ERRORS:
            logger.warning("local file %s failed: grant=%s", action, grant_id, exc_info=True)
            _mark_error(grant_id, owner_id, tenant, purge=action == "purge")
        finally:
            with _LOCK:
                _PENDING.discard((action, grant_id))
            _QUEUE.task_done()


def _load_grant(grant_id: int, owner_id: int, tenant: int) -> LocalFileGrant | None:
    with tenant_scope(tenant), get_db() as db:
        row = (
            db.query(LocalFileGrant)
            .filter(
                LocalFileGrant.id == int(grant_id),
                LocalFileGrant.owner_user_id == int(owner_id),
            )
            .first()
        )
        if row is None:
            return None
        if row.device_id:
            from app.db.models.user import User

            owner = (
                db.query(User)
                .filter(
                    User.id == int(owner_id),
                    User.tenant_id == int(tenant),
                    User.is_active.is_(True),
                )
                .first()
            )
            if owner is None:
                return None
        db.expunge(row)
        return cast(LocalFileGrant, row)


def _mark_status(
    grant_id: int,
    owner_id: int,
    tenant: int,
    status: str,
    *,
    error: str = "",
    indexed: int | None = None,
    skipped: int | None = None,
    failed: int | None = None,
    scanned_at: bool = False,
) -> None:
    with tenant_scope(tenant), get_db() as db:
        row = (
            db.query(LocalFileGrant)
            .filter(
                LocalFileGrant.id == int(grant_id),
                LocalFileGrant.owner_user_id == int(owner_id),
            )
            .first()
        )
        if row is None:
            return
        purge_status = status in {"purge_pending", "purge_error", "revoked"}
        if bool(row.is_active) == purge_status:
            return
        row.scan_status = status
        row.scan_error = str(error or "")[:2000]
        if indexed is not None:
            row.indexed_count = int(indexed)
        if skipped is not None:
            row.skipped_count = int(skipped)
        if failed is not None:
            row.error_count = int(failed)
        if scanned_at:
            row.last_scan_at = utc_now_naive()
        db.commit()


def _mark_error(grant_id: int, owner_id: int, tenant: int, *, purge: bool = False) -> None:
    try:
        if purge:
            _mark_status(
                grant_id, owner_id, tenant, "purge_error",
                error="已撤销读取授权，但知识库清理失败，等待重试",
                failed=1, scanned_at=True,
            )
        else:
            _mark_status(grant_id, owner_id, tenant, "error", error="扫描失败，请重试")
    except RECOVERABLE_ERRORS:
        pass


def _file_version(candidate: CandidateFile) -> tuple[int, int, int]:
    info = candidate.path.stat()
    if (info.st_size, info.st_mtime_ns) != (candidate.size_bytes, candidate.mtime_ns):
        raise LocalFileAccessError("local_file_changed", "文件在索引期间发生变化，等待下次扫描")
    return info.st_dev, info.st_ino, info.st_ctime_ns


def _require_version(candidate: CandidateFile, version: tuple[int, int, int]) -> None:
    if _file_version(candidate) != version:
        raise LocalFileAccessError("local_file_changed", "文件在索引期间发生变化，等待下次扫描")


def _sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _document_id(grant_id: int, relative_path: str) -> str:
    stable = hashlib.sha256(relative_path.encode("utf-8")).hexdigest()[:32]
    return f"lf-{int(grant_id)}-{stable}"


def _access_context(owner_id: int, tenant: int):
    from app.application.dataset_rag_app_service import (
        DATASET_WRITE_PERMISSION,
        DatasetAccessContext,
    )

    return DatasetAccessContext(
        actor_id=str(owner_id),
        tenant_id=str(tenant),
        permissions=frozenset({DATASET_WRITE_PERMISSION}),
    )


def _scan_candidates(
    root: Path, grant_id: int, owner_id: int, tenant: int
) -> Iterator[tuple[CandidateFile | None, bool]]:
    candidates = iter(iter_candidate_files(root))
    while True:
        batch = []
        for candidate in islice(candidates, 500):
            if not _still_active(grant_id, owner_id, tenant):
                yield None, False
                return
            batch.append(candidate)
        if not batch:
            return
        paths = [str(item.path) for item in batch]
        fingerprints = {}
        try:
            with tenant_scope(tenant), get_db() as db:
                rows = db.query(
                    LocalFileDocument.path, LocalFileDocument.size_bytes, LocalFileDocument.mtime_ns
                ).filter(
                    LocalFileDocument.grant_id == grant_id,
                    LocalFileDocument.owner_user_id == owner_id,
                    LocalFileDocument.tenant_id == tenant,
                    LocalFileDocument.status == "indexed",
                    LocalFileDocument.path.in_(paths),
                )
                fingerprints = {path: (size, mtime) for path, size, mtime in rows}
        except RECOVERABLE_ERRORS:
            # Reuse the ordinary per-file read and its failure receipt if the prefetch failed.
            logger.warning("local file fingerprint prefetch failed", exc_info=True)
        for item in batch:
            yield item, fingerprints.get(str(item.path)) == (item.size_bytes, item.mtime_ns)


def _sync_grant(grant_id: int, owner_id: int, tenant: int) -> None:
    grant = _load_grant(grant_id, owner_id, tenant)
    if grant is None or not _on_current_device(grant):
        return
    if not grant.is_active:
        _purge_grant(grant_id, owner_id, tenant)
        return
    _mark_status(grant_id, owner_id, tenant, "scanning")
    roots = [Path(grant.root_path)]
    if grant.mode == "full_disk":
        volumes = Path("/Volumes")
        if volumes.is_dir():
            roots.append(volumes)

    from app.application.dataset_rag_app_service import get_dataset_rag_app_service

    service = get_dataset_rag_app_service()
    access = _access_context(owner_id, tenant)
    indexed = skipped = failed = 0
    seen: set[str] = set()

    for root in roots:
        for candidate, unchanged in _scan_candidates(root, grant_id, owner_id, tenant):
            if candidate is None:
                return
            path = str(candidate.path)
            seen.add(path)
            if unchanged:
                skipped += 1
                continue
            # Only unchanged files may use a prefetched fingerprint. Before any content
            # access or mutation, recheck eligibility and read the authoritative row.
            if not _still_active(grant_id, owner_id, tenant):
                return
            stored_id = None
            try:
                state = _existing_document(grant_id, owner_id, tenant, path)
                if (
                    state is not None
                    and state.status == "indexed"
                    and int(state.size_bytes) == candidate.size_bytes
                    and int(state.mtime_ns) == candidate.mtime_ns
                ):
                    skipped += 1
                    continue
                version = _file_version(candidate)
                digest = _sha256(candidate.path)
                _require_version(candidate, version)
                if not _still_active(grant_id, owner_id, tenant):
                    return
                if state is not None and state.status == "indexed" and state.sha256 == digest:
                    _touch_document(
                        state.id, owner_id, tenant, candidate.size_bytes, candidate.mtime_ns
                    )
                    skipped += 1
                    continue
                document_id = (
                    state.document_id
                    if state is not None and state.document_id
                    else _document_id(grant_id, candidate.relative_path)
                )
                text, parser, parser_meta = extract_text(candidate.path)
                _require_version(candidate, version)
                if not _still_active(grant_id, owner_id, tenant):
                    return
                with tenant_scope(tenant):
                    result = service.ingest_document(
                        dataset_id=DATASET_ID,
                        source=str(candidate.path),
                        text=text,
                        document_id=document_id,
                        tenant_id=str(tenant),
                        metadata={
                            "local_file": True,
                            "grant_id": int(grant_id),
                            "relative_path": candidate.relative_path,
                            "sha256": digest,
                            "size_bytes": candidate.size_bytes,
                            "mtime_ns": candidate.mtime_ns,
                            "parser": parser,
                            "extension": candidate.path.suffix.lower(),
                            **(parser_meta or {}),
                        },
                        access_context=access,
                    )
                if not isinstance(result, dict) or result.get("success") is not True:
                    message = result.get("message") if isinstance(result, dict) else None
                    raise LocalFileAccessError(
                        "local_file_ingest_failed", str(message or "知识库写入失败")
                    )
                # 以知识库回执里的 document_id 为准，删除时才能命中同一条文档。
                stored_id = str(((result.get("document") or {}).get("document_id")) or document_id)
                _require_version(candidate, version)
                _upsert_document(
                    grant_id,
                    owner_id,
                    tenant,
                    path,
                    candidate,
                    digest,
                    stored_id,
                    grant.device_id,
                )
                indexed += 1
            except (LocalFileAccessError,) + RECOVERABLE_ERRORS as exc:
                failed += 1
                _record_failure(grant_id, owner_id, tenant, path, str(exc), stored_id=stored_id)
                audit_log(
                    "local_file_access.index_error",
                    actor_id=owner_id,
                    success=False,
                    details={"grant_id": int(grant_id), "path": path, "error": str(exc)[:300]},
                )

    if not _still_active(grant_id, owner_id, tenant):
        return
    _purge_missing(grant_id, owner_id, tenant, seen, service, access)
    _mark_status(
        grant_id,
        owner_id,
        tenant,
        "ready",
        indexed=indexed,
        skipped=skipped,
        failed=failed,
        scanned_at=True,
    )


def _still_active(grant_id: int, owner_id: int, tenant: int) -> bool:
    grant = _load_grant(grant_id, owner_id, tenant)
    return bool(grant and grant.is_active and _on_current_device(grant))


def _on_current_device(grant: LocalFileGrant) -> bool:
    from app.utils.deployment import is_desktop_mode
    from app.utils.device_system.device_identity import get_stable_device_id

    # Legacy unbound grants remain usable through their explicit manual path;
    # autonomous discovery above never selects them.
    return not grant.device_id or bool(
        is_desktop_mode() and grant.device_id == get_stable_device_id()
    )


def _existing_document(
    grant_id: int, owner_id: int, tenant: int, path: str
) -> LocalFileDocument | None:
    with tenant_scope(tenant), get_db() as db:
        row = (
            db.query(LocalFileDocument)
            .filter(
                LocalFileDocument.grant_id == int(grant_id),
                LocalFileDocument.owner_user_id == int(owner_id),
                LocalFileDocument.path == path,
            )
            .first()
        )
        if row is None:
            return None
        db.expunge(row)
        return cast(LocalFileDocument, row)


def _touch_document(document_pk: int, owner_id: int, tenant: int, size: int, mtime_ns: int) -> None:
    with tenant_scope(tenant), get_db() as db:
        row = (
            db.query(LocalFileDocument)
            .filter(
                LocalFileDocument.id == int(document_pk),
                LocalFileDocument.owner_user_id == int(owner_id),
            )
            .first()
        )
        if row is not None:
            row.size_bytes = int(size)
            row.mtime_ns = int(mtime_ns)
            db.commit()


def _upsert_document(
    grant_id: int,
    owner_id: int,
    tenant: int,
    path: str,
    candidate,
    digest: str,
    document_id: str,
    device_id: str,
) -> None:
    from app.db.models.user import User

    with tenant_scope(tenant), get_db() as db:
        # Ingestion happens outside SQL. Serialize publication with revocation,
        # retaining a late document ID for cleanup through the error path.
        grant_query = db.query(LocalFileGrant).filter(
            LocalFileGrant.id == grant_id,
            LocalFileGrant.tenant_id == tenant,
            LocalFileGrant.owner_user_id == owner_id,
            LocalFileGrant.device_id == device_id,
            LocalFileGrant.is_active.is_(True),
        )
        if db.get_bind().dialect.name == "sqlite":
            # SQLite has no row locks. Acquire the writer before checking the grant.
            grant_query.update(
                {LocalFileGrant.updated_at: LocalFileGrant.updated_at}, synchronize_session=False
            )
        current = grant_query.with_for_update(read=True, skip_locked=True).first()
        if current is None or not _on_current_device(current):
            raise LocalFileAccessError("local_file_grant_changed", "目录授权已变更，未确认索引")
        if device_id and db.scalar(
            select(User.id).where(
                User.id == owner_id, User.tenant_id == tenant, User.is_active.is_(True)
            ).with_for_update(read=True, skip_locked=True)
        ) is None:
            raise LocalFileAccessError("local_file_owner_changed", "目录所属账号已变更，未确认索引")
        row = (
            db.query(LocalFileDocument)
            .filter(
                LocalFileDocument.grant_id == int(grant_id),
                LocalFileDocument.owner_user_id == int(owner_id),
                LocalFileDocument.path == path,
            )
            .first()
        )
        if row is None:
            row = LocalFileDocument(
                grant_id=int(grant_id),
                owner_user_id=int(owner_id),
                path=path,
                dataset_id=DATASET_ID,
            )
            db.add(row)
        if row.sha256 != digest and current.device_id and current.mode == "folder":
            from app.application.employee_runtime.file_review import review_generation

            with db.no_autoflush:
                row._file_review_generation = review_generation(db, current)
        row.relative_path = candidate.relative_path
        row.size_bytes = int(candidate.size_bytes)
        row.mtime_ns = int(candidate.mtime_ns)
        row.sha256 = digest
        row.document_id = document_id
        row.status = "indexed"
        row.last_indexed_at = utc_now_naive()
        row.last_error = ""
        row.attempt_count = 0
        db.commit()


def _record_failure(
    grant_id: int, owner_id: int, tenant: int, path: str, error: str, *, stored_id: str | None = None
) -> None:
    with tenant_scope(tenant), get_db() as db:
        row = (
            db.query(LocalFileDocument)
            .filter(
                LocalFileDocument.grant_id == int(grant_id),
                LocalFileDocument.owner_user_id == int(owner_id),
                LocalFileDocument.path == path,
            )
            .first()
        )
        if row is None:
            row = LocalFileDocument(
                grant_id=int(grant_id),
                owner_user_id=int(owner_id),
                path=path,
                dataset_id=DATASET_ID,
            )
            db.add(row)
        # Ingest may have succeeded before the source changed. Keep its canonical
        # ID for the next sync or purge without publishing an indexed receipt.
        if stored_id:
            row.document_id = stored_id
        row.status = "error"
        row.last_error = str(error or "")[:2000]
        row.attempt_count = int(row.attempt_count or 0) + 1
        db.commit()


def _purge_missing(
    grant_id: int, owner_id: int, tenant: int, seen: set[str], service, access
) -> None:
    with tenant_scope(tenant), get_db() as db:
        rows = (
            db.query(
                LocalFileDocument.id, LocalFileDocument.path, LocalFileDocument.document_id
            )
            .filter(
                LocalFileDocument.grant_id == int(grant_id),
                LocalFileDocument.owner_user_id == int(owner_id),
                LocalFileDocument.status != "deleted",
            )
            .yield_per(500)
        )
        stale = [(row.id, row.path, row.document_id) for row in rows if row.path not in seen]
    for pk, path, document_id in stale:
        deleted = False
        try:
            with tenant_scope(tenant):
                result = service.delete_document(DATASET_ID, document_id, access_context=access)
            deleted = isinstance(result, dict) and result.get("success") is True
        except RECOVERABLE_ERRORS:
            logger.warning("local file document delete failed: %s", document_id, exc_info=True)
        if not deleted:
            _record_failure(grant_id, owner_id, tenant, path, "知识库文档清理失败")
            continue
        with tenant_scope(tenant), get_db() as db:
            row = (
                db.query(LocalFileDocument)
                .filter(
                    LocalFileDocument.id == int(pk),
                    LocalFileDocument.owner_user_id == int(owner_id),
                )
                .first()
            )
            if row is not None:
                row.status = "deleted"
                row.last_error = ""
                db.commit()


def _purge_grant(grant_id: int, owner_id: int, tenant: int) -> None:
    from app.application.dataset_rag_app_service import get_dataset_rag_app_service

    grant = _load_grant(grant_id, owner_id, tenant)
    if grant is None or grant.is_active or not _on_current_device(grant):
        return
    _mark_status(grant_id, owner_id, tenant, "purge_pending", scanned_at=True)
    service = get_dataset_rag_app_service()
    access = _access_context(owner_id, tenant)
    with tenant_scope(tenant), get_db() as db:
        targets = (
            db.query(LocalFileDocument.id, LocalFileDocument.document_id)
            .filter(
                LocalFileDocument.grant_id == int(grant_id),
                LocalFileDocument.owner_user_id == int(owner_id),
                LocalFileDocument.tenant_id == int(tenant),
            )
            .all()
        )
    for pk, document_id in targets:
        grant = _load_grant(grant_id, owner_id, tenant)
        if grant is None or grant.is_active or not _on_current_device(grant):
            return
        deleted = not document_id
        if document_id:
            try:
                with tenant_scope(tenant):
                    result = service.delete_document(
                        DATASET_ID,
                        document_id,
                        expected_metadata={"local_file": True, "grant_id": int(grant_id)},
                        access_context=access,
                    )
                # The authority distinguishes durable absence (includes both IDs)
                # from an ACL-masked not-found (no IDs). Never settle the latter.
                deleted = isinstance(result, dict) and (
                    result.get("success") is True
                    or (
                        result.get("error_code") == "dataset_document_not_found"
                        and result.get("dataset_id") == DATASET_ID
                        and result.get("document_id") == document_id
                    )
                )
            except RECOVERABLE_ERRORS:
                logger.warning("local file purge delete failed: %s", document_id, exc_info=True)
        if not deleted:
            continue
        with tenant_scope(tenant), get_db() as db:
            row = db.query(LocalFileDocument).filter(
                LocalFileDocument.id == int(pk),
                LocalFileDocument.grant_id == int(grant_id),
                LocalFileDocument.owner_user_id == int(owner_id),
                LocalFileDocument.tenant_id == int(tenant),
            ).first()
            if row is not None:
                db.delete(row)
                db.commit()
    with tenant_scope(tenant), get_db() as db:
        remaining = db.query(LocalFileDocument).filter(
            LocalFileDocument.grant_id == int(grant_id),
            LocalFileDocument.owner_user_id == int(owner_id),
            LocalFileDocument.tenant_id == int(tenant),
        ).count()
    _mark_status(
        grant_id,
        owner_id,
        tenant,
        "purge_error" if remaining else "revoked",
        error="已撤销读取授权，但知识库仍有待清理记录" if remaining else "",
        indexed=remaining,
        skipped=0,
        failed=remaining,
        scanned_at=True,
    )


def status_snapshot(grant_id: int, owner_id: int, tenant: int) -> dict[str, Any]:
    grant = _load_grant(grant_id, owner_id, tenant)
    if grant is None:
        return {}
    with tenant_scope(tenant), get_db() as db:
        total = (
            db.query(LocalFileDocument)
            .filter(
                LocalFileDocument.grant_id == int(grant_id),
                LocalFileDocument.owner_user_id == int(owner_id),
                LocalFileDocument.status != "deleted",
            )
            .count()
        )
    return {
        "grant_id": int(grant_id),
        "scan_status": grant.scan_status,
        "total_documents": int(total),
        "indexed_count": grant.indexed_count,
        "skipped_count": grant.skipped_count,
        "error_count": grant.error_count,
    }


FILE_EVENT = "observation.file_changed"


def _pending_observations(db):
    # A competing consumer owns its locked rows. A later pass can retry them.
    return (
        db.query(NeuroEventLog)
        .filter(
            NeuroEventLog.event_type == FILE_EVENT,
            NeuroEventLog.source == "local_file_index",
            NeuroEventLog.side_effect == "observation_pending",
        )
        .with_for_update(skip_locked=True)
    )


def _acknowledge(db, row: NeuroEventLog, payload: dict | None = None) -> bool:
    try:
        original = json.loads(row.payload)
    except (ValueError, RecursionError):
        original = None
    envelope = original.get("observation") if isinstance(original, dict) else None
    valid = (
        isinstance(envelope, dict)
        and envelope.get("protocol") == "xcagi.observation.v1"
        and type(envelope.get("sequence")) is int
        and envelope["sequence"] == row.id
    )
    if payload is not None and (not valid or payload != {**original, "event_log_id": row.id}):
        return False
    # Only SQL recovery can quarantine an unreadable original. Never change
    # evidence or count a quarantine as a successful acknowledgement.
    updated = (
        db.query(NeuroEventLog)
        .filter(
            NeuroEventLog.id == row.id,
            NeuroEventLog.event_type == FILE_EVENT,
            NeuroEventLog.source == "local_file_index",
            NeuroEventLog.payload == row.payload,
            NeuroEventLog.side_effect == "observation_pending",
        )
        .update(
            {"side_effect": "observation_consumed" if valid else "observation_invalid"},
            synchronize_session=False,
        )
    )
    return valid and bool(updated)


def consume_file_observation(event) -> bool:
    payload = event.payload
    if event.event_type != FILE_EVENT or not isinstance(payload, dict):
        return False
    identity = payload.get("event_log_id")
    if type(identity) is not int or identity <= 0:
        return False
    with get_host_db() as db:
        row = _pending_observations(db).filter(NeuroEventLog.id == identity).first()
        return bool(row is not None and _acknowledge(db, row, payload))


def reconcile_file_observations(*, limit: int = 100) -> int:
    """A process restart or bus outage reads the same pending SQL receipts."""
    with get_host_db() as db:
        rows = (
            _pending_observations(db)
            .order_by(NeuroEventLog.id)
            .limit(max(1, min(int(limit), 200)))
        )
        return sum(_acknowledge(db, row) for row in rows)


def register_file_observation_consumer(bus) -> None:
    current = getattr(bus, "_local_file_observation_subscription", None)
    if current is not None and bus.has_subscription(current):
        return
    bus._local_file_observation_subscription = bus.subscribe(
        FILE_EVENT, consume_file_observation, is_async=False
    )
