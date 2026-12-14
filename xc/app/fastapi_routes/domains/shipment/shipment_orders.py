"""
出货单 / 订单 / 出货记录 —— 继承自归档 ``ai_assistant_compat`` + ``shipment`` 蓝图端点契约的 FastAPI 补全。

覆盖：

- ``/api/orders*``、``/orders/next_number``（AI 助手根路径）
- ``/api/shipment/generate|print|download/*`` 与 ``/api/shipment/orders*``（与归档 ``shipment`` 蓝图对齐）
- ``GET /api/shipment/list`` 统一注册
- ``/api/shipment/shipment-records/*``

历史：统一 FastAPI 入口后兼容层未挂载上述路径时，前端会出现大量 404。
"""

from __future__ import annotations

import importlib
import logging
import os
import re
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import FileResponse, JSONResponse

from app.bootstrap import get_shipment_application_service_core
from app.fastapi_routes.domains.shipment import shipment_agent_runtime as _shipment_agent_runtime
from app.infrastructure.auth.business_scope_gate import require_scoped_business_permission
from app.utils.operational_errors import RECOVERABLE_ERRORS
from app.utils.security.safe_download_path import (
    UnsafeDownloadPathError,
    resolve_under_allowed_dirs,
)

_agent_node_output = _shipment_agent_runtime.agent_node_output
_run_shipment_records_agent = _shipment_agent_runtime.run_shipment_records_agent
_run_shipment_orders_agent = _shipment_agent_runtime.run_shipment_orders_agent

logger = logging.getLogger(__name__)

router = APIRouter(
    tags=["shipment-orders-compat"],
    dependencies=[Depends(require_scoped_business_permission("shipment.view", "shipment.edit"))],
)


def _svc():
    return get_shipment_application_service_core()


def _resolve_shipment_output_path(file_arg: object, tenant_id: int | None = None) -> Path | None:
    from app.utils.path_io.path_utils import get_app_data_dir, get_shipment_output_dir

    if tenant_id is None:
        output_dir = Path(get_shipment_output_dir()).resolve()
    else:
        output_dir = (
            Path(get_app_data_dir()).resolve()
            / "tenants"
            / str(int(tenant_id))
            / "shipment_outputs"
        ).resolve()
    try:
        candidate = resolve_under_allowed_dirs(str(file_arg or ""), [output_dir])
    except (OSError, UnsafeDownloadPathError):
        return None
    return candidate if candidate.is_file() else None


def _safe_shipment_export_path(result: dict[str, Any]) -> str | None:
    from pathlib import Path

    from app.infrastructure.workspace import resolve_existing_file_under_root
    from app.utils.path_io.path_utils import get_data_dir

    filename = os.path.basename(str(result.get("filename") or ""))
    if not re.fullmatch(r"shipment_records_[^/\\]{1,160}_\d{8}_\d{6}\.xlsx", filename):
        return None
    try:
        candidate = resolve_existing_file_under_root(
            Path(get_data_dir()).resolve() / "exports", filename
        )
    except (OSError, ValueError):
        return None
    return str(candidate)


@router.get("/orders/next_number", name="orders_next_number_root")
@router.get("/api/shipment/orders/next_number", name="orders_next_number_under_shipment")
@router.get("/api/orders/next_number")
def orders_next_number_under_api(suffix: str = Query(default="A")):
    try:
        return {"success": True, "data": _svc().reserve_order_number(suffix)}
    except RECOVERABLE_ERRORS as exc:
        logger.exception("订单取号失败")
        raise HTTPException(status_code=503, detail="订单取号失败，请稍后重试") from exc


orders_next_number_root = orders_next_number_under_shipment = orders_next_number_under_api


# ----- /api/shipment（归档 shipment 蓝图，与 /api/orders* 镜像）-----


