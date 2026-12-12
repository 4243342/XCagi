"""Versioned document ingestion, removal, comparison, and rollback."""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable
from typing import Any

from app.application.dataset_rag import document_readback
from app.application.dataset_rag.access_policy import (
    DATASET_READ_PERMISSION,
    DATASET_WRITE_PERMISSION,
    _coerce_access_context,
    _ensure_dataset_permission,
    _ensure_tenant_allowed,
    _resolve_tenant_for_access,
)
from app.application.dataset_rag.chunk_context import section_metadata_batch
from app.application.dataset_rag.document_acl import (
    ACL_METADATA_KEY,
    document_object_visible,
    document_read_filter,
    document_replacement_denial,
    document_visible_to,
    normalize_document_acl,
)
from app.application.dataset_rag.document_parser import DocumentParser
from app.application.dataset_rag.document_readback import (
    document_content_mismatch as document_content_mismatch,
)
from app.application.dataset_rag.models import (
    DatasetAccessContext,
    DatasetDocument,
    _clean_key,
    _DatasetState,
    _document_text_locked,
    _resolve_document_for_version,
    _resolve_document_version,
    _stable_document_id,
    _utc_now_iso,
    chunk_key,
)
from app.application.dataset_rag.repository import (
    DatasetRepository,
    DatasetSnapshotCapacityError,
    DatasetSnapshotError,
)
from app.application.dataset_rag.vector_index import (
    VectorIndexService,
    _embedding_metadata,
    document_embedding_count,
)
from app.infrastructure.document_parsing.file_scan import FileScanBlocked, admit_file
from app.infrastructure.rag import RetrievedChunk
from app.utils.operational_errors import RECOVERABLE_ERRORS
from app.utils.security.safe_download_path import UnsafeDownloadPathError

logger = logging.getLogger(__name__)

_DATASET_DOWNLOAD_ERRORS = RECOVERABLE_ERRORS + (UnsafeDownloadPathError,)


# A missing or evicted acknowledgement requires manual reconciliation.
_MAX_ELT_DELETIONS = 4096


def _elt_deletion_digest(
    dataset: str,
    document: str,
    version: int | None,
    metadata: dict[str, Any] | None,
    context: DatasetAccessContext | None,
) -> str | None:
    if (
        dataset != "office-docking"
        or not document.startswith("elt-")
        or context is None
        or not context.tenant_id
        or not context.actor_id
        or type(version) is not int
        or version < 1
        or not metadata
        or set(metadata) != {"elt_run_id", "content_hash"}
        or not all(isinstance(value, str) and value for value in metadata.values())
    ):
        return None
    identity = [dataset, document, context.tenant_id, context.actor_id, version, metadata]
    return hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()


def agent_ingest_read_repository() -> DatasetRepository:
    """Resolve the existing store without starting its writer or recovery workers."""
    from app.application import dataset_rag_app_service as service_module

    service = service_module._dataset_rag_app_service
    return (
        service._repository
        if service is not None
        else DatasetRepository(
            service_module._default_storage_path(), prepare_loaded_state=lambda state: None
        )
    )


def capture_agent_rollback(step, context: dict[str, Any]) -> dict[str, Any]:
    return document_readback.capture_agent_rollback(step, context, agent_ingest_read_repository)


def verify_agent_document(
    step, call, output: dict[str, Any], context: dict[str, Any]
) -> dict[str, Any]:
    return document_readback.verify_agent_document(
        step, call, output, context, agent_ingest_read_repository
    )


