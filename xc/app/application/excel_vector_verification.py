"""Independent, owner-scoped readback of the original Excel index write."""

import hashlib
import io
import json
import time
from pathlib import Path
from typing import Any

from app.application.excel_vector_access import excel_vector_owner
from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
from app.utils.operational_errors import RECOVERABLE_ERRORS


def _chunks_digest(chunks) -> str:
    return canonical_digest(
        sorted(
            json.dumps(
                {"content": chunk["content"], "metadata": chunk["metadata"]},
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
            for chunk in chunks
        )
    )


def capture_excel_vector(step, context) -> dict[str, Any]:
    from app.application.agent_orchestrator.verification_readback import _MAX_FILE_BYTES
    from app.application.excel_vector_app_service import (
        get_excel_vector_ingest_app_service,
        get_excel_vector_search_app_service,
        read_excel_sheets,
    )

    try:
        owner = excel_vector_owner(context, step.action, step.params)
        baseline = {"owner_sha256": canonical_digest(owner.values), "captured_at": time.time()}
        requested = str(step.params.get("index_id") or "").strip()
        if step.action == "delete":
            row = get_excel_vector_search_app_service().read_index_receipt(
                requested,
                runtime_context=context,
                action=step.action,
                params=step.params,
            )
            return {**baseline, "index_id": requested, "existed": row is not None}
        path = Path(step.params["file_path"])
        with path.open("rb") as stream:
            data = stream.read(_MAX_FILE_BYTES + 1)
        if len(data) > _MAX_FILE_BYTES:
            return {"unavailable": "excel_verification_input_limit"}
        service = get_excel_vector_ingest_app_service()
        chunks = service._build_chunks(read_excel_sheets(io.BytesIO(data)), source_file=path.name)
        return {
            **baseline,
            "index_id": requested,
            "source_file": path.name,
            "name": str(step.params.get("index_name") or path.stem).strip(),
            "source_sha256": hashlib.sha256(data).hexdigest(),
            "chunk_count": len(chunks),
            "chunks_sha256": _chunks_digest(
                [{"content": row.content, "metadata": row.metadata} for row in chunks]
            ),
        }
    except RECOVERABLE_ERRORS:
        return {"unavailable": "excel_source_or_scope_unavailable"}


def verify_excel_vector(step, call, output, context) -> dict[str, Any]:
    from app.application.agent_orchestrator.verification_receipt_shape import _report
    from app.application.excel_vector_app_service import get_excel_vector_search_app_service

    source = "owned_excel_index"
    before = (call.metadata.get("verification_contract") or {}).get("excel_vector_baseline") or {}
    if before.get("unavailable") or not before.get("owner_sha256"):
        return _report("inconclusive", "excel_index_baseline_unavailable", source)
    try:
        owner = excel_vector_owner(context, step.action, step.params)
        if canonical_digest(owner.values) != before["owner_sha256"]:
            return _report("failed", "excel_index_owner_changed", source)
        index_id = str(output.get("index_id") or "")
        if not index_id or (before["index_id"] and index_id != before["index_id"]):
            return _report("failed", "excel_index_target_mismatch", source)
        row = get_excel_vector_search_app_service().read_index_receipt(
            index_id,
            runtime_context=context,
            action=step.action,
            params=step.params,
        )
        if step.action == "delete":
            if output.get("success") is True and before.get("existed") and row is None:
                return _report(
                    "verified", "result_verified", source, index_id=index_id, deleted=True
                )
            return _report("failed", "excel_index_delete_mismatch", source)
        if row is None or not before["chunk_count"]:
            return _report("failed", "excel_index_snapshot_missing", source)
        if (
            output.get("success") is not True
            or row["name"] != before["name"]
            or row["source_file"] != before["source_file"]
            or row["chunk_count"] != before["chunk_count"]
            or len(row["chunks"]) != before["chunk_count"]
            or output.get("chunk_count") != before["chunk_count"]
            or _chunks_digest(row["chunks"]) != before["chunks_sha256"]
            or not row["updated_at"] >= before["captured_at"]
            or (not before["index_id"] and row["created_at"] < before["captured_at"])
        ):
            return _report("failed", "excel_index_snapshot_mismatch", source)
        return _report(
            "verified",
            "result_verified",
            source,
            index_id=index_id,
            chunk_count=row["chunk_count"],
            source_sha256=before["source_sha256"],
            chunks_sha256=before["chunks_sha256"],
            owner_sha256=before["owner_sha256"],
        )
    except RECOVERABLE_ERRORS:
        return _report("inconclusive", "excel_index_readback_unavailable", source)
