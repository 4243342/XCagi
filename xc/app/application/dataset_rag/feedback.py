"""Answer feedback records kept beside the dataset snapshot."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any
from uuid import uuid4

from filelock import FileLock

from app.application.dataset_rag.access_policy import (
    DATASET_ADMIN_PERMISSION,
    DATASET_READ_PERMISSION,
    _dataset_permission_denied,
    _resolve_tenant_for_access,
)
from app.application.dataset_rag.document_acl import document_visible_to
from app.application.dataset_rag.models import DatasetAccessContext, _utc_now_iso
from app.application.dataset_rag.repository import (
    DatasetRepository,
    load_dataset_rows,
    make_dataset_row_room,
    write_dataset_snapshot,
)

FEEDBACK_RATINGS = frozenset({"up", "down"})
_MAX_RECORDS_PER_DATASET = 2000


class DatasetFeedbackStore:
    """Append answer feedback per dataset without rewriting the dataset snapshot."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = FileLock(path.with_suffix(path.suffix + ".lock"))

    def record(
        self,
        *,
        dataset_id: str,
        tenant_id: str,
        rating: str,
        query: str = "",
        answer: str = "",
        comment: str = "",
        citations: list[dict[str, Any]] | None = None,
        actor_id: str = "",
    ) -> dict[str, Any]:
        if rating not in FEEDBACK_RATINGS:
            raise ValueError("rating must be 'up' or 'down'")
        record = {
            "feedback_id": f"fb_{uuid4().hex[:12]}",
            "dataset_id": dataset_id,
            "tenant_id": tenant_id,
            "actor_id": actor_id,
            "rating": rating,
            "query": query.strip()[:2000],
            "answer": answer.strip()[:4000],
            "comment": comment.strip()[:1000],
            "citations": _bounded_citations(citations),
            # A partial or legacy source list cannot authorize any original text.
            "source_document_ids": _source_document_ids(citations),
            "created_at": _utc_now_iso(),
        }
        with self._lock:
            payload = load_dataset_rows(self.path)
            rows = payload.setdefault(dataset_id, [])
            if not make_dataset_row_room(rows, tenant_id, _MAX_RECORDS_PER_DATASET):
                raise ValueError("dataset feedback capacity reached")
            rows.append(record)
            write_dataset_snapshot(self.path, payload)
        return record

    def summary(
        self,
        *,
        dataset_id: str,
        tenant_id: str,
        limit: int,
        repository: DatasetRepository,
        context: DatasetAccessContext | None,
    ) -> dict[str, Any]:
        rows = [
            row
            for row in load_dataset_rows(self.path).get(dataset_id, [])
            if not tenant_id or row.get("tenant_id") == tenant_id
        ]
        up = sum(1 for row in rows if row.get("rating") == "up")
        down = sum(1 for row in rows if row.get("rating") == "down")
        rated = up + down
        size = max(1, min(limit, 100))
        if context is None or context.is_admin or DATASET_ADMIN_PERMISSION in context.permissions:
            latest = list(reversed(rows[-size:]))
        else:
            latest = _own_visible_feedback(rows, repository, dataset_id, context, tenant_id, size)
        return {
            "total": rated,
            "up": up,
            "down": down,
            "satisfaction": round(up / rated, 4) if rated else None,
            "latest": latest,
        }


def _own_visible_feedback(
    rows: list[dict[str, Any]],
    repository: DatasetRepository,
    dataset_id: str,
    context: DatasetAccessContext,
    tenant_id: str,
    limit: int,
) -> list[dict[str, Any]]:
    authored = [
        row
        for row in reversed(rows)
        if context.actor_id
        and row.get("actor_id") == context.actor_id
        and isinstance(row.get("source_document_ids"), list)
        and row["source_document_ids"]
    ]
    if not authored:
        return []
    requested_ids = {
        doc for row in authored for doc in row["source_document_ids"] if isinstance(doc, str)
    }
    with repository.lock:
        state = repository.datasets.get(dataset_id)
        if state is None:
            return []
        visible = set()
        for doc_id in requested_ids:
            doc = state.documents.get(doc_id)
            if doc and doc.tenant_id == tenant_id and document_visible_to(doc.metadata, context):
                visible.add(doc_id)
        # Imported snapshots can restrict individual chunks of a visible document.
        for chunk in state.chunks:
            metadata = chunk.metadata or {}
            doc_id = metadata.get("document_id")
            if (
                isinstance(doc_id, str)
                and doc_id in visible
                and not document_visible_to(metadata, context)
            ):
                visible.discard(doc_id)
        return [
            row
            for row in authored
            if all(isinstance(doc, str) and doc in visible for doc in row["source_document_ids"])
        ][:limit]


def feedback_tenant(
    context: DatasetAccessContext | None, tenant_id: str, *, dataset_id: str
) -> tuple[str, dict[str, Any] | None]:
    # Only a platform administrator can review feedback from other tenants.
    if (
        context is not None
        and not context.is_admin
        and DATASET_ADMIN_PERMISSION in context.permissions
    ):
        if not context.tenant_id or (tenant_id and tenant_id != context.tenant_id):
            return "", _dataset_permission_denied(
                dataset_id=dataset_id,
                permission=DATASET_READ_PERMISSION,
                message="feedback review requires the reviewer's own tenant",
                context=context,
            )
        tenant_id = context.tenant_id
    return _resolve_tenant_for_access(
        context,
        tenant_id,
        required_permission=DATASET_READ_PERMISSION,
        default_without_context="",
        dataset_id=dataset_id,
    )


def _source_document_ids(citations: list[dict[str, Any]] | None) -> list[str]:
    if not citations or len(citations) > 10:
        return []
    ids = []
    for row in citations:
        doc_id = row.get("document_id") if isinstance(row, dict) else None
        if not isinstance(doc_id, str) or not doc_id or len(doc_id) > 160:
            return []
        ids.append(doc_id)
    return list(dict.fromkeys(ids))


def _citation_score(value: object) -> float:
    """Keep the legacy zero default only for absent, null or empty-string scores."""
    if value is None or value == "":
        return 0.0
    error = "citation score must be a finite number"
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError(error)
    try:
        score = float(value)
    except (OverflowError, ValueError) as exc:
        raise ValueError(error) from exc
    if not math.isfinite(score):
        raise ValueError(error)
    return score


def _bounded_citations(citations: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    bounded: list[dict[str, Any]] = []
    for row in (citations or [])[:10]:
        if not isinstance(row, dict):
            continue
        bounded.append(
            {
                "source": str(row.get("source") or "")[:300],
                "chunk_index": row.get("chunk_index")
                if isinstance(row.get("chunk_index"), int)
                else None,
                "score": _citation_score(row.get("score")),
            }
        )
    return bounded
