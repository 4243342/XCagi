"""Export and restore portable tenant-scoped dataset snapshots."""

from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from typing import Any

from app.application.dataset_rag.access_policy import (
    DATASET_READ_PERMISSION,
    DATASET_WRITE_PERMISSION,
    _coerce_access_context,
    _ensure_dataset_permission,
    _resolve_tenant_for_access,
)
from app.application.dataset_rag.models import (
    DatasetAccessContext,
    _chunk_to_dict,
    _clean_key,
    _DatasetState,
    _utc_now_iso,
)
from app.application.dataset_rag.qa_pairs import scoped_qa_pairs
from app.application.dataset_rag.repository import DatasetRepository
from app.domain.app_pure.dataset_synonyms import normalize_synonyms


class DatasetTransfer:
    def __init__(
        self, repository: DatasetRepository, prepare_state: Callable[[_DatasetState], None]
    ) -> None:
        self._repository = repository
        self._prepare_loaded_state = prepare_state

    def export_dataset(
        self,
        dataset_id: str,
        *,
        tenant_id: str = "",
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Export a portable dataset snapshot (documents, chunks, synonyms)."""
        from app.application.dataset_rag.document_acl import document_read_filter
        from app.application.dataset_rag.portable_backup import validate_portable_capacity

        dataset_key = _clean_key(dataset_id, default="default")
        context = _coerce_access_context(access_context)
        tenant_key, denied = _resolve_tenant_for_access(
            context,
            tenant_id,
            required_permission=DATASET_READ_PERMISSION,
            default_without_context="",
            dataset_id=dataset_key,
        )
        if denied is not None:
            return denied
        visible = document_read_filter(dataset_key, context)
        with self._repository.lock:
            state = self._repository.datasets.get(dataset_key)
            if state is None:
                return {
                    "success": False,
                    "dataset_id": dataset_key,
                    "message": "dataset not found",
                    "error_code": "dataset_not_found",
                }
            restricted = {
                (chunk.metadata or {}).get("document_id")
                for chunk in state.chunks
                if not visible(chunk.metadata)
            }
            documents = [
                doc.to_dict()
                for doc in state.documents.values()
                if (not tenant_key or doc.tenant_id == tenant_key)
                and visible(doc.metadata)
            ]
            visible_ids = {row["document_id"] for row in documents}
            if restricted.intersection(visible_ids):
                return {
                    "success": False,
                    "dataset_id": dataset_key,
                    "error_code": "dataset_export_partial_document",
                    "message": "some chunks of an otherwise visible document are restricted",
                }
            for row in documents:
                row["metadata"] = {
                    k: v for k, v in row["metadata"].items() if not k.startswith("_")
                }
            chunks = []
            for chunk in state.chunks:
                metadata = chunk.metadata or {}
                key = metadata.get("document_id")
                if key in state.documents:
                    if key in visible_ids:
                        chunks.append(_chunk_to_dict(chunk, public=True))
                    continue
                owner = metadata.get("tenant_id")
                if (tenant_key and tenant_key != owner) or not visible(metadata):
                    continue
                if not isinstance(owner, str) or not owner.strip():
                    return {
                        "success": False,
                        "dataset_id": dataset_key,
                        "error_code": "dataset_export_unbound_chunks",
                        "message": "standalone chunk has no verifiable tenant",
                    }
                # Some early worksheet snapshots have only chunk rows, with a
                # source document reference but no document record.
                chunks.append({**_chunk_to_dict(chunk, public=True), "standalone": True})
            try:
                validate_portable_capacity(len(documents), len(chunks))
            except ValueError as exc:
                return {
                    "success": False,
                    "dataset_id": dataset_key,
                    "error_code": "dataset_export_too_large",
                    "message": str(exc),
                }
            synonyms = normalize_synonyms((state.index or {}).get("synonyms"))
            qa_pairs = (
                scoped_qa_pairs(state.index, tenant_key)
                if tenant_key
                else deepcopy(state.index.get("qa_pairs", []))
            )
        return {
            "success": True,
            "version": 1,
            "dataset_id": dataset_key,
            "exported_at": _utc_now_iso(),
            "tenant_id": tenant_key,
            "documents": documents,
            "chunks": chunks,
            "synonyms": synonyms,
            "qa_pairs": qa_pairs,
            "document_count": len(documents),
            "chunk_count": len(chunks),
            "qa_pair_count": len(qa_pairs),
        }

    def import_dataset(
        self,
        dataset_id: str,
        payload: Any,
        *,
        overwrite: bool = False,
        access_context: DatasetAccessContext | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Restore visible v1 records into the actor's tenant under one store lock.

        Other tenants, ACL-hidden documents, and the rebuild queue retain their
        original ownership. Shared synonyms must match for a partitioned restore.
        """
        dataset_key = _clean_key(dataset_id, default="default")
        context = _coerce_access_context(access_context)
        denied = _ensure_dataset_permission(
            context, DATASET_WRITE_PERMISSION, dataset_id=dataset_key
        )
        if denied is not None:
            return denied
        actor_tenant = _clean_key(str(getattr(context, "tenant_id", "") or ""), default="")
        if not actor_tenant and context is not None and not context.is_admin:
            return {
                "success": False,
                "dataset_id": dataset_key,
                "message": "actor tenant context is required",
                "error_code": "dataset_permission_denied",
            }
        from app.application.dataset_rag.document_acl import document_visible_to
        from app.application.dataset_rag.portable_backup import parse_portable_backup
        from app.application.dataset_rag.qa_pairs import MAX_QA_PAIRS

        def invalid(message: str) -> dict[str, Any]:
            return {
                "success": False,
                "dataset_id": dataset_key,
                "error_code": "dataset_import_invalid",
                "message": message,
            }

        try:
            backup = parse_portable_backup(
                payload, dataset_key=dataset_key, actor_tenant=actor_tenant
            )
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError) as exc:
            return invalid(str(exc))

        with self._repository.lock:
            existing = self._repository.datasets.get(dataset_key)
            state = deepcopy(existing) if existing is not None else _DatasetState(dataset_key)
            protected = {
                key
                for key, doc in state.documents.items()
                if doc.tenant_id != backup.actor_tenant
                or not document_visible_to(doc.metadata, context)
            }
            retained_standalone = []
            own_standalone = False
            for chunk in state.chunks:
                metadata = chunk.metadata or {}
                key = metadata.get("document_id")
                visible = document_visible_to(metadata, context)
                if key not in state.documents:
                    if metadata.get("tenant_id") == backup.actor_tenant and visible:
                        own_standalone = True
                    else:
                        retained_standalone.append(chunk)
                        if key:
                            protected.add(key)
                elif not visible:
                    protected.add(key)
            if protected.intersection(backup.documents.keys() | backup.standalone_ids):
                return {
                    "success": False,
                    "dataset_id": dataset_key,
                    "error_code": "dataset_document_conflict",
                    "message": "backup document identity unavailable",
                }
            other_qa = [
                pair
                for pair in state.index.get("qa_pairs", [])
                if pair.get("tenant_id") != backup.actor_tenant
            ]
            own_data = (
                own_standalone
                or (set(state.documents) - protected)
                or scoped_qa_pairs(state.index, backup.actor_tenant)
            )
            if own_data and not overwrite:
                return {
                    "success": False,
                    "dataset_id": dataset_key,
                    "error_code": "dataset_not_empty",
                    "message": "dataset already has records; pass overwrite=true",
                }
            if len(other_qa) + len(backup.qa_pairs) > MAX_QA_PAIRS:
                return invalid("restored QA exceeds dataset limit")
            if (
                protected or retained_standalone or other_qa
            ) and backup.synonyms != normalize_synonyms(state.index.get("synonyms")):
                return invalid("restore would replace shared dataset synonyms")
            for key, doc in state.documents.items():
                if key in protected or not doc.disabled_chunk_keys:
                    continue
                incoming = backup.documents.get(key)
                if incoming is None or not doc.disabled_chunk_keys.issubset(
                    incoming.disabled_chunk_keys
                ):
                    return invalid("disabled chunk identities require review before replacement")
            state.documents = {key: doc for key, doc in state.documents.items() if key in protected}
            state.chunks = [
                chunk
                for chunk in state.chunks
                if (chunk.metadata or {}).get("document_id") in state.documents
            ]
            for key in backup.documents.keys() | backup.standalone_ids:
                state.elt_deletions.pop(key, None)
            state.documents.update(backup.documents)
            state.chunks.extend(retained_standalone)
            state.chunks.extend(backup.chunks)
            state.index["synonyms"] = backup.synonyms
            state.index["qa_pairs"] = [
                *other_qa,
                *({**pair, "tenant_id": backup.actor_tenant} for pair in backup.qa_pairs),
            ]
            self._prepare_loaded_state(state)
            state.index.pop("_persist_after_load", None)
            self._repository.datasets[dataset_key] = state
            self._repository._persist_locked()
        return {
            "success": True,
            "dataset_id": dataset_key,
            "document_count": len(backup.documents),
            "chunk_count": len(backup.chunks),
            "synonym_count": len(backup.synonyms),
            "qa_pair_count": len(backup.qa_pairs),
        }