class DocumentLifecycle:
    """Apply document writes and version changes to the current repository snapshot."""

    def __init__(
        self,
        *,
        repository: DatasetRepository,
        parser: DocumentParser,
        vector: VectorIndexService,
        renumber: Callable[[_DatasetState], None],
    ) -> None:
        self._repository = repository
        self._parser = parser
        self._vector = vector
        self._renumber_chunks = renumber

    def ingest_document(
        self,
        *,
        dataset_id: str,
        source: str = "",
        text: str = "",
        file_path: str = "",
        document_id: str = "",
        chunk_strategy: str = "semantic",
        chunk_size: int = 500,
        chunk_overlap: int = 50,
        metadata: dict[str, Any] | None = None,
        tenant_id: str = "",
        version: int | str | None = None,
        version_label: str = "",
        idempotency_key: str = "",
        expected_source_version: int | None = None,
        expected_document_snapshot: dict[str, Any] | None = None,
        source_write_guard: Callable[[], None] | None = None,
        allow_duplicate: bool = False,
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        dataset_key = _clean_key(dataset_id, default="default")

        scan_receipt = None

        def document_output(
            document: DatasetDocument, state: _DatasetState, **extra: Any
        ) -> dict[str, Any]:
            metas = [
                meta
                for chunk in state.chunks
                if (meta := chunk.metadata or {}).get("document_id") == document.document_id
                and meta.get("tenant_id") == document.tenant_id
                and meta.get("document_version") == document.version
            ]
            return {
                "success": True,
                "dataset_id": dataset_key,
                "document": document.to_dict(),
                "chunk_count": document.chunk_count,
                "document_embedding_count": document_embedding_count(metas, document.chunk_count),
                "document_persisted": True,
                "vector_backend_sync_status": state.index.get(
                    "vector_backend_sync_status", "unverified"
                ),
                **({"file_scan": scan_receipt} if scan_receipt else {}),
                **extra,
            }

        requested_document_id = document_id.strip()
        auto_version = version is None or str(version).strip() == ""
        source_label = source.strip() or file_path.strip() or "inline"
        base_metadata = dict(metadata or {})
        base_metadata.pop("file_scan", None)
        try:
            normalized_acl = normalize_document_acl(base_metadata.get(ACL_METADATA_KEY))
        except ValueError as exc:
            return {
                "success": False,
                "dataset_id": dataset_key,
                "message": str(exc),
                "error_code": "dataset_ingest_failed",
            }
        if normalized_acl:
            base_metadata[ACL_METADATA_KEY] = normalized_acl
        else:
            base_metadata.pop(ACL_METADATA_KEY, None)
        requested_tenant = str(
            tenant_id or base_metadata.get("tenant_id") or base_metadata.get("user_id") or ""
        )
        tenant_key, denied = _resolve_tenant_for_access(
            access_context,
            requested_tenant,
            required_permission=DATASET_WRITE_PERMISSION,
            default_without_context="default",
            dataset_id=dataset_key,
        )
        if denied is not None:
            return denied
        from app.application.dataset_rag.source_authority import retain_source_authority

        retain_source_authority(
            base_metadata,
            storage_path=self._repository.storage_path,
            dataset_id=dataset_key,
            tenant_id=tenant_key,
            access_context=access_context,
        )
        if source_write_guard is not None and expected_document_snapshot is not None:
            from app.application.dataset_rag.source_authority import AUTHORITY_KEY

            if base_metadata.get(AUTHORITY_KEY) != expected_document_snapshot["metadata"].get(
                AUTHORITY_KEY
            ):
                return {"success": False, "error_code": "dataset_source_authority_unavailable"}
        try:
            if text.strip():
                extracted_text = text.strip()
                parser = "inline_text"
                extract_metadata: dict[str, Any] = {}
            elif file_path.strip():
                path = self._parser._resolve_file_path(file_path)
                with admit_file(path, tenant=tenant_key, dataset=dataset_key) as (
                    admitted,
                    scan_receipt,
                ):
                    extracted_text, parser, extract_metadata = self._parser._extract_file_text(
                        admitted
                    )
                source_label = source.strip() or path.name
                base_metadata.setdefault("file_path", str(path))
            else:
                raise ValueError("text or file_path is required")
            if not extracted_text.strip():
                raise ValueError("document text is empty")
            chunks = self._parser._split_text(
                extracted_text,
                strategy=chunk_strategy,
                chunk_size=chunk_size,
                chunk_overlap=chunk_overlap,
            )
            if not chunks:
                raise ValueError("document produced no chunks")
            base_metadata.update(extract_metadata)
            base_metadata["tenant_id"] = tenant_key
            # 同一来源的重复导入必须可识别：文档级内容哈希是唯一去重键，
            # 否则每次导入都会因版本自增而新增一条文档记录。
            document_content_hash = hashlib.sha256(extracted_text.encode("utf-8")).hexdigest()
            if scan_receipt and scan_receipt.get("status") == "clean":
                # Distinguish different uploaded bytes even when parsers produce identical text.
                base_metadata["file_scan"] = {k: scan_receipt[k] for k in ("sha256", "policy")}
            if idempotency_key:
                fingerprint = hashlib.sha256(
                    json.dumps(
                        [
                            tenant_key,
                            source_label,
                            extracted_text,
                            base_metadata,
                            chunk_strategy,
                            chunk_size,
                            chunk_overlap,
                        ],
                        sort_keys=True,
                        ensure_ascii=False,
                        default=str,
                    ).encode("utf-8")
                ).hexdigest()
                base_metadata["ingest_idempotency_key"] = idempotency_key
                base_metadata["ingest_fingerprint"] = fingerprint
            # Keep the pre-hash fingerprint contract for durable idempotency receipts.
            base_metadata["document_content_hash"] = document_content_hash
            if scan_receipt:
                base_metadata["file_scan"] = scan_receipt
            with self._repository.lock:
                state = self._repository.datasets.setdefault(
                    dataset_key, _DatasetState(dataset_key)
                )
                document_version = _resolve_document_version(
                    state, source=source_label, tenant_id=tenant_key, requested=version
                )
            version_text = version_label.strip() or f"v{document_version}"
            base_metadata["document_version"] = document_version
            base_metadata["version_label"] = version_text
            doc_id = document_id.strip() or _stable_document_id(
                dataset_key, tenant_key, source_label, document_version, extracted_text
            )
            document = DatasetDocument(
                document_id=doc_id,
                source=source_label,
                parser=parser,
                text_length=len(extracted_text),
                chunk_count=len(chunks),
                tenant_id=tenant_key,
                version=document_version,
                version_label=version_text,
                metadata=base_metadata,
            )
            sections = section_metadata_batch(
                extracted_text, (chunk.char_start for chunk in chunks)
            )
            retrieved_chunks = [
                RetrievedChunk(
                    text=chunk.text,
                    score=0.0,
                    source=source_label,
                    chunk_index=chunk.chunk_index,
                    char_start=chunk.char_start,
                    char_end=chunk.char_end,
                    metadata={
                        "dataset_id": dataset_key,
                        "document_id": doc_id,
                        "source": source_label,
                        "parser": parser,
                        "strategy": chunk.strategy,
                        "tenant_id": tenant_key,
                        "document_version": document_version,
                        "version_label": version_text,
                        **section,
                        **_embedding_metadata(self._vector.embedder, chunk.text),
                        **base_metadata,
                    },
                    source_url=source_label,
                )
                for chunk, section in zip(chunks, sections, strict=True)
            ]
            # Q&A 索引增强：默认关闭，失败绝不影响入库。
            try:
                from app.infrastructure.llm.question_gen import augment_chunks

                augment_chunks(retrieved_chunks)
            except RECOVERABLE_ERRORS:
                pass
            with self._repository.lock:
                # The lock may have loaded another writer's commit while embedding
                # ran. Its new snapshot is authoritative for conflicts and versions.
                state = self._repository.datasets.setdefault(
                    dataset_key, _DatasetState(dataset_key)
                )
                if not document_id.strip() and auto_version:
                    committed_version = _resolve_document_version(
                        state, source=source_label, tenant_id=tenant_key, requested=None
                    )
                    doc_id = _stable_document_id(
                        dataset_key, tenant_key, source_label, committed_version, extracted_text
                    )
                    document.document_id = doc_id
                # Caller metadata cannot change the ownership used for deletion,
                # version reconstruction, or vector index replacement.
                for chunk in retrieved_chunks:
                    chunk.metadata = {**(chunk.metadata or {}), "document_id": doc_id}
                previous = state.documents.get(doc_id)
                if source_write_guard is not None:
                    source_write_guard()
                conflict = document_replacement_denial(
                    previous, state.chunks, doc_id, tenant_key, access_context
                )
                if conflict:
                    return {"success": False, "error_code": conflict}
                if expected_document_snapshot is not None and (
                    previous is None or previous.to_dict() != expected_document_snapshot
                ):
                    return {"success": False, "error_code": "dataset_source_changed_during_refresh"}
                if previous is not None:
                    if idempotency_key:
                        if (
                            previous.metadata.get("ingest_idempotency_key") == idempotency_key
                            and previous.metadata.get("ingest_fingerprint") == fingerprint
                        ):
                            return document_output(previous, state)
                        return {"success": False, "error_code": "dataset_document_conflict"}
                # 内容级去重（护栏）：同一租户下不同来源若是完全相同的正文，
                # 成熟知识库会复用已有文档而不是再存一份，避免重复片段挤占召回。
                # 仅用于纯文本/外部抓取入库；文件上传保持指纹幂等语义，避免
                # 显式换 source / 混入内联文本时被跨来源去重吞掉（见文件幂等契约）。
                if (
                    not allow_duplicate
                    and not requested_document_id
                    and not file_path.strip()
                    and auto_version
                ):
                    existing = next(
                        (
                            doc
                            for doc in state.documents.values()
                            if doc.tenant_id == tenant_key
                            and doc.source != source_label
                            and str((doc.metadata or {}).get("document_content_hash") or "")
                            == document_content_hash
                            and document_object_visible(doc, state.chunks, access_context)
                        ),
                        None,
                    )
                    if existing is not None:
                        return document_output(
                            existing, state, duplicate=True, duplicate_of=existing.document_id
                        )
                latest_version = (
                    _resolve_document_version(
                        state, source=source_label, tenant_id=tenant_key, requested=None
                    )
                    - 1
                )
                if (
                    expected_source_version is not None
                    and latest_version != expected_source_version
                ):
                    return {"success": False, "error_code": "dataset_source_version_conflict"}
                # Only the latest file version is idempotent; restoring older content
                # must create a new version. Explicit IDs/versions and inline text are unchanged.
                if (
                    file_path.strip()
                    and not text.strip()
                    and not document_id.strip()
                    and auto_version
                ):
                    duplicate = next(
                        (
                            doc
                            for doc in state.documents.values()
                            if doc.tenant_id == tenant_key
                            and doc.source == source_label
                            and doc.version == latest_version
                            and (
                                not scan_receipt
                                or scan_receipt["status"] != "clean"
                                or (
                                    isinstance((doc.metadata or {}).get("file_scan"), dict)
                                    and doc.metadata["file_scan"].get("sha256")
                                    == scan_receipt["sha256"]
                                )
                            )
                            and str((doc.metadata or {}).get("document_content_hash") or "")
                            == document_content_hash
                        ),
                        None,
                    )
                    if duplicate is not None:
                        # Do not disclose a restricted latest version or silently create
                        # a new version for an otherwise identical file retry.
                        if not document_object_visible(duplicate, state.chunks, access_context):
                            return {"success": False, "error_code": "dataset_document_not_found"}
                        return document_output(duplicate, state, duplicate=True)
                if auto_version:
                    document.version = latest_version + 1
                    document.version_label = version_label.strip() or f"v{document.version}"
                    document.metadata["document_version"] = document.version
                    document.metadata["version_label"] = document.version_label
                    for chunk in retrieved_chunks:
                        chunk.metadata = {
                            **(chunk.metadata or {}),
                            "document_version": document.version,
                            "version_label": document.version_label,
                        }
                previous_source = next(
                    (
                        old
                        for old in state.documents.values()
                        if old.tenant_id == tenant_key
                        and old.source == source_label
                        and old.version == latest_version
                        and old.disabled_chunk_keys
                    ),
                    None,
                )
                if previous_source is not None and previous_source.document_id != doc_id:
                    return {"success": False, "error_code": "dataset_chunk_review_required"}
                if previous is not None and previous.disabled_chunk_keys:
                    if not previous.disabled_chunk_keys.issubset(
                        chunk_key(c) for c in retrieved_chunks
                    ):
                        return {"success": False, "error_code": "dataset_chunk_review_required"}
                    document.disabled_chunk_keys = previous.disabled_chunk_keys
                state.elt_deletions.pop(doc_id, None)
                state.documents[doc_id] = document
                state.chunks = [
                    c
                    for c in state.chunks
                    if not isinstance(c.metadata, dict) or c.metadata.get("document_id") != doc_id
                ]
                state.chunks.extend(retrieved_chunks)
                self._renumber_chunks(state)
                self._vector._sync_vector_index_locked(state)
                self._vector._refresh_index_metadata(state)
                if source_write_guard is not None:
                    source_write_guard()
                self._repository._persist_locked()
                return document_output(document, state)
        except FileScanBlocked as exc:
            return {
                "success": False,
                "dataset_id": dataset_key,
                "error_code": "dataset_file_scan_blocked",
                "message": str(exc),
                "file_scan": exc.receipt,
            }
        except DatasetSnapshotCapacityError:
            return {
                "success": False,
                "dataset_id": dataset_key,
                "message": "知识库存储超过支持容量，原已提交数据保持不变，请联系管理员处理",
                "error_code": "dataset_storage_capacity_exceeded",
            }
        except DatasetSnapshotError:
            logger.exception("dataset snapshot failed during document ingestion")
            return {
                "success": False,
                "dataset_id": dataset_key,
                "message": "无法确认知识库存储状态",
                "error_code": "dataset_storage_unavailable",
            }
        except _DATASET_DOWNLOAD_ERRORS as exc:
            return {
                "success": False,
                "dataset_id": dataset_key,
                "message": str(exc),
                "error_code": "dataset_ingest_failed",
            }

    def delete_document(
        self,
        dataset_id: str,
        document_id: str,
        *,
        expected_version: int | None = None,
        expected_metadata: dict[str, Any] | None = None,
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        dataset_key = _clean_key(dataset_id, default="default")
        doc_key = document_id.strip()
        context = _coerce_access_context(access_context)
        denied = _ensure_dataset_permission(
            context, DATASET_WRITE_PERMISSION, dataset_id=dataset_key
        )
        if denied is not None:
            return denied
        digest = _elt_deletion_digest(
            dataset_key, doc_key, expected_version, expected_metadata, context
        )
        with self._repository.lock:
            state = self._repository.datasets.get(dataset_key)
            if state is None or doc_key not in state.documents:
                # The durable store can retain historical chunks without a document
                # manifest. A withdrawal receipt must account for those chunks.
                local_withdrawal = (
                    dataset_key == "local-files"
                    and expected_metadata is not None
                    and expected_metadata.get("local_file") is True
                    and type(expected_metadata.get("grant_id")) is int
                )
                orphans = [
                    chunk.metadata or {}
                    for chunk in (state.chunks if state and local_withdrawal else [])
                    if (chunk.metadata or {}).get("document_id") == doc_key
                ]
                payload = None
                durable_store = self._repository.storage_path.exists()
                if orphans and not durable_store:
                    self._repository.lock.revision = None
                    raise RuntimeError("missing durable dataset for orphan cleanup")
                if durable_store:
                    payload = self._repository.read_committed_dataset(dataset_key)
                    if payload is None and orphans:
                        self._repository.lock.revision = None
                        raise RuntimeError("dataset cache does not match durable records")
                    if payload is not None:
                        if not isinstance(payload.get("documents"), dict):
                            raise ValueError("invalid durable dataset documents")
                        durable_orphans = []
                        if local_withdrawal:
                            chunks = payload.get("chunks")
                            if not isinstance(chunks, list) or any(
                                not isinstance(row, dict) for row in chunks
                            ):
                                raise ValueError("invalid durable dataset chunks")
                            durable_orphans = [
                                row["metadata"]
                                for row in chunks
                                if (row.get("metadata") or {}).get("document_id") == doc_key
                            ]
                        if doc_key in payload["documents"] or durable_orphans != orphans:
                            self._repository.lock.revision = None
                            raise RuntimeError("dataset cache does not match durable records")
                if (
                    digest
                    and durable_store
                    and payload is not None
                    and state is not None
                    and state.elt_deletions.get(doc_key) == digest
                    and payload.get("elt_deletions", {}).get(doc_key) == digest
                    and isinstance(payload.get("chunks"), list)
                    and not any(
                        not isinstance(row, dict)
                        or not isinstance(row.get("metadata"), dict)
                        or row["metadata"].get("document_id") == doc_key
                        for row in payload["chunks"]
                    )
                    and not any(
                        (chunk.metadata or {}).get("document_id") == doc_key for chunk in state.chunks
                    )
                ):
                    return {
                        "success": True,
                        "dataset_id": dataset_key,
                        "document_id": doc_key,
                        "deleted_chunks": 0,
                    }
                if not orphans or state is None or expected_metadata is None:
                    return {
                        "success": False,
                        "dataset_id": dataset_key,
                        "document_id": doc_key,
                        "message": "document not found",
                        "error_code": "dataset_document_not_found",
                    }
                if expected_version is not None or context is None or not context.tenant_id:
                    return {"success": False, "error_code": "dataset_document_conflict"}
                for metadata in orphans:
                    if metadata.get("tenant_id") != context.tenant_id or not document_visible_to(
                        metadata, context
                    ):
                        return {"success": False, "error_code": "dataset_document_not_found"}
                    if (
                        metadata.get("local_file") is not True
                        or type(metadata.get("grant_id")) is not int
                        or any(metadata.get(k) != v for k, v in expected_metadata.items())
                    ):
                        return {"success": False, "error_code": "dataset_document_conflict"}
            else:
                document = state.documents[doc_key]
                denied = _ensure_tenant_allowed(
                    context, document.tenant_id, dataset_id=dataset_key, operation="delete_document"
                )
                if denied is not None:
                    denied["document_id"] = doc_key
                    return denied
                if not document_visible_to(document.metadata, context) or any(
                    (chunk.metadata or {}).get("document_id") == doc_key
                    and not document_visible_to(chunk.metadata, context)
                    for chunk in state.chunks
                ):
                    return {"success": False, "error_code": "dataset_document_not_found"}
                if (
                    expected_version is not None
                    and document.version != expected_version
                    or (
                        expected_metadata is not None
                        and any(
                            (
                                document.metadata.get(key) != value
                                for key, value in expected_metadata.items()
                            )
                        )
                    )
                ):
                    return {"success": False, "error_code": "dataset_document_conflict"}
            persisted = False
            try:
                state.documents.pop(doc_key, None)
                state.elt_deletions.pop(doc_key, None)
                if digest:
                    state.elt_deletions[doc_key] = digest
                    while len(state.elt_deletions) > _MAX_ELT_DELETIONS:
                        state.elt_deletions.pop(next(iter(state.elt_deletions)))
                before = len(state.chunks)
                state.chunks = [
                    c
                    for c in state.chunks
                    if not isinstance(c.metadata, dict) or c.metadata.get("document_id") != doc_key
                ]
                self._renumber_chunks(state)
                self._vector._sync_vector_index_locked(state)
                self._vector._refresh_index_metadata(state)
                self._repository._persist_locked()
                persisted = True
            finally:
                if not persisted:
                    # Even if atomic replace succeeded before the error, only a
                    # fresh disk snapshot can establish the outcome on retry.
                    self._repository.lock.revision = None

        return {
            "success": True,
            "dataset_id": dataset_key,
            "document_id": doc_key,
            "deleted_chunks": before - len(state.chunks),
        }

    def set_chunk_enabled(
        self,
        dataset_id: str,
        document_id: str,
        key: str,
        *,
        version: int,
        enabled: bool,
        access_context: DatasetAccessContext | dict[str, Any] | None,
    ) -> dict[str, Any]:
        dataset_key = _clean_key(dataset_id, default="default")
        context = _coerce_access_context(access_context)
        if context is None or not context.actor_id or context.mod_id:
            return {"success": False, "error_code": "dataset_permission_denied"}
        denied = _ensure_dataset_permission(
            context, DATASET_WRITE_PERMISSION, dataset_id=dataset_key
        )
        if denied is not None:
            return denied
        with self._repository.lock:
            state = self._repository.datasets.get(dataset_key)
            document = state.documents.get(document_id) if state else None
            if (
                state is None
                or document is None
                or not document_visible_to(document.metadata, context)
            ):
                return {"success": False, "error_code": "dataset_document_not_found"}
            denied = _ensure_tenant_allowed(
                context, document.tenant_id, dataset_id=dataset_key, operation="set_chunk_enabled"
            )
            if denied is not None:
                return denied
            if (
                type(enabled) is not bool
                or type(version) is not int
                or version != document.version
                or not any(
                    (c.metadata or {}).get("document_id") == document_id
                    and document_visible_to(c.metadata, context)
                    and chunk_key(c) == key
                    for c in state.chunks
                )
            ):
                return {"success": False, "error_code": "dataset_chunk_conflict"}
            changed = (key in document.disabled_chunk_keys) == enabled
            if changed or state.index.get("vector_backend_sync_status") == "failed":
                try:
                    if enabled:
                        document.disabled_chunk_keys = document.disabled_chunk_keys - {key}
                    else:
                        document.disabled_chunk_keys = document.disabled_chunk_keys | {key}
                    self._vector._sync_vector_index_locked(state)
                    self._vector._refresh_index_metadata(state)
                    self._repository._persist_locked()
                except (OSError, RuntimeError, ValueError):
                    self._repository.lock.revision = None
                    return {"success": False, "error_code": "dataset_storage_unavailable"}
            status = state.index.get("vector_backend_sync_status")
            return {
                "success": status != "failed",
                "document_id": document_id,
                "version": version,
                "chunk_key": key,
                "enabled": enabled,
                "changed": changed,
                "persisted": True,
                "vector_backend_sync_status": status,
                **({"error_code": "dataset_vector_sync_failed"} if status == "failed" else {}),
            }

    def update_document_acl(
        self,
        dataset_id: str,
        document_id: str,
        *,
        acl: dict[str, Any] | None = None,
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Replace one document's access list without creating a new version."""
        dataset_key = _clean_key(dataset_id, default="default")
        doc_key = document_id.strip()
        context = _coerce_access_context(access_context)
        if context is None or not context.actor_id.strip():
            return {
                "success": False,
                "dataset_id": dataset_key,
                "document_id": doc_key,
                "error_code": "dataset_permission_denied",
                "message": "update_document_acl requires an actor context",
            }
        denied = _ensure_dataset_permission(
            context, DATASET_WRITE_PERMISSION, dataset_id=dataset_key
        )
        if denied is not None:
            return denied
        try:
            normalized = normalize_document_acl(acl)
        except ValueError as exc:
            return {
                "success": False,
                "dataset_id": dataset_key,
                "document_id": doc_key,
                "message": str(exc),
                "error_code": "dataset_acl_invalid",
            }
        with self._repository.lock:
            state = self._repository.datasets.get(dataset_key)
            document = state.documents.get(doc_key) if state is not None else None
            if state is None or document is None:
                return {
                    "success": False,
                    "dataset_id": dataset_key,
                    "document_id": doc_key,
                    "message": "document not found",
                    "error_code": "dataset_document_not_found",
                }
            denied = _ensure_tenant_allowed(
                context,
                document.tenant_id,
                dataset_id=dataset_key,
                operation="update_document_acl",
            )
            if denied is not None:
                denied["document_id"] = doc_key
                return denied
            if not document_visible_to(document.metadata, context):
                return {
                    "success": False,
                    "dataset_id": dataset_key,
                    "document_id": doc_key,
                    "message": "document not found",
                    "error_code": "dataset_document_not_found",
                }
            metadata = dict(document.metadata or {})
            if normalized:
                metadata[ACL_METADATA_KEY] = normalized
            else:
                metadata.pop(ACL_METADATA_KEY, None)
            metadata["acl_updated_at"] = _utc_now_iso()
            metadata["acl_updated_by"] = str(getattr(context, "actor_id", "") or "")
            document.metadata = metadata
            for chunk in state.chunks:
                if not isinstance(chunk.metadata, dict):
                    continue
                if str(chunk.metadata.get("document_id") or "") != doc_key:
                    continue
                chunk_metadata = dict(chunk.metadata)
                if normalized:
                    chunk_metadata[ACL_METADATA_KEY] = normalized
                else:
                    chunk_metadata.pop(ACL_METADATA_KEY, None)
                chunk.metadata = chunk_metadata
            self._vector._sync_vector_index_locked(state)
            self._vector._refresh_index_metadata(state)
            self._repository._persist_locked()
        return {
            "success": True,
            "dataset_id": dataset_key,
            "document_id": doc_key,
            "document": document.to_dict(),
            "acl": normalized,
        }

    def diff_versions(
        self,
        *,
        dataset_id: str,
        source: str,
        from_version: str | int,
        to_version: str | int = "latest",
        tenant_id: str = "",
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        dataset_key = _clean_key(dataset_id, default="default")
        source_label = source.strip()
        tenant_key, denied = _resolve_tenant_for_access(
            access_context,
            tenant_id,
            required_permission=DATASET_READ_PERMISSION,
            default_without_context="default",
            dataset_id=dataset_key,
        )
        if denied is not None:
            return denied
        visible = document_read_filter(dataset_key, access_context)
        with self._repository.lock:
            state = self._repository.datasets.get(dataset_key)
            if state is None:
                return {"success": False, "dataset_id": dataset_key, "message": "dataset not found"}
            from_doc = _resolve_document_for_version(
                state, source=source_label, tenant_id=tenant_key, version=from_version
            )
            to_doc = _resolve_document_for_version(
                state, source=source_label, tenant_id=tenant_key, version=to_version
            )
            if (
                from_doc is None
                or to_doc is None
                or not visible(from_doc.metadata)
                or not visible(to_doc.metadata)
            ):
                return {
                    "success": False,
                    "dataset_id": dataset_key,
                    "source": source_label,
                    "tenant_id": tenant_key,
                    "message": "document version not found",
                    "from_version": str(from_version),
                    "to_version": str(to_version),
                }
            from_text = _document_text_locked(state, from_doc.document_id)
            to_text = _document_text_locked(state, to_doc.document_id)
        from app.application.dataset_rag.source_authority import build_document_version_diff

        return build_document_version_diff(
            dataset_key, source_label, tenant_key, from_doc, to_doc, from_text, to_text
        )

    def rollback_document_version(
        self,
        *,
        dataset_id: str,
        source: str,
        target_version: str | int,
        tenant_id: str = "",
        metadata: dict[str, Any] | None = None,
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        from app.application.dataset_rag.source_authority import rollback_document_version_impl

        return rollback_document_version_impl(
            self,
            dataset_id=dataset_id,
            source=source,
            target_version=target_version,
            tenant_id=tenant_id,
            metadata=metadata,
            access_context=access_context,
        )
