"""Trusted dataset access context derived at the HTTP boundary."""

from __future__ import annotations

from fastapi import HTTPException, Request

from app.application.dataset_access import (
    dataset_access_context_from_request as dataset_access_context_from_request,
)
from app.application.dataset_access import (
    dataset_access_payload_from_request as dataset_access_payload_from_request,
)
from app.application.dataset_access import (
    inject_trusted_dataset_access as inject_trusted_dataset_access,
)
from app.application.dataset_rag_app_service import (
    DATASET_READ_PERMISSION,
    DATASET_WRITE_PERMISSION,
)
from app.infrastructure.auth.dependencies import get_logged_in_user
from app.mod_sdk.product_skus import resolve_product_sku
from app.utils.deployment import is_desktop_mode


def require_desktop_knowledge_access(request: Request) -> None:
    """Require a real session and RBAC permission before desktop knowledge actions."""
    if not is_desktop_mode() or resolve_product_sku() != "enterprise":
        return
    path = request.url.path.rstrip("/")
    if path in {"/api/knowledge/v1/status", "/api/knowledge/v1/health"}:
        return
    user = get_logged_in_user(request)
    read = request.method in {"GET", "HEAD"} or path.endswith(("/query", "/versions/diff"))
    if request.method == "POST":
        from app.fastapi_routes.knowledge_v1 import multi_query_datasets, stream_dataset_answer

        # Included routers may expose the original relative route.path. Only the
        # server-matched handlers identify these reads; names and URL suffixes do not.
        endpoint = request.scope.get("endpoint")
        if endpoint is stream_dataset_answer or endpoint is multi_query_datasets:
            read = True
    code = DATASET_READ_PERMISSION if read else DATASET_WRITE_PERMISSION
    from app.application.facades.session_facade import get_auth_service

    if not get_auth_service().has_permission(user, code):
        raise HTTPException(403, "权限不足")
