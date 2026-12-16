"""Resolve knowledge access through the existing trusted HTTP principal owner."""

from __future__ import annotations

from typing import Any

from fastapi import Request

from app.application.dataset_rag.models import DatasetAccessContext
from app.utils.operational_errors import RECOVERABLE_ERRORS


def _dataset_access_context_from_request(request: Request) -> DatasetAccessContext:
    from app.infrastructure.auth.dataset_access import dataset_access_context_from_request

    return dataset_access_context_from_request(request) or DatasetAccessContext()


def _dataset_access_payload_from_request(request: Request) -> dict[str, Any]:
    from app.infrastructure.auth.dataset_access import dataset_access_payload_from_request

    return dataset_access_payload_from_request(request)


def _dataset_read_tenant_scope(access: Any | None) -> str:
    """Tenant filter for per-dataset status/graph reads.

    Omniscient overview counts all tenants inside each dataset for admins. Per-dataset
    status/graph must use the same scope; otherwise admin console shows e.g. 1013 docs
    in the strip while the active space graph stays empty (filtered by admin's
    synthetic ``platform`` tenant).
    """
    if access is None:
        return ""
    if bool(getattr(access, "is_admin", False)):
        return ""
    permissions = getattr(access, "permissions", None) or ()
    try:
        from app.application.dataset_rag_app_service import DATASET_ADMIN_PERMISSION

        if DATASET_ADMIN_PERMISSION in permissions:
            return ""
    except RECOVERABLE_ERRORS:
        pass
    return str(getattr(access, "tenant_id", "") or "")