@router.post("/api/shipment/generate-batch")
def shipment_generate_batch(request: Request, payload: dict[str, Any] = Body(default_factory=dict)):
    """批量生成：兼容测试与旧前端字段（customer_name / items）。"""
    shipments = payload.get("shipments") or []
    if not shipments:
        raise HTTPException(status_code=400, detail="shipments 不能为空")
    receipt, status = _run_shipment_orders_agent(
        request=request,
        action="generate_batch",
        params={"shipments": shipments},
        route_path="/api/shipment/generate-batch",
    )
    return JSONResponse(jsonable_encoder(receipt), status_code=status)


@router.post("/api/shipment/generate")
def shipment_generate(request: Request, payload: dict[str, Any] = Body(default_factory=dict)):
    unit_name = str(payload.get("unit_name") or "").strip()
    products = payload.get("products") or []
    if not unit_name:
        raise HTTPException(status_code=400, detail="单位名称不能为空")
    if not products:
        raise HTTPException(status_code=400, detail="产品列表不能为空")
    try:
        receipt, status = _run_shipment_orders_agent(
            request=request,
            action="generate",
            params={
                "unit_name": unit_name,
                "products": products,
                **{
                    key: payload[key]
                    for key in ("date", "template_id", "template_name", "order_number")
                    if key in payload
                },
            },
            route_path="/api/shipment/generate",
        )
        return JSONResponse(receipt, status_code=status)
    except RECOVERABLE_ERRORS:
        logger.exception("shipment generate failed")
        return JSONResponse(
            {"success": False, "message": "发货单生成服务暂时不可用"},
            status_code=500,
        )


@router.post("/api/shipment/print")
def shipment_print(request: Request, payload: dict[str, Any] = Body(default_factory=dict)):
    file_path = payload.get("file_path")
    order_id = payload.get("order_id")

    if not file_path:
        raise HTTPException(status_code=400, detail="文件路径不能为空")
    resolved_file = _resolve_shipment_output_path(file_path)
    if resolved_file is None:
        return JSONResponse(
            {"success": False, "message": "文件不存在"},
            status_code=404,
        )
    try:
        if order_id:
            try:
                int(order_id)
            except RECOVERABLE_ERRORS:
                raise HTTPException(status_code=400, detail="order_id 无效")
        receipt, status = _run_shipment_orders_agent(
            request=request,
            action="print",
            params={
                "file_path": str(resolved_file),
                **{key: payload[key] for key in ("order_id", "printer_name") if key in payload},
            },
            route_path="/api/shipment/print",
        )
        return JSONResponse(receipt, status_code=status)
    except HTTPException:
        raise
    except RECOVERABLE_ERRORS:
        logger.exception("shipment print failed")
        return JSONResponse(
            {"success": False, "message": "发货单打印服务暂时不可用"},
            status_code=500,
        )


@router.get("/api/shipment/download/{filename:path}")
def shipment_download(filename: str, request: Request):
    if not filename or "/" in filename or "\\" in filename or ".." in filename:
        return JSONResponse({"success": False, "message": "文件名无效"}, status_code=400)
    from app.infrastructure.auth.dependencies import resolve_session_user

    user = resolve_session_user(request)
    tenant_id = getattr(user, "tenant_id", None) if user is not None else None
    file_path = _resolve_shipment_output_path(filename, tenant_id=tenant_id)
    if file_path is None:
        return JSONResponse({"success": False, "message": "文件不存在"}, status_code=404)
    return FileResponse(file_path, filename=filename, media_type="application/octet-stream")


@router.get("/api/shipment/orders")
def shipment_orders_list(limit: int = Query(default=100, ge=1, le=5000)):
    orders_list = _svc().get_orders(limit=limit) or []
    inner = {"success": True, "data": orders_list, "count": len(orders_list)}
    return {"success": True, "data": inner, "count": len(inner)}


@router.get("/api/shipment/creation-receipts/{event_id}")
def shipment_creation_receipt(event_id: str, request: Request):
    from app.domain.context.current_request import current_tenant_id, owned_tenant_scope
    from app.infrastructure.auth.dependencies import require_permission
    from app.infrastructure.persistence.shipment_creation_receipt import (
        read_shipment_creation_receipt,
    )

    user = require_permission("shipment.view")(request)
    tenant = user.tenant_id
    if type(tenant) is not int or tenant <= 0 or current_tenant_id() not in (None, tenant):
        raise HTTPException(403, "缺少发货原件的企业读取权限")
    with owned_tenant_scope(tenant):
        receipt = read_shipment_creation_receipt(event_id)
    if receipt is None:
        raise HTTPException(404, "未找到发货签发记录")
    return {"success": True, "data": receipt}


