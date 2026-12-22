"""Verified enterprise access to the existing manufacturing and inventory services."""

from contextlib import contextmanager

from fastapi import HTTPException, Request
from sqlalchemy.exc import SQLAlchemyError

from app.application.facades.session_facade import get_auth_service
from app.domain.shared_services.inventory_service import InventoryService
from app.domain.shared_services.manufacturing_service import ManufacturingService
from app.domain.shared_services.manufacturing_work_reports import (
    list_work_reports,
    record_work_report,
)
from app.infrastructure.auth.dependencies import get_logged_in_user
from app.infrastructure.tenant_scope import owned_tenant_scope
from app.mod_sdk.owner_workspace import module_read_permissions
from app.mod_sdk.runtime_frontend import authorized_install

MES_WORKSPACE_API_VERSION = 1
MOD_ID = "xcagi-mes"
_ACTION_PERMISSIONS = {
    "query_orders": "mes.view",
    "query_boms": "mes.view",
    "preview_material_requirements": "mes.view",
    "create_order": "mes.create_order",
    "confirm_order": "mes.confirm_order",
    "consume": "mes.consume",
    "finish": "mes.finish",
    "report": "mes.report",
}


@contextmanager
def workspace(request: Request, action: str):
    user = get_logged_in_user(request)
    tenant_id = user.tenant_id
    if type(tenant_id) is not int or tenant_id < 1:
        raise HTTPException(403, "生产执行需要已绑定企业的账号")
    authorized_install(request, MOD_ID)
    codes = module_read_permissions(request, user, set(get_auth_service().get_user_permissions(user)), MOD_ID)
    if not {"mes.view", _ACTION_PERMISSIONS[action]}.issubset(codes):
        raise HTTPException(403, "当前账号缺少此生产操作的权限")
    permissions = [name for name, code in _ACTION_PERMISSIONS.items() if code in codes]
    with owned_tenant_scope(tenant_id):
        try:
            yield ManufacturingService(), user.username, permissions
        except SQLAlchemyError as exc:
            raise HTTPException(503, "生产台账暂时无法读取或更新，请刷新工单核对状态") from exc


def active_warehouses() -> list[dict]:
    rows = InventoryService().get_warehouses(status="active")["data"]
    return [{"id": row["id"], "name": row["name"]} for row in rows]


__all__ = ["MOD_ID", "active_warehouses", "list_work_reports", "record_work_report", "workspace"]
