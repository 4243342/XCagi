"""Tenant-scoped projection of ERP reorder rules, stock and outstanding purchase lines."""

from datetime import date
from decimal import Decimal

from fastapi import HTTPException, Request
from sqlalchemy import and_, case, func, or_, select

from app.application.facades.session_facade import get_auth_service
from app.db.models import (
    InventoryLedger,
    Product,
    PurchaseOrder,
    PurchaseOrderItem,
    Supplier,
    Warehouse,
)
from app.db.session import get_db
from app.domain.shared_services.replenishment_service import reorder_quantity
from app.infrastructure.auth.dependencies import get_logged_in_user
from app.infrastructure.tenant_scope import owned_tenant_scope
from app.mod_sdk.owner_workspace import module_read_permissions
from app.mod_sdk.runtime_frontend import authorized_install

SCM_WORKSPACE_API_VERSION = 1
MOD_ID = "xcagi-scm"
DRAFT_PERMISSIONS = {"tool.purchase.create_order", "tool.purchase.query_orders"}


def _access(request: Request):
    user = get_logged_in_user(request)
    tenant = getattr(user, "tenant_id", None)
    if type(tenant) is not int or tenant <= 0:
        raise HTTPException(403, "供应链工作台需要已绑定企业的账号")
    authorized_install(request, MOD_ID)
    codes = module_read_permissions(request, user, set(get_auth_service().get_user_permissions(user)), MOD_ID)
    if "scm.plan.view" not in codes:
        raise HTTPException(403, "缺少供应链计划查看权限")
    return tenant, codes


def access_tenant(request: Request, *, for_draft=False) -> int:
    tenant, codes = _access(request)
    if for_draft and not codes.issuperset(DRAFT_PERMISSIONS):
        raise HTTPException(403, "需要采购订单创建及查看权限")
    return tenant


def _quantity(value):
    return format(Decimal(value), ".4f")


def _open_lines(db, tenant, product_id=None):
    line, order = PurchaseOrderItem, PurchaseOrder
    received = func.coalesce(line.received_quantity, 0)
    query = (
        db.query(
            line.product_id,
            line.id.label("line_id"),
            line.unit,
            line.quantity,
            received.label("received"),
            (line.quantity - received).label("remaining"),
            order.id.label("order_id"),
            order.order_no,
            order.delivery_date,
            order.supplier_id,
        )
        .join(order, order.id == line.order_id)
        .filter(
            line.tenant_id == tenant,
            order.tenant_id == tenant,
            order.status.in_(("approved", "partial")),
            line.quantity > received,
        )
    )
    if product_id is not None:
        query = query.filter(line.product_id == product_id)
    return query.subquery()


def _same_unit(unit):
    sku_unit = func.coalesce(func.trim(Product.unit), "")
    return and_(sku_unit != "", func.coalesce(func.trim(unit), "") == sku_unit)