@router.get("/api/shipment/orders/latest")
def shipment_orders_latest():
    orders = _svc().get_orders(limit=10) or []
    return {"success": True, "data": orders}


@router.post("/api/orders/set-sequence", name="api_orders_set_sequence")
@router.post("/api/shipment/orders/set-sequence")
def shipment_orders_set_sequence(
    request: Request, payload: dict[str, Any] = Body(default_factory=dict)
):
    sequence = int(payload.get("sequence", 1))
    receipt, status = _run_shipment_orders_agent(
        request=request,
        action="set_sequence",
        params={"sequence": sequence},
        route_path=request.scope["route"].path,
    )
    return JSONResponse(receipt, status_code=status)


@router.post("/api/orders/reset-sequence", name="api_orders_reset_sequence")
@router.post("/api/shipment/orders/reset-sequence")
def shipment_orders_reset_sequence(request: Request):
    receipt, status = _run_shipment_orders_agent(
        request=request,
        action="reset_sequence",
        params={},
        route_path=request.scope["route"].path,
    )
    return JSONResponse(receipt, status_code=status)


@router.delete("/api/shipment/orders/clear-all")
def shipment_orders_clear_all(request: Request):
    receipt, status = _run_shipment_orders_agent(
        request=request,
        action="clear_all",
        params={},
        route_path="/api/shipment/orders/clear-all",
    )
    return JSONResponse(receipt, status_code=status)


_api_order_routes = importlib.import_module(
    "app.fastapi_routes.domains.shipment.shipment_api_order_routes"
)
api_orders_list = _api_order_routes.api_orders_list
api_orders_create = _api_order_routes.api_orders_create
api_orders_delete_root = _api_order_routes.api_orders_delete_root
api_orders_latest = _api_order_routes.api_orders_latest
api_orders_search = _api_order_routes.api_orders_search
api_orders_set_sequence = _api_order_routes.api_orders_set_sequence
api_orders_reset_sequence = _api_order_routes.api_orders_reset_sequence
api_orders_purchase_units = _api_order_routes.api_orders_purchase_units
api_orders_clear_shipment = _api_order_routes.api_orders_clear_shipment
api_orders_export = _api_order_routes.api_orders_export
api_orders_clear_all = _api_order_routes.api_orders_clear_all
api_orders_update = _api_order_routes.api_orders_update
api_orders_get = _api_order_routes.api_orders_get
shipment_orders_delete = _api_order_routes.shipment_orders_delete


shipment_orders_purchase_units = _api_order_routes.shipment_orders_purchase_units
shipment_orders_clear_shipment = _api_order_routes.shipment_orders_clear_shipment
shipment_orders_search = _api_order_routes.shipment_orders_search


@router.get("/api/shipment/orders/{order_number}")
def shipment_orders_get(order_number: str):
    order = _svc().get_order(str(order_number))
    if order:
        return {"success": True, "data": order}
    raise HTTPException(status_code=404, detail="订单不存在")


# ----- /api/shipment/shipment-records -----


@router.get("/api/shipment/records")
def shipment_records_dashboard_alias(
    unit: str | None = Query(default=None),
    unit_name: str | None = Query(default=None),
    per_page: int = Query(default=100, ge=1, le=500),
    sort: str | None = Query(default=None),
):
    """企业客服等页面使用的短路径；与 shipment-records/records 同源，支持 per_page。"""
    _ = sort  # 预留与前端 sort=created_at_desc 对齐；列表默认按 created_at 倒序
    u = (unit or unit_name or "").strip() or None
    records = _svc().get_shipment_records(u, limit=per_page)
    return {"success": True, "data": records}


