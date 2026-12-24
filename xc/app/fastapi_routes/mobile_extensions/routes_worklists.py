"""WorklistRoutes: explicit collaborators for one mobile capability."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, Body, Depends, Query, Request, Response
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from app.application.mobile_extensions.protocols import (
    EmployeeSsotPayloadCall,
    MobilePrincipal,
    UserDependency,
)
from app.fastapi_routes.mobile_extensions.read_models import MobileReadModels
from app.utils.device_system.mobile_api import format_mobile_response, paginate_list


def _error(message: str, status: int) -> JSONResponse:
    return JSONResponse(
        format_mobile_response(None, message, success=False, code=status),
        status_code=status,
    )


def _forbidden() -> JSONResponse:
    return _error("当前账号无权查看此工作清单", 403)


def _approval_box_page(
    read_models: MobileReadModels,
    scope: tuple[int, int],
    box: str,
    status: str | None,
    offset: int,
    limit: int,
) -> tuple[list[dict[str, Any]], int]:
    from app.application.approval_workspace.access import (
        can_review_workflow,
        is_workflow_request,
        node_has_reviewer,
    )
    from app.application.approval_workspace.repository import general_approval_scope
    from app.db.models.approval import ApprovalRequest, ApprovalStatus
    from app.infrastructure.tenant_scope import owned_tenant_scope

    uid, tenant = scope
    active_statuses = (ApprovalStatus.PENDING.value, ApprovalStatus.IN_PROGRESS.value)

    def item(row: ApprovalRequest) -> dict[str, Any]:
        return {
            "id": row.id,
            "title": row.title,
            "status": row.status,
            "request_no": row.request_no,
            "applicant_id": row.applicant_id,
            "business_type": row.business_type,
            "created_at": row.created_at.isoformat() if row.created_at else None,
            "submitted_at": row.submitted_at.isoformat() if row.submitted_at else None,
        }

    with owned_tenant_scope(tenant), read_models.ports.database() as db:
        query = db.query(ApprovalRequest).filter(
            ApprovalRequest.tenant_id == tenant,
            general_approval_scope(ApprovalRequest),
        )
        if box == "mine":
            query = query.filter(ApprovalRequest.applicant_id == uid)
            if status:
                query = query.filter(ApprovalRequest.status == status)
            total = query.count()
            rows = (
                query.order_by(ApprovalRequest.created_at.desc(), ApprovalRequest.id.desc())
                .offset(offset)
                .limit(limit)
                .all()
            )
            return [item(row) for row in rows], total

        if status in active_statuses:
            query = query.filter(ApprovalRequest.status == status)
        else:
            query = query.filter(ApprovalRequest.status.in_(active_statuses))
        query = query.order_by(ApprovalRequest.created_at.desc(), ApprovalRequest.id.desc())
        items: list[dict[str, Any]] = []
        total = 0
        for row in query.yield_per(200):
            current = row.current_node
            reviewable = node_has_reviewer(current, uid) or (
                current is None
                and is_workflow_request(row)
                and can_review_workflow(db, row, uid)
            )
            if reviewable:
                if offset <= total < offset + limit:
                    items.append(item(row))
                total += 1
        return items, total


@dataclass(frozen=True)
class WorklistRoutesPorts:
    read_models: MobileReadModels
    employee_ssot_payload: EmployeeSsotPayloadCall
    session_owner: Callable[[str], int | None] | None = None
    session_id: Callable[[Request], str] | None = None


class WorklistRoutes:
    def __init__(self, ports: WorklistRoutesPorts, get_user: UserDependency) -> None:
        self.ports = ports
        self.router = router = APIRouter()

        @router.get("/approval/requests", response_model=None)
        async def mobile_approval_list(
            request: Request,
            status: str | None = None,
            page: int = Query(1, ge=1),
            page_size: int = Query(50, ge=1, le=200),
            user: MobilePrincipal | None = Depends(get_user),
            box: str | None = Query(default=None, pattern="^(todo|mine)$"),
        ) -> object:
            def read_page():
                if user is None:
                    return JSONResponse(
                        format_mobile_response(None, "未授权", success=False, code=401),
                        status_code=401,
                    )
                scope = ports.read_models.worklist_scope(user)
                if scope is None:
                    return _forbidden()
                offset = (page - 1) * page_size
                if box in ("todo", "mine"):
                    items, total = _approval_box_page(
                        ports.read_models, scope, box, status, offset, page_size
                    )
                else:
                    items, total = ports.read_models.approval_page(scope, status, offset, page_size)
                return format_mobile_response(data=paginate_list(items, total, page, page_size))

            return await run_in_threadpool(read_page)

        self.mobile_approval_list = mobile_approval_list

        @router.get("/customers", response_model=None)
        async def mobile_customers(
            page: int = Query(1, ge=1),
            per_page: int = Query(20, ge=1, le=100),
            user: MobilePrincipal | None = Depends(get_user),
        ) -> object:
            def read_page():
                if user is None:
                    return JSONResponse(
                        format_mobile_response(None, "未授权", success=False, code=401),
                        status_code=401,
                    )
                from app.bootstrap import get_customer_app_service
                from app.infrastructure.tenant_scope import owned_tenant_scope

                scope = ports.read_models.worklist_scope(user, "customer.view")
                if scope is None:
                    return _forbidden()
                with owned_tenant_scope(scope[1]):
                    result = get_customer_app_service().get_all(page=page, per_page=per_page)
                if not result["success"]:
                    return JSONResponse(
                        format_mobile_response(None, result["message"], success=False, code=503),
                        status_code=503,
                    )
                items = [
                    {"id": row["id"], "name": row["customer_name"], "phone": row["contact_phone"]}
                    for row in result["data"]
                ]
                total = result["total"]
                return format_mobile_response(data=paginate_list(items, total, page, per_page))

            return await run_in_threadpool(read_page)

        self.mobile_customers = mobile_customers

        @router.get("/shipments", response_model=None)
        async def mobile_shipments(
            page: int = Query(1, ge=1),
            per_page: int = Query(20, ge=1, le=100),
            user: MobilePrincipal | None = Depends(get_user),
        ) -> object:
            def read_page():
                if user is None:
                    return JSONResponse(
                        format_mobile_response(None, "未授权", success=False, code=401),
                        status_code=401,
                    )
                scope = ports.read_models.worklist_scope(user, "shipment.view")
                if scope is None:
                    return _forbidden()
                items, total = ports.read_models.shipment_page(
                    scope[1], (page - 1) * per_page, per_page
                )
                return format_mobile_response(data=paginate_list(items, total, page, per_page))

            return await run_in_threadpool(read_page)

        self.mobile_shipments = mobile_shipments

        @router.get("/employee-ssot", response_model=None)
        async def mobile_employee_ssot(
            request: Request,
            response: Response,
            user: MobilePrincipal | None = Depends(get_user),
        ) -> object:
            if user is None:
                return JSONResponse(
                    format_mobile_response(None, "未授权", success=False, code=401),
                    status_code=401,
                )
            response.headers["Cache-Control"] = "private, no-store"
            return format_mobile_response(data=ports.employee_ssot_payload(request, user))

        self.mobile_employee_ssot = mobile_employee_ssot

        @router.get("/approval/requests/{request_id}", response_model=None)
        async def mobile_approval_detail(
            request_id: int, user: MobilePrincipal | None = Depends(get_user)
        ) -> object:
            def read_detail():
                if user is None:
                    return _error("未授权", 401)
                scope = ports.read_models.worklist_scope(user)
                if scope is None:
                    return _forbidden()
                from sqlalchemy.orm import joinedload

                from app.application import approval_workspace_app_service as svc
                from app.application.approval_workspace.access import (
                    can_review_workflow,
                    is_workflow_request,
                    node_has_reviewer,
                )
                from app.application.approval_workspace.repository import general_approval_scope
                from app.db.models.approval import (
                    ApprovalRecord,
                    ApprovalRequest,
                    ApprovalStatus,
                )
                from app.infrastructure.tenant_scope import owned_tenant_scope

                uid, tenant = scope
                with owned_tenant_scope(tenant):
                    with ports.read_models.ports.database() as db:
                        row = (
                            db.query(ApprovalRequest)
                            .options(joinedload(ApprovalRequest.current_node))
                            .filter(
                                ApprovalRequest.id == request_id,
                                ApprovalRequest.tenant_id == tenant,
                                general_approval_scope(ApprovalRequest),
                            )
                            .first()
                        )
                        if row is None:
                            return _error("审批请求不存在或无权查看", 404)
                        active = row.status in (
                            ApprovalStatus.PENDING.value,
                            ApprovalStatus.IN_PROGRESS.value,
                        )
                        acted = (
                            db.query(ApprovalRecord.id)
                            .filter(
                                ApprovalRecord.request_id == row.id,
                                ApprovalRecord.approver_id == uid,
                            )
                            .first()
                            is not None
                        )
                        if row.applicant_id != uid and not acted and not (
                            active
                            and (
                                node_has_reviewer(row.current_node, uid)
                                or (
                                    row.current_node is None
                                    and is_workflow_request(row)
                                    and can_review_workflow(db, row, uid)
                                )
                            )
                        ):
                            return _error("审批请求不存在或无权查看", 404)
                    result = svc.get_request_detail(request_id)
                if isinstance(result, dict) and result.get("success") is True:
                    return format_mobile_response(data=result.get("data"))
                return result

            return await run_in_threadpool(read_detail)

        self.mobile_approval_detail = mobile_approval_detail

        async def submit_decision(
            request_id: int, action: str, request: Request, body: dict[str, Any], user: object
        ) -> object:
            def run_decision():
                if user is None:
                    return _error("未授权", 401)
                scope = ports.read_models.worklist_scope(user)
                if scope is None:
                    return _forbidden()
                uid, tenant = scope
                sid = (
                    ports.session_id(request).strip()
                    if ports.session_id is not None
                    else (request.headers.get("x-session-id") or "").strip()
                )
                if not sid or (
                    ports.session_owner is not None and ports.session_owner(sid) != uid
                ):
                    return _error("登录会话未绑定当前账号，请重新登录后再审批", 401)
                from app.application import approval_workspace_app_service as svc
                from app.infrastructure.tenant_scope import owned_tenant_scope

                scoped = Request({**request.scope, "headers": [(b"x-session-id", sid.encode("latin-1"))]})
                with owned_tenant_scope(tenant):
                    if action == "approve":
                        result = svc.approve_request(request_id, scoped, dict(body or {}), None)
                    else:
                        result = svc.reject_request(request_id, scoped, dict(body or {}), None)
                if isinstance(result, JSONResponse):
                    return result
                if isinstance(result, dict):
                    ok = result.get("success") is True
                    message = str(result.get("message") or ("审批已提交" if ok else "审批未通过"))
                    return format_mobile_response(
                        result.get("data"), message, success=ok, code=200 if ok else 409
                    )
                return result

            return await run_in_threadpool(run_decision)

        @router.post("/approval/requests/{request_id}/approve", response_model=None)
        async def mobile_approval_approve(
            request_id: int,
            request: Request,
            body: dict[str, Any] = Body(default_factory=dict),
            user: MobilePrincipal | None = Depends(get_user),
        ) -> object:
            return await submit_decision(request_id, "approve", request, body, user)

        self.mobile_approval_approve = mobile_approval_approve

        @router.post("/approval/requests/{request_id}/reject", response_model=None)
        async def mobile_approval_reject(
            request_id: int,
            request: Request,
            body: dict[str, Any] = Body(default_factory=dict),
            user: MobilePrincipal | None = Depends(get_user),
        ) -> object:
            return await submit_decision(request_id, "reject", request, body, user)

        self.mobile_approval_reject = mobile_approval_reject

        @router.get("/inventory", response_model=None)
        async def mobile_inventory(
            page: int = Query(1, ge=1),
            per_page: int = Query(20, ge=1, le=100),
            keyword: str | None = None,
            user: MobilePrincipal | None = Depends(get_user),
        ) -> object:
            def read_page():
                if user is None:
                    return _error("未授权", 401)
                scope = ports.read_models.worklist_scope(user, "shipment.view")
                if scope is None:
                    return _forbidden()
                from app.mod_sdk.wms_workspace import inventory_page

                page_data = inventory_page(
                    scope[1],
                    movements=False,
                    page=page,
                    per_page=per_page,
                    keyword=(keyword or "").strip() or None,
                )
                items = [
                    {
                        **row,
                        "title": row.get("product_name") or "库存记录",
                        "name": row.get("product_name"),
                        "subtitle": (
                            f"{row.get('warehouse_name') or ''} 现存 "
                            f"{float(row.get('quantity') or 0):g} {row.get('unit') or ''}"
                        ).strip(),
                    }
                    for row in page_data["data"]
                ]
                return format_mobile_response(
                    data=paginate_list(items, page_data["total"], page, per_page)
                )

            return await run_in_threadpool(read_page)

        self.mobile_inventory = mobile_inventory
