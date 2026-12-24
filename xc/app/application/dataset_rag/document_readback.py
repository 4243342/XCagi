"""Read committed document evidence for agent ingestion and rollback."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from typing import Any

from app.application.dataset_rag.access_policy import (
    DATASET_READ_PERMISSION,
    _ensure_dataset_permission,
)
from app.application.dataset_rag.document_acl import (
    document_visible_to,
)
from app.application.dataset_rag.models import (
    DatasetAccessContext,
    _clean_key,
    _DatasetState,
    _dict_to_retrieved_chunk,
    _document_from_dict,
    _document_text_locked,
    _resolve_document_for_version,
    _resolve_document_version,
)
from app.application.dataset_rag.repository import DatasetRepository
from app.utils.operational_errors import RECOVERABLE_ERRORS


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


def elt_deletion_digest(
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


def elt_deletion_confirmed(
    state: _DatasetState | None,
    payload: dict[str, Any] | None,
    doc_key: str,
    digest: str | None,
) -> bool:
    """Require the same receipt and complete removal in memory and on disk."""
    if not digest or state is None or payload is None:
        return False
    receipts = payload.get("elt_deletions")
    chunks = payload.get("chunks")
    return (
        doc_key not in state.documents
        and doc_key not in payload["documents"]
        and state.elt_deletions.get(doc_key) == digest
        and isinstance(receipts, dict)
        and receipts.get(doc_key) == digest
        and isinstance(chunks, list)
        and all(
            isinstance(row, dict)
            and isinstance(row.get("metadata"), dict)
            and row["metadata"].get("document_id") != doc_key
            for row in chunks
        )
        and all((chunk.metadata or {}).get("document_id") != doc_key for chunk in state.chunks)
    )


def _snapshot_document(snapshot: dict[str, Any], document_id: str) -> tuple[dict, list[dict]]:
    document = snapshot.get("documents", {}).get(document_id)
    chunks = snapshot.get("chunks")
    if (
        not isinstance(document, dict)
        or document.get("document_id") != document_id
        or type(document.get("version")) is not int
        or document["version"] < 1
        or not isinstance(chunks, list)
        or any(
            not isinstance(chunk, dict) or not isinstance(chunk.get("metadata"), dict)
            for chunk in chunks
        )
    ):
        raise ValueError("document snapshot unavailable")
    return document, [
        chunk for chunk in chunks if chunk["metadata"].get("document_id") == document_id
    ]


def capture_agent_rollback(
    step, context: dict[str, Any], read_repository: Callable[[], DatasetRepository]
) -> dict[str, Any]:
    """Freeze the existing target version before the rollback can create a new one."""
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest as canonical_hash
    from app.infrastructure.auth.agent_mod_scope import agent_dataset_access_context

    try:
        access = agent_dataset_access_context(context)
        dataset_id = _clean_key(str(step.params.get("dataset_id") or ""), default="default")
        if _ensure_dataset_permission(access, DATASET_READ_PERMISSION, dataset_id=dataset_id):
            return {}
        snapshot = read_repository().read_committed_dataset(dataset_id)
        if snapshot is None:
            return {}
        state = _DatasetState(
            dataset_id,
            documents={
                key: _document_from_dict(value)
                for key, value in snapshot["documents"].items()
                if isinstance(value, dict)
                and value.get("tenant_id") == access.tenant_id
                and value.get("source") == str(step.params.get("source") or "").strip()
            },
        )
        target = _resolve_document_for_version(
            state,
            source=str(step.params.get("source") or "").strip(),
            tenant_id=access.tenant_id,
            version=step.params.get("target_version"),
        )
        if target is None or not document_visible_to(target.metadata, access):
            return {}
        document, chunks = _snapshot_document(snapshot, target.document_id)
        if len(chunks) != target.chunk_count or any(
            chunk["metadata"].get("tenant_id") != access.tenant_id
            or type(chunk["metadata"].get("document_version")) is not int
            or chunk["metadata"].get("document_version") != target.version
            or not document_visible_to(chunk["metadata"], access)
            for chunk in chunks
        ):
            return {}
        return {
            "document_id": target.document_id,
            "version": target.version,
            "document_sha256": canonical_hash(document),
            "chunks_sha256": canonical_hash(chunks),
        }
    except RECOVERABLE_ERRORS:
        return {}


def document_content_mismatch(
    document: dict[str, Any],
    chunks: list[dict[str, Any]],
    *,
    text: str,
    access: DatasetAccessContext,
    dataset_id: str,
) -> str | None:
    """Check one committed document and its chunks against normalized source text.

    Callers retain authorization, receipt and source binding. This shared check
    only reads the supplied snapshot; ``chunks`` must belong to this document.
    """
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    tenant = access.tenant_id
    metadata = document.get("metadata")
    if (
        not tenant
        or document.get("tenant_id") != tenant
        or not isinstance(metadata, dict)
        or metadata.get("tenant_id") != tenant
        or metadata.get("document_content_hash") != digest
        or document.get("parser") != "inline_text"
        or document.get("text_length") != len(text)
        or type(document.get("version")) is not int
        or document["version"] < 1
        or type(metadata.get("document_version")) is not int
        or metadata.get("document_version") != document["version"]
        or type(document.get("chunk_count")) is not int
        or document["chunk_count"] < 1
        or not document_visible_to(metadata, access)
    ):
        return "result_document_mismatch"
    if len(chunks) != document["chunk_count"] or any(
        not isinstance(chunk, dict)
        or not isinstance(chunk.get("metadata"), dict)
        or type(chunk.get("char_start")) is not int
        or type(chunk.get("char_end")) is not int
        for chunk in chunks
    ):
        return "result_document_chunks_changed"
    coverage = 0
    for chunk in sorted(chunks, key=lambda chunk: chunk["char_start"]):
        start, end, chunk_meta = chunk["char_start"], chunk["char_end"], chunk["metadata"]
        if (
            not (0 <= start < end <= len(text))
            or (start > coverage and text[coverage:start].strip())
            or str(chunk.get("text") or "").strip() != text[start:end].strip()
            or chunk.get("source") != document.get("source")
            or chunk.get("source_url") != document.get("source")
            or chunk_meta.get("source") != document.get("source")
            or chunk_meta.get("document_id") != document.get("document_id")
            or chunk_meta.get("dataset_id") != dataset_id
            or chunk_meta.get("tenant_id") != tenant
            or type(chunk_meta.get("document_version")) is not int
            or chunk_meta.get("document_version") != document["version"]
            or chunk_meta.get("version_label") != document.get("version_label")
            or chunk_meta.get("document_content_hash") != digest
            or not document_visible_to(chunk_meta, access)
        ):
            return "result_document_chunks_changed"
        coverage = max(coverage, end)
    return "result_document_chunks_changed" if text[coverage:].strip() else None


def verify_agent_document(
    step,
    call,
    output: dict[str, Any],
    context: dict[str, Any],
    read_repository: Callable[[], DatasetRepository],
) -> dict[str, Any]:
    """Read the approved inline document and chunks, never rerun ingestion or indexing."""
    from app.application.agent_orchestrator.tool_permission import (
        _fingerprint,
        _reread_claim,
        idempotency_scope_key,
    )
    from app.application.agent_orchestrator.verification_readback import _report
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest as canonical_hash
    from app.infrastructure.auth.agent_mod_scope import agent_dataset_access_context

    source = "dataset_document_store"
    access = agent_dataset_access_context(context)
    dataset_id = _clean_key(str(step.params.get("dataset_id") or ""), default="default")
    if _ensure_dataset_permission(access, DATASET_READ_PERMISSION, dataset_id=dataset_id):
        return _report("inconclusive", "result_read_permission_unavailable", source)
    rollback = step.action == "rollback_version"
    delete_doc = step.action == "delete_document"
    parsed_file = bool(step.params.get("file_path"))
    text = str(step.params.get("text") or "").strip()
    if not (rollback or text or parsed_file or delete_doc):
        return _report("inconclusive", "result_source_verification_unavailable", source)
    key = idempotency_scope_key(context, step.tool_id, step.action, step.params)
    receipt = _reread_claim(key, durable_read_only=True)
    if receipt is None or receipt.get("inflight") or not isinstance(receipt.get("output"), dict):
        return _report("inconclusive", "result_receipt_unavailable", source)
    if receipt.get("fingerprint") != _fingerprint(step.params, context) or canonical_hash(
        receipt["output"]
    ) != canonical_hash(output):
        return _report("failed", "result_receipt_mismatch", source)
    repository = read_repository()
    if canonical_hash(str(repository.storage_path)) != (
        call.metadata.get("verification_contract") or {}
    ).get("dataset_store_sha256"):
        return _report("failed", "result_scope_mismatch", source)
    snapshot = repository.read_committed_dataset(dataset_id)
    if delete_doc:
        document_id = str(step.params.get("document_id") or "").strip()
        if (
            output.get("success") is not True
            or str(output.get("dataset_id") or "") != dataset_id
            or not document_id
            or str(output.get("document_id") or "") != document_id
        ):
            return _report("failed", "result_scope_mismatch", source)
        if not isinstance(snapshot, dict) or not isinstance(snapshot.get("documents"), dict) or not isinstance(snapshot.get("chunks"), list):
            return _report("inconclusive", "result_source_unavailable", source)
        still_present = document_id in snapshot["documents"] or any(
            isinstance(chunk, dict)
            and (chunk.get("metadata") or {}).get("document_id") == document_id
            for chunk in snapshot["chunks"]
        )
        if still_present:
            return _report("failed", "result_document_chunks_changed", source)
        return _report(
            "verified",
            "result_document_verified",
            source,
            dataset_id=dataset_id,
            document_id=document_id,
            scope="current_deleted_document_storage",
            vector_index_verified=False,
        )
    returned = output.get("document")
    if (
        snapshot is None
        or not isinstance(snapshot.get("documents"), dict)
        or not isinstance(snapshot.get("chunks"), list)
        or not isinstance(returned, dict)
        or not isinstance(returned.get("document_id"), str)
    ):
        return _report("inconclusive", "result_document_unavailable", source)
    target_evidence = {}
    if rollback:
        baseline = (call.metadata.get("verification_contract") or {}).get("rollback_target") or {}
        target_id = str(baseline.get("document_id") or "")
        if not target_id:
            return _report("inconclusive", "result_document_baseline_unavailable", source)
        target, target_chunks = _snapshot_document(snapshot, target_id)
        if (
            canonical_hash(target) != baseline.get("document_sha256")
            or canonical_hash(target_chunks) != baseline.get("chunks_sha256")
            or output.get("rolled_back_from") != target
            or target.get("tenant_id") != access.tenant_id
            or target.get("version") != baseline.get("version")
            or not document_visible_to(target.get("metadata"), access)
        ):
            return _report("failed", "result_rollback_target_changed", source)
        if any(not document_visible_to(chunk["metadata"], access) for chunk in target_chunks):
            return _report("failed", "result_rollback_target_changed", source)
        try:
            state = _DatasetState(
                dataset_id,
                documents={target_id: _document_from_dict(target)},
                chunks=[_dict_to_retrieved_chunk(chunk) for chunk in target_chunks],
            )
            text = _document_text_locked(state, target_id)
        except ValueError:
            return _report("failed", "result_rollback_target_integrity_unavailable", source)
        target_evidence = {
            "target_document_id": target_id,
            "target_version": baseline["version"],
            "target_document_sha256": baseline["document_sha256"],
        }
    document_id = returned["document_id"]
    document = snapshot["documents"].get(document_id)
    if not isinstance(document, dict) or canonical_hash(document) != canonical_hash(returned):
        return _report("failed", "result_document_changed", source)
    metadata = document.get("metadata")
    if rollback and (
        not isinstance(metadata, dict)
        or metadata.get("rollback") is not True
        or metadata.get("rollback_from_document_id") != target_evidence["target_document_id"]
        or metadata.get("rollback_from_version") != target_evidence["target_version"]
        or document_id == target_evidence["target_document_id"]
        or type(document.get("version")) is not int
        or document["version"] <= target_evidence["target_version"]
    ):
        return _report("failed", "result_rollback_mismatch", source)
    tenant = str(context.get("tenant_id") or "")
    if (
        not tenant
        or document.get("tenant_id") != tenant
        or output.get("dataset_id") != dataset_id
        or document.get("document_id") != document_id
        or output.get("chunk_count") != document.get("chunk_count")
        or (step.params.get("document_id") and step.params["document_id"] != document_id)
    ):
        return _report("failed", "result_document_mismatch", source)
    chunks = snapshot["chunks"]
    if any(
        not isinstance(chunk, dict) or not isinstance(chunk.get("metadata"), dict)
        for chunk in chunks
    ):
        return _report("inconclusive", "result_document_unavailable", source)
    chunks = [chunk for chunk in chunks if chunk["metadata"].get("document_id") == document_id]
    file_document = parsed_file or str(document.get("parser") or "") != "inline_text"
    digest = str((metadata or {}).get("document_content_hash") or "")
    if file_document and not rollback:
        if (
            type(document.get("chunk_count")) is not int
            or not chunks
            or len(chunks) != document["chunk_count"]
            or len(digest) != 64
            or not document_visible_to(document.get("metadata") or {}, access)
            or any(
                not isinstance(chunk.get("text"), str)
                or not chunk["text"].strip()
                or chunk["metadata"].get("document_content_hash") != digest
                or chunk["metadata"].get("dataset_id") != dataset_id
                or chunk["metadata"].get("tenant_id") != document.get("tenant_id")
                or chunk["metadata"].get("version_label") != document.get("version_label")
                or chunk["metadata"].get("document_version") != document.get("version")
                or not document_visible_to(chunk["metadata"], access)
                for chunk in chunks
            )
        ):
            return _report("failed", "result_document_chunks_changed", source)
    else:
        mismatch = document_content_mismatch(
            document, chunks, text=text, access=access, dataset_id=dataset_id
        )
        if mismatch:
            return _report("failed", mismatch, source)
    if rollback:
        # Rollback preserves exact file whitespace, unlike normalized inline ingestion.
        try:
            restored = _DatasetState(
                dataset_id,
                documents={document_id: _document_from_dict(document)},
                chunks=[_dict_to_retrieved_chunk(chunk) for chunk in chunks],
            )
            if _document_text_locked(restored, document_id) != text:
                raise ValueError("restored document differs from rollback target")
        except ValueError:
            return _report("failed", "result_document_chunks_changed", source)
    if (
        step.params.get("version")
        and document["version"]
        != _resolve_document_version(
            _DatasetState(dataset_id),
            source=document["source"],
            tenant_id=tenant,
            requested=step.params["version"],
        )
    ) or (
        not output.get("duplicate")
        and document.get("source") != (
            str(step.params.get("source") or "").strip()
            or ("inline" if not file_document else str(document.get("source") or ""))
        )
    ):
        return _report("failed", "result_document_mismatch", source)
    return _report(
        "verified",
        "result_document_verified",
        source,
        dataset_id=dataset_id,
        document_id=document_id,
        tenant_id=tenant,
        actor_id=access.actor_id,
        document_version=document["version"],
        text_sha256=hashlib.sha256(text.encode("utf-8")).hexdigest() if text else digest,
        chunk_count=len(chunks),
        chunks_sha256=canonical_hash(chunks),
        receipt_sha256=canonical_hash(receipt["output"]),
        scope="current_rollback_document_storage"
        if rollback
        else ("current_parsed_document_storage" if file_document else "current_inline_document_storage"),
        vector_index_verified=False,
        **target_evidence,
    )