@router.get("/api/shipment/shipment-records/records")
@router.get("/api/shipment/shipment-records/records/", include_in_schema=False)
def shipment_records_list(
    unit: str | None = Query(default=None),
    unit_name: str | None = Query(default=None),
    per_page: Annotated[int | None, Query(ge=1, le=100)] = None,
):
    try:
        from app.mod_sdk.erp_domain_dispatch import try_invoke_erp_domain_handler

        mod_out = try_invoke_erp_domain_handler(
            "shipment",
            "records_list",
            unit=unit,
            unit_name=unit_name,
        )
        if mod_out is not None:
            # Keep installed providers on their original call contract.
            if (
                per_page is not None
                and isinstance(mod_out, dict)
                and isinstance(mod_out.get("data"), list)
            ):
                return {**mod_out, "data": mod_out["data"][:per_page]}
            return mod_out
    except RECOVERABLE_ERRORS:
        logger.debug("erp domain shipment.records_list dispatch skipped", exc_info=True)
    u = (unit or unit_name or "").strip() or None
    records = _svc().get_shipment_records(u, limit=per_page or 100)
    return {"success": True, "data": records}


@router.post("/api/shipment/shipment-records/record")
def shipment_records_create(request: Request, payload: dict[str, Any] = Body(...)):
    """新建出货记录（从出货记录管理页手动建单）。"""
    unit_name = str(payload.get("unit_name") or payload.get("purchase_unit") or "").strip()
    if not unit_name:
        raise HTTPException(status_code=400, detail="缺少购买单位")
    products = payload.get("products") or []
    if not isinstance(products, list):
        products = []
    receipt, status = _run_shipment_records_agent(
        request=request,
        action="create",
        params={
            "unit_name": unit_name,
            "products": products,
            **{key: payload[key] for key in ("contact_person", "contact_phone") if key in payload},
        },
        route_path="/api/shipment/shipment-records/record",
    )
    return JSONResponse(receipt, status_code=status)


@router.patch("/api/shipment/shipment-records/record")
def shipment_records_patch(request: Request, payload: dict[str, Any] = Body(...)):
    record_id = payload.get("id")
    if not record_id:
        raise HTTPException(status_code=400, detail="缺少记录 ID")
    receipt, status = _run_shipment_records_agent(
        request=request,
        action="update",
        params={**payload, "id": int(record_id)},
        route_path="/api/shipment/shipment-records/record",
    )
    return JSONResponse(receipt, status_code=status)


@router.delete("/api/shipment/shipment-records/record")
def shipment_records_delete(request: Request, payload: dict[str, Any] = Body(...)):
    record_id = payload.get("id")
    if not record_id:
        raise HTTPException(status_code=400, detail="缺少记录 ID")
    receipt, status = _run_shipment_records_agent(
        request=request,
        action="delete",
        params={"id": int(record_id)},
        route_path="/api/shipment/shipment-records/record",
    )
    return JSONResponse(receipt, status_code=status)


@router.get("/api/shipment/shipment-records/export")
def shipment_records_export(
    request: Request,
    unit: str | None = Query(default=None),
    unit_name: str | None = Query(default=None),
    template_id: str | None = Query(default=None),
    status: str | None = Query(default=None),
):
    return _shipment_export_response(
        request, unit or unit_name, template_id, status, failure_status=500
    )


def _shipment_export_response(
    request: Request,
    unit: str | None,
    template_id: str | None,
    status: str | None,
    *,
    failure_status: int,
):
    from app.infrastructure.auth.dependencies import resolve_session_user

    user = resolve_session_user(request)
    result = _svc().export_shipment_records(
        unit_name=(unit or "").strip() or None,
        template_id=template_id,
        status_filter=status,
        layout_owner_user_id=getattr(user, "id", None),
        layout_tenant_id=getattr(user, "tenant_id", None),
    )
    if not result.get("success"):
        return JSONResponse(result, status_code=failure_status)
    file_path = _safe_shipment_export_path(result)
    if not file_path:
        return JSONResponse(
            {"success": False, "message": "未找到可下载的出货记录文件"}, status_code=500
        )
    return FileResponse(
        file_path,
        filename=os.path.basename(file_path),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