def supply_plan(db, tenant, *, page=1, per_page=30, today=None, product_id=None):
    # Aggregate each source before joining: multiple batches and PO lines must not
    # multiply one another. Stock and its matching PO remainder share one SQL read.
    ledger = InventoryLedger
    stock_match = _same_unit(ledger.unit)
    stock = (
        db.query(
            ledger.product_id,
            func.sum(case((stock_match, ledger.available_quantity), else_=0)).label("available"),
            func.sum(case((and_(~stock_match, ledger.available_quantity != 0), 1), else_=0)).label(
                "mismatch"
            ),
        )
        .join(Product, Product.id == ledger.product_id)
        .filter(ledger.tenant_id == tenant, Product.tenant_id == tenant)
    )
    if product_id is not None:
        stock = stock.filter(ledger.product_id == product_id)
    stock = stock.group_by(ledger.product_id).subquery()
    lines = _open_lines(db, tenant, product_id)
    match = _same_unit(lines.c.unit)
    late = lines.c.delivery_date < (today or date.today())
    pending = (
        db.query(
            lines.c.product_id,
            func.sum(case((match, lines.c.remaining), else_=0)).label("open_quantity"),
            func.sum(case((and_(match, late), lines.c.remaining), else_=0)).label("overdue"),
            func.sum(case((match, 0), else_=1)).label("mismatch"),
        )
        .join(Product, Product.id == lines.c.product_id)
        .filter(Product.tenant_id == tenant)
        .group_by(lines.c.product_id)
        .subquery()
    )
    available = func.coalesce(stock.c.available, 0)
    rows = (
        db.query(
            Product,
            available,
            func.coalesce(pending.c.open_quantity, 0),
            func.coalesce(pending.c.overdue, 0),
            (func.coalesce(pending.c.mismatch, 0) + func.coalesce(stock.c.mismatch, 0)),
        )
        .outerjoin(stock, stock.c.product_id == Product.id)
        .outerjoin(pending, pending.c.product_id == Product.id)
        .filter(
            Product.tenant_id == tenant,
            Product.is_active == 1,
            Product.min_stock > 0,
            # SQLite's aggregate can fall a fraction of a fourth decimal below the target.
            func.round(available, 4) < Product.min_stock,
        )
    )
    if product_id is not None:
        rows = rows.filter(Product.id == product_id)
    total = rows.count()
    data = []
    for p, current, on_order, overdue, mismatches in (
        rows.order_by(Product.name, Product.id).offset((page - 1) * per_page).limit(per_page)
    ):
        target_gap = reorder_quantity(current, p.min_stock, p.max_stock or 0)
        data.append(
            {
                "product_id": p.id,
                "product_code": p.model_number,
                "name": p.name,
                "unit": p.unit,
                "min_stock": _quantity(p.min_stock),
                "max_stock": _quantity(p.max_stock or 0),
                "current_quantity": _quantity(current),
                "suggest_quantity": _quantity(target_gap),
                "open_quantity": _quantity(on_order),
                "overdue_quantity": _quantity(overdue),
                "unmatched_unit_lines": mismatches,
                "net_quantity": None
                if mismatches or not (p.unit or "").strip()
                else _quantity(max(target_gap - on_order, 0)),
            }
        )
    return {"success": True, "page": page, "per_page": per_page, "total": total, "data": data}


def open_orders(db, tenant, product_id, *, page=1, per_page=30, today=None):
    lines = _open_lines(db, tenant, product_id)
    rows = (
        db.query(lines, Supplier.name.label("supplier_name"))
        .join(Product, Product.id == lines.c.product_id)
        .outerjoin(Supplier, and_(Supplier.id == lines.c.supplier_id, Supplier.tenant_id == tenant))
        .filter(Product.tenant_id == tenant)
    )
    total = rows.count()
    data = []
    for row in (
        rows.order_by(lines.c.delivery_date.asc().nulls_last(), lines.c.line_id)
        .offset((page - 1) * per_page)
        .limit(per_page)
    ):
        data.append(
            {
                "order_id": row.order_id,
                "line_id": row.line_id,
                "order_no": row.order_no,
                "supplier_name": row.supplier_name,
                "delivery_date": row.delivery_date,
                "unit": row.unit,
                "ordered_quantity": _quantity(row.quantity),
                "received_quantity": _quantity(row.received),
                "open_quantity": _quantity(row.remaining),
                "overdue": row.delivery_date is not None
                and row.delivery_date < (today or date.today()),
            }
        )
    return {"success": True, "data": data, "total": total, "page": page, "per_page": per_page}


def read_plan(request, *, page, per_page):
    tenant, codes = _access(request)
    with owned_tenant_scope(tenant), get_db() as db:
        return {
            **supply_plan(db, tenant, page=page, per_page=per_page),
            "can_create": codes.issuperset(DRAFT_PERMISSIONS),
        }


def read_open_orders(request, product_id, *, page, per_page):
    tenant = access_tenant(request)
    with owned_tenant_scope(tenant), get_db() as db:
        return open_orders(db, tenant, product_id, page=page, per_page=per_page)


def _active_warehouses(tenant):
    return select(Warehouse.id, Warehouse.name, Warehouse.code).where(
        Warehouse.tenant_id == tenant, Warehouse.status == "active"
    )


def require_active_warehouse(db, tenant, warehouse_id):
    if db.scalar(_active_warehouses(tenant).where(Warehouse.id == warehouse_id)) is None:
        raise HTTPException(404, "当前企业没有此启用的收货仓库")


def list_warehouses(request, q):
    tenant = access_tenant(request, for_draft=True)
    query = _active_warehouses(tenant)
    if term := q.strip():
        query = query.where(
            or_(
                Warehouse.name.icontains(term, autoescape=True),
                Warehouse.code.icontains(term, autoescape=True),
            )
        )
    with owned_tenant_scope(tenant), get_db() as db:
        rows = db.execute(query.order_by(Warehouse.name, Warehouse.id).limit(30)).mappings()
        return {"data": [dict(row) for row in rows]}
