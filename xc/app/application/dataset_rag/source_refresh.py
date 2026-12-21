"""Refresh versioned dataset sources under their existing tenant authority."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from typing import Any

from app.application.dataset_rag.access_policy import (
    DATASET_WRITE_PERMISSION,
    _coerce_access_context,
    _ensure_dataset_permission,
    _ensure_tenant_allowed,
    _resolve_tenant_for_access,
)
from app.application.dataset_rag.document_lifecycle import DocumentLifecycle
from app.application.dataset_rag.document_parser import normalize_chunk_config
from app.application.dataset_rag.models import (
    DatasetAccessContext,
    _clean_key,
    _source_synced_at,
    _utc_now_iso,
)
from app.application.dataset_rag.repository import DatasetRepository
from app.application.document_parsing.source_refresh import fetch_source_text, source_coordinates


def _refresh_chunk_config(metadata: dict[str, Any]) -> tuple[str, int, int]:
    def integer(key: str, default: int) -> int:
        value = metadata.get(key)
        if value is None or value == "":
            return default
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            raise ValueError("invalid source chunk configuration")
        # Older refresh treated numeric zero size as the default; keep that behavior.
        return default if key == "chunk_size" and value == 0 else int(value)

    strategy = metadata.get("chunk_strategy")
    if strategy is None or strategy == "":
        strategy = "semantic"
    if strategy not in ("semantic", "fixed"):
        raise ValueError("invalid source chunk configuration")
    size = integer("chunk_size", 500)
    overlap = integer("chunk_overlap", 50)
    return normalize_chunk_config(strategy, size, overlap)


def _manual_refresh_access_valid(
    context: DatasetAccessContext | None,
    refresh_access: Callable[[], DatasetAccessContext | None] | None,
) -> bool:
    # Never keep using the original (possibly stronger) permissions after
    # the bound actor's live authority changes.
    return refresh_access is None or (context is not None and refresh_access() == context)


class DatasetSourceRefresh:
    def __init__(
        self,
        repository: DatasetRepository,
        documents: DocumentLifecycle,
        refresh_one: Callable[..., dict[str, Any]],
    ) -> None:
        self._repository = repository
        self._documents = documents
        self._refresh_one = refresh_one

    def refresh_document(
        self,
        dataset_id: str,
        document_id: str,
        *,
        tenant_id: str = "",
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
        automatic: bool = False,
        refresh_access: Callable[[], DatasetAccessContext | None] | None = None,
    ) -> dict[str, Any]:
        """Re-fetch one document from its recorded external source and version it.

        Knowledge bases that sync Confluence / Notion / web pages keep the source
        coordinates so a re-sync produces a new version instead of a duplicate
        document. Unchanged content returns ``changed=false`` without a new version.
        """
        from app.application.dataset_rag.document_acl import document_visible_to

        dataset_key = _clean_key(dataset_id, default="default")
        doc_key = str(document_id or "").strip()
        context = _coerce_access_context(access_context)
        denied = _ensure_dataset_permission(
            context, DATASET_WRITE_PERMISSION, dataset_id=dataset_key
        )
        if denied is not None:
            return denied
        tenant_key, denied = _resolve_tenant_for_access(
            context,
            tenant_id,
            required_permission=DATASET_WRITE_PERMISSION,
            default_without_context="",
            dataset_id=dataset_key,
        )
        if denied is not None:
            return denied
        with self._repository.lock:
            state = self._repository.datasets.get(dataset_key)
            document = state.documents.get(doc_key) if state is not None else None
            snapshot = deepcopy(document.to_dict()) if document is not None else None
        if snapshot is None or not document_visible_to(snapshot.get("metadata"), context):
            return {
                "success": False,
                "dataset_id": dataset_key,
                "document_id": doc_key,
                "error_code": "dataset_document_not_found",
                "message": "document not found",
            }
        denied = _ensure_tenant_allowed(
            context,
            str(snapshot.get("tenant_id") or ""),
            dataset_id=dataset_key,
            operation="refresh_document",
        )
        if denied is not None:
            denied["document_id"] = doc_key
            return denied
        if tenant_key and tenant_key != str(snapshot.get("tenant_id") or ""):
            return {"success": False, "error_code": "dataset_source_scope_changed"}
        tenant_key = str(snapshot.get("tenant_id") or "")
        metadata = dict(snapshot.get("metadata") or {})
        coordinates = source_coordinates(metadata)
        if coordinates is None:
            return {
                "success": False,
                "dataset_id": dataset_key,
                "document_id": doc_key,
                "error_code": "dataset_refresh_unsupported",
                "message": "该文档没有可刷新的外部来源（支持 url / confluence / feishu / notion）",
            }
        kind, ref = coordinates
        authority_unavailable = {
            "success": False,
            "error_code": "dataset_source_authority_unavailable",
        }
        if not automatic and not _manual_refresh_access_valid(context, refresh_access):
            return authority_unavailable
        if automatic:
            from app.application.dataset_rag.source_authority import source_access

            context = source_access(
                snapshot, storage_path=self._repository.storage_path, dataset_id=dataset_key
            )
            if context is None or not document_visible_to(metadata, context):
                return {"success": False, "error_code": "dataset_source_authority_unavailable"}
            access_context = context
        try:
            text, source_label, extra_metadata = fetch_source_text(kind, ref)
        except ValueError as exc:
            return {
                "success": False,
                "dataset_id": dataset_key,
                "document_id": doc_key,
                "error_code": "dataset_refresh_failed",
                "message": str(exc),
            }
        if not str(text or "").strip():
            return {
                "success": False,
                "dataset_id": dataset_key,
                "document_id": doc_key,
                "error_code": "dataset_refresh_failed",
                "message": "来源返回空正文",
            }
        from app.infrastructure.document_parsing.request_budget import request_timeout

        request_timeout(15)
        if automatic:
            context = source_access(
                snapshot, storage_path=self._repository.storage_path, dataset_id=dataset_key
            )
            if context is None or not document_visible_to(metadata, context):
                return {"success": False, "error_code": "dataset_source_authority_unavailable"}
            access_context = context
        elif not _manual_refresh_access_valid(context, refresh_access):
            return authority_unavailable
        fresh_hash = hashlib.sha256(str(text).strip().encode("utf-8")).hexdigest()
        synced_at = _utc_now_iso()
        manual_authority_denied = False
        from app.infrastructure.document_parsing.errors import DocumentSourceError

        def source_write_guard() -> None:
            nonlocal manual_authority_denied
            from app.infrastructure.document_parsing.request_budget import (
                assert_source_write_allowed,
            )

            assert_source_write_allowed()
            if automatic:
                latest_access = source_access(
                    snapshot, storage_path=self._repository.storage_path, dataset_id=dataset_key
                )
                if latest_access is None or not document_visible_to(metadata, latest_access):
                    raise DocumentSourceError("source authorization changed before commit")
            elif not _manual_refresh_access_valid(context, refresh_access):
                manual_authority_denied = True
                raise DocumentSourceError("source authorization changed before commit")

        write_guard = source_write_guard if automatic or refresh_access is not None else None
        if fresh_hash == str(metadata.get("document_content_hash") or ""):
            try:
                marked = self._mark_source_synced(
                    dataset_key,
                    doc_key,
                    synced_at,
                    expected=snapshot,
                    guard=write_guard,
                )
            except DocumentSourceError:
                if manual_authority_denied:
                    return authority_unavailable
                raise
            if not marked:
                return {"success": False, "error_code": "dataset_source_changed_during_refresh"}
            return {
                "success": True,
                "dataset_id": dataset_key,
                "document_id": doc_key,
                "changed": False,
                "version": int(snapshot.get("version") or 1),
                "document": snapshot,
                "last_source_sync_at": synced_at,
            }
        try:
            chunk_strategy, chunk_size, chunk_overlap = _refresh_chunk_config(metadata)
        except ValueError:
            # A corrupt historical document must not abort the rest of the batch.
            return {
                "success": False,
                "dataset_id": dataset_key,
                "document_id": doc_key,
                "error_code": "dataset_refresh_invalid_chunk_config",
                "message": "来源分块配置无效，请修复原文档配置后重试",
            }
        for key in (
            "document_content_hash",
            "document_version",
            "version_label",
            "ingest_idempotency_key",
            "ingest_fingerprint",
        ):
            metadata.pop(key, None)
        metadata.update(extra_metadata)
        metadata.update(
            chunk_strategy=chunk_strategy,
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
        )
        metadata["last_source_sync_at"] = synced_at
        result = self._documents.ingest_document(
            dataset_id=dataset_key,
            # 版本按 source 归属，刷新必须沿用原 source，否则会被当成新文档从 v1 开始。
            source=str(snapshot.get("source") or source_label or ""),
            text=str(text),
            document_id=doc_key,
            chunk_strategy=chunk_strategy,
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
            metadata=metadata,
            tenant_id=tenant_key,
            access_context=access_context,
            expected_document_snapshot=snapshot,
            expected_source_version=int(snapshot.get("version") or 1),
            source_write_guard=write_guard,
            preserve_source_authority=automatic,
        )
        if manual_authority_denied:
            return authority_unavailable
        response = dict(result)
        response.update(
            {
                "changed": bool(result.get("success")),
                "previous_version": int(snapshot.get("version") or 1),
                "source_kind": kind,
            }
        )
        return response

    def _mark_source_synced(
        self,
        dataset_id: str,
        document_id: str,
        synced_at: str,
        *,
        expected: dict,
        guard: Callable[[], None] | None = None,
    ) -> bool:
        """内容未变时也记录同步时间，避免批量同步反复抓同一来源。"""
        with self._repository.lock:
            state = self._repository.datasets.get(dataset_id)
            document = state.documents.get(document_id) if state is not None else None
            if document is None or document.to_dict() != expected:
                return False
            if guard is not None:
                guard()
            document.metadata = {**(document.metadata or {}), "last_source_sync_at": synced_at}
            self._repository._persist_locked()
            return True

    def refresh_documents(
        self,
        dataset_id: str,
        *,
        tenant_id: str = "",
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
        limit: int = 50,
        max_age_hours: float | None = None,
        refresh_access: Callable[[], DatasetAccessContext | None] | None = None,
    ) -> dict[str, Any]:
        """Re-sync every document in the dataset that records external coordinates.

        Mature knowledge bases offer a scheduled / bulk source sync; per-document
        refresh alone cannot catch a whole Confluence space. Documents without a
        recorded source are counted as skipped instead of failing the batch.
        """
        from app.application.dataset_rag.document_acl import document_visible_to

        dataset_key = _clean_key(dataset_id, default="default")
        context = _coerce_access_context(access_context)
        denied = _ensure_dataset_permission(
            context, DATASET_WRITE_PERMISSION, dataset_id=dataset_key
        )
        if denied is not None:
            return denied
        tenant_key, denied = _resolve_tenant_for_access(
            context,
            tenant_id,
            required_permission=DATASET_WRITE_PERMISSION,
            default_without_context="",
            dataset_id=dataset_key,
        )
        if denied is not None:
            return denied
        with self._repository.lock:
            state = self._repository.datasets.get(dataset_key)
            snapshots = (
                [document.to_dict() for document in state.documents.values()]
                if state is not None
                else []
            )
        candidates: list[dict[str, Any]] = []
        skipped = 0
        fresh = 0
        cutoff = (
            datetime.now(UTC) - timedelta(hours=float(max_age_hours))
            if max_age_hours is not None and float(max_age_hours) > 0
            else None
        )
        for snapshot in sorted(snapshots, key=lambda item: str(item.get("document_id") or "")):
            if tenant_key and str(snapshot.get("tenant_id") or "") != tenant_key:
                continue
            if not document_visible_to(snapshot.get("metadata"), context):
                continue
            if source_coordinates(snapshot.get("metadata")) is None:
                skipped += 1
                continue
            if cutoff is not None:
                synced_at = _source_synced_at(snapshot.get("metadata"))
                if synced_at is not None and synced_at >= cutoff:
                    fresh += 1
                    continue
            candidates.append(snapshot)
        bounded = max(1, min(int(limit), 200))
        results: list[dict[str, Any]] = []
        changed = unchanged = failed = 0
        authority_denied = False
        for snapshot in candidates[:bounded]:
            doc_id = str(snapshot.get("document_id") or "")
            outcome = self._refresh_one(
                dataset_key,
                doc_id,
                tenant_id=tenant_key,
                access_context=access_context,
                refresh_access=refresh_access,
            )
            if not outcome.get("success"):
                failed += 1
                results.append(
                    {
                        "document_id": doc_id,
                        "source": str(snapshot.get("source") or ""),
                        "status": "failed",
                        "error_code": str(outcome.get("error_code") or "dataset_refresh_failed"),
                        "message": str(outcome.get("message") or ""),
                    }
                )
                if refresh_access is not None and outcome.get("error_code") == (
                    "dataset_source_authority_unavailable"
                ):
                    authority_denied = True
                    break
                continue
            is_changed = bool(outcome.get("changed"))
            changed += int(is_changed)
            unchanged += int(not is_changed)
            raw_document = outcome.get("document")
            document = raw_document if isinstance(raw_document, dict) else {}
            results.append(
                {
                    "document_id": doc_id,
                    "source": str(snapshot.get("source") or ""),
                    "status": "changed" if is_changed else "unchanged",
                    "version": int(document.get("version") or outcome.get("version") or 0),
                }
            )
        return {
            "success": not authority_denied,
            **({"error_code": "dataset_source_authority_unavailable"} if authority_denied else {}),
            "dataset_id": dataset_key,
            "tenant_id": tenant_key,
            "total": len(candidates),
            "processed": len(results),
            "changed": changed,
            "unchanged": unchanged,
            "failed": failed,
            "skipped": skipped,
            "fresh": fresh,
            "max_age_hours": float(max_age_hours) if max_age_hours is not None else 0.0,
            "truncated": len(candidates) > len(results),
            "documents": results,
        }
