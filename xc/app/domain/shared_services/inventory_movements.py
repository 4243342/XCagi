from __future__ import annotations

import importlib
import logging
import math
from contextlib import nullcontext
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.application.agent_orchestrator.business_write_guard import worker_write_guard
from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger("app.domain.shared_services.inventory_service")


def _facade():
    return importlib.import_module("app.domain.shared_services.inventory_service")


def _active_location(db, warehouse_id, location_id):
    return location_id is None or db.query(_facade().StorageLocation).filter_by(
        id=location_id, warehouse_id=warehouse_id, status="active"
    ).first() is not None


def _physical_ledgers(db, product_id, warehouse_id, batch_no, location_id):
    return db.query(_facade().InventoryLedger).filter_by(
        product_id=product_id, warehouse_id=warehouse_id, batch_no=batch_no, location_id=location_id
    ).limit(2).all()


def _posted_stock_out(db, model, product_id, reference_type, reference_id):
    query = db.query(model).filter(
        model.product_id == product_id,
        model.transaction_type == "out",
        model.reference_type == reference_type,
        model.reference_id == reference_id,
    )
    return query.first()


def _stock_balance_matches(db: Any, column: Any, observed: Decimal) -> Any:
    """Compare SQLite's stored floats at the ledger's declared NUMERIC(18, 4) scale."""
    if db.get_bind().dialect.name == "sqlite":
        column = func.round(column, 4, type_=column.type)
    return column == observed


def _stock_values_fit(db: Any, *values: Decimal) -> bool:
    """Reject quantities that cannot be stored at the declared ledger scale."""
    sqlite = db.get_bind().dialect.name == "sqlite"
    return all(
        value.is_finite()
        and abs(value) < Decimal("100000000000000")
        and value == value.quantize(Decimal("0.0001"))
        and (not sqlite or Decimal(format(float(value), ".4f")) == value)
        for value in values
    )


def _move_available(
    db: Any,
    ledger: Any,
    delta: Decimal,
    now: datetime,
    *,
    require_active_warehouse: bool = False,
) -> bool:
    """Atomic physical/free-stock movement bound to the original tenant and row."""
    model = _facade().InventoryLedger
    physical = Decimal(str(ledger.quantity or 0))
    available = Decimal(str(ledger.available_quantity or 0))
    reserved = Decimal(str(ledger.reserved_quantity or 0))
    if (
        physical < 0
        or available < 0
        or reserved < 0
        or physical != available + reserved
        or available + delta < 0
    ):
        return False
    # Check before the CAS so a failed movement never mutates an outer transaction.
    if not _stock_values_fit(
        db, physical, available, reserved, delta, physical + delta, available + delta
    ):
        return False
    query = db.query(model).filter(
        model.id == ledger.id,
        model.tenant_id == ledger.tenant_id,
        _stock_balance_matches(db, model.quantity, physical),
        _stock_balance_matches(db, model.available_quantity, available),
        _stock_balance_matches(db, model.reserved_quantity, reserved),
    )
    if require_active_warehouse:
        warehouse = _facade().Warehouse
        query = query.filter(
            db.query(warehouse.id)
            .filter(
                warehouse.id == ledger.warehouse_id,
                warehouse.tenant_id == ledger.tenant_id,
                warehouse.status == "active",
            )
            .exists()
        )
    changed = query.update(
        {
            model.quantity: (physical + delta).quantize(Decimal("0.0001")),
            model.available_quantity: (available + delta).quantize(Decimal("0.0001")),
            model.updated_at: now,
        },
        synchronize_session=False,
    )
    if changed != 1:
        return False
    db.refresh(ledger)
    return True


def transfer_notes(source, target, execution_key, remark):
    """Preserve the original transfer labels and bind agent postings to their host step."""
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

    marker = f" | transfer:{canonical_digest(execution_key)}:" if execution_key else ""
    suffix = marker + canonical_digest(remark) if marker else ""
    return marker, f"调出至仓库{target}{suffix}", f"从仓库{source}调入{suffix}"


def _positive_movement_quantity(value: Any) -> float:
    if isinstance(value, bool):
        raise ValueError("库存变动数量必须是有效正数")
    try:
        quantity = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("库存变动数量必须是有效正数") from exc
    if not math.isfinite(quantity) or quantity <= 0:
        raise ValueError("库存变动数量必须是有效正数")
    exponent = Decimal(str(quantity)).as_tuple().exponent
    if not isinstance(exponent, int) or exponent < -4:
        raise ValueError("库存变动数量必须是有效正数")
    return quantity


_DEFAULT_WAREHOUSE_ALIASES = {"default", "default_warehouse", "current_tenant_default", "默认仓库"}


def _positive_id(value: Any) -> int | None:
    if isinstance(value, bool) or value is None or not str(value).strip().isdigit():
        return None
    number = int(str(value).strip())
    return number if number > 0 else None


def _stock_out_warehouse_id(db: Any, warehouse_id: Any) -> tuple[int | None, str, str]:
    """整数仓库编号原样使用；符号/名称只在当前租户内唯一匹配时才解析（#2288）。"""
    numeric = _positive_id(warehouse_id)
    if numeric is not None:
        return numeric, "", ""
    text = str(warehouse_id or "").strip()
    query = db.query(_facade().Warehouse).filter(_facade().Warehouse.status == "active")
    if text.casefold() not in _DEFAULT_WAREHOUSE_ALIASES:
        query = query.filter(_facade().Warehouse.name == text)
    rows = query.limit(2).all() if text else []
    if len(rows) == 1:
        return int(rows[0].id), "", ""
    if not rows and text.casefold() in _DEFAULT_WAREHOUSE_ALIASES:
        return (
            None,
            "当前企业还没有可用仓库：请先在「库存管理」点击「初始化默认仓库」并为产品入库",
            "inventory_warehouse_missing",
        )
    return None, "无法确定出库仓库：请说明从哪个仓库出库", "invalid_warehouse_reference"


class InventoryMovementsMixin:
    if TYPE_CHECKING:

        def __getattr__(self, name: str) -> Any: ...

    def inventory_in(
        self,
        product_id: int | None,
        warehouse_id: int | None,
        quantity: float,
        batch_no: str | None = None,
        location_id: int | None = None,
        unit_price: float | None = None,
        reference_type: str | None = None,
        reference_id: int | None = None,
        operator: str | None = None,
        remark: str | None = None,
        model_number: str | None = None,
        warehouse_name: str | None = None,
        session: Session | None = None,
    ) -> dict[str, Any]:
        try:
            quantity = _positive_movement_quantity(quantity)
        except ValueError:
            return {"success": False, "message": "入库数量必须是有效正数"}
        facade = _facade()
        with (
            nullcontext(session) if session is not None else facade.get_db() as db,
            worker_write_guard(db),
        ):
            try:
                if product_id is None and model_number:
                    products = (
                        db.query(facade.Product)
                        .filter(facade.Product.model_number == model_number)
                        .limit(2)
                        .all()
                    )
                    if len(products) != 1:
                        return {
                            "success": False,
                            "message": "产品型号不存在或不唯一，请选择明确的产品",
                        }
                    product = products[0]
                else:
                    product = (
                        db.query(facade.Product).filter(facade.Product.id == product_id).first()
                    )
                if not product:
                    return {"success": False, "message": "产品不存在"}
                if model_number and product.model_number != model_number:
                    return {"success": False, "message": "产品编号与型号不符"}
                if warehouse_id is None and warehouse_name:
                    warehouses = (
                        db.query(facade.Warehouse)
                        .filter(facade.Warehouse.name == warehouse_name)
                        .limit(2)
                        .all()
                    )
                    if len(warehouses) != 1:
                        return {
                            "success": False,
                            "message": "仓库名称不存在或不唯一，请选择明确的仓库",
                        }
                    warehouse = warehouses[0]
                else:
                    warehouse = (
                        db.query(facade.Warehouse)
                        .filter(facade.Warehouse.id == warehouse_id)
                        .first()
                    )
                if warehouse is None or warehouse.status != "active":
                    return {"success": False, "message": "仓库不存在或未启用"}
                if warehouse_name and warehouse.name != warehouse_name:
                    return {"success": False, "message": "仓库编号与名称不符"}
                product_id, warehouse_id = product.id, warehouse.id
                if not _active_location(db, warehouse_id, location_id):
                    return {"success": False, "message": "入库库位不属于当前仓库或未启用"}
                rows = _physical_ledgers(db, product_id, warehouse_id, batch_no, location_id)
                if len(rows) > 1:
                    return {
                        "success": False,
                        "error_code": "inventory_identity_ambiguous",
                        "message": "物理库存台账重复，需先核对历史记录",
                    }
                ledger = rows[0] if rows else None
                now = datetime.now()
                before_quantity = Decimal(str(ledger.quantity)) if ledger else Decimal(0)
                if not _stock_values_fit(db, Decimal(str(quantity))):
                    return {
                        "success": False,
                        "error_code": "inventory_precision_loss",
                        "message": "数据库无法精确保存库存数量",
                    }
                if ledger:
                    if not _move_available(db, ledger, Decimal(str(quantity)), now):
                        return {
                            "success": False,
                            "error_code": "inventory_concurrent_change",
                            "message": "入库库存基线已变更或账实不一致，未重复记账",
                        }
                else:
                    ledger = facade.InventoryLedger(
                        product_id=product_id,
                        warehouse_id=warehouse_id,
                        location_id=location_id,
                        batch_no=batch_no,
                        quantity=quantity,
                        available_quantity=quantity,
                        reserved_quantity=0,
                        unit=product.unit or "个",
                        in_date=now.date(),
                        created_at=now,
                        updated_at=now,
                    )
                    db.add(ledger)
                db.flush()
                transaction = facade.InventoryTransaction(
                    ledger_id=ledger.id,
                    transaction_type="in",
                    product_id=product_id,
                    warehouse_id=warehouse_id,
                    location_id=location_id,
                    batch_no=batch_no,
                    quantity=quantity,
                    before_quantity=before_quantity,
                    after_quantity=Decimal(str(ledger.quantity)),
                    unit_price=unit_price,
                    total_amount=quantity * unit_price if unit_price else None,
                    reference_type=reference_type,
                    reference_id=reference_id,
                    transaction_date=now,
                    operator=operator,
                    remark=remark,
                    created_at=now,
                )
                db.add(transaction)
                if session is None:
                    db.commit()
                return {
                    "success": True,
                    "message": "入库成功",
                    "data": {
                        "ledger_id": ledger.id,
                        "quantity": quantity,
                        "total_quantity": float(ledger.quantity),
                    },
                }
            except RECOVERABLE_ERRORS as e:
                if session is None:
                    db.rollback()
                facade.logger.error("入库失败: %s", e)
                if session is not None:
                    return {
                        "success": False,
                        "error_code": "storage_error",
                        "message": "库存写入失败",
                    }
                return {"success": False, "message": str(e)}

    def inventory_out(
        self,
        product_id: int,
        warehouse_id: int,
        quantity: float,
        batch_no: str | None = None,
        location_id: int | None = None,
        reference_type: str | None = None,
        reference_id: int | None = None,
        operator: str | None = None,
        remark: str | None = None,
        session: Session | None = None,
        manufacturing_ledger_id: int | None = None,
    ) -> dict[str, Any]:
        try:
            quantity = _positive_movement_quantity(quantity)
        except ValueError:
            return {"success": False, "message": "出库数量必须是有效正数"}
        # MES serializes the entire order by a status CAS within its transaction.
        # A document can issue several physical lots of one material.
        split_issue = manufacturing_ledger_id is not None
        if split_issue and (
            session is None or reference_type != "manufacturing" or not reference_id
        ):
            return {"success": False, "message": "分批领料需要工单事务"}
        resolved_product_id = _positive_id(product_id)
        if resolved_product_id is None:
            return {
                "success": False,
                "error_code": "invalid_product_reference",
                "message": "出库产品编号无效：请先查询并确认要出库的具体产品",
            }
        with (
            nullcontext(session) if session is not None else _facade().get_db() as db,
            worker_write_guard(db),
        ):
            try:
                stock_model = _facade().InventoryTransaction
                resolved_warehouse_id, problem, error_code = _stock_out_warehouse_id(
                    db, warehouse_id
                )
                if resolved_warehouse_id is None:
                    return {"success": False, "error_code": error_code, "message": problem}
                if not split_issue and reference_type and reference_id not in (None, ""):
                    posted = _posted_stock_out(
                        db, stock_model, resolved_product_id, str(reference_type), reference_id
                    )
                    if posted is not None:
                        if (
                            Decimal(str(-posted.quantity)) != Decimal(str(quantity))
                            or posted.warehouse_id != resolved_warehouse_id
                            or posted.batch_no != batch_no
                            or posted.location_id != location_id
                        ):
                            return {
                                "success": False,
                                "error_code": "inventory_replay_conflict",
                                "message": "原出库单据身份已使用，数量或库存归属不一致",
                            }
                        return {
                            "success": True,
                            "message": "该业务单据已出库，未重复扣减",
                            "data": {
                                "already_posted": True,
                                "ledger_id": posted.ledger_id,
                                "quantity": quantity,
                            },
                        }
                # Check new writes only: a prior numeric document replay must not
                # be re-posted just because the warehouse was later disabled.
                # PostgreSQL locks the warehouse through commit; SQLite also
                # checks its status in the atomic stock UPDATE below.
                warehouse = _facade().Warehouse
                active_warehouse = (
                    db.query(warehouse)
                    .filter(warehouse.id == resolved_warehouse_id, warehouse.status == "active")
                    .with_for_update()
                    .first()
                )
                if active_warehouse is None:
                    return {
                        "success": False,
                        "error_code": "invalid_warehouse_reference",
                        "message": "出库仓库不存在或未启用",
                    }
                query = db.query(_facade().InventoryLedger).filter(
                    _facade().InventoryLedger.product_id == resolved_product_id,
                    _facade().InventoryLedger.warehouse_id == resolved_warehouse_id,
                    _facade().InventoryLedger.available_quantity >= quantity,
                )
                if split_issue:
                    query = query.filter(_facade().InventoryLedger.id == manufacturing_ledger_id)
                if batch_no:
                    query = query.filter(_facade().InventoryLedger.batch_no == batch_no)
                if location_id:
                    query = query.filter(_facade().InventoryLedger.location_id == location_id)
                rows = query.limit(2).all()
                if len(rows) > 1:
                    return {
                        "success": False,
                        "error_code": "inventory_identity_ambiguous",
                        "message": "多个批次或库位均可出库，请明确原库存归属",
                    }
                ledger = rows[0] if rows else None
                if not ledger:
                    return {
                        "success": False,
                        "error_code": "inventory_insufficient_stock",
                        "message": "库存不足或库存记录不存在",
                    }
                now = datetime.now()
                before_quantity = Decimal(str(ledger.quantity))
                if not _move_available(
                    db, ledger, -Decimal(str(quantity)), now, require_active_warehouse=True
                ):
                    return {
                        "success": False,
                        "error_code": "inventory_concurrent_change",
                        "message": "仓库状态或库存基线已变更、可用库存不足或账实不一致，未扣减",
                    }
                transaction = stock_model(
                    ledger_id=ledger.id,
                    transaction_type="out",
                    document_posting=not split_issue,
                    product_id=resolved_product_id,
                    warehouse_id=resolved_warehouse_id,
                    location_id=location_id,
                    batch_no=batch_no,
                    quantity=-quantity,
                    before_quantity=before_quantity,
                    after_quantity=Decimal(str(ledger.quantity)),
                    reference_type=reference_type,
                    reference_id=reference_id,
                    transaction_date=now,
                    operator=operator,
                    remark=remark,
                    created_at=now,
                )
                db.add(transaction)
                try:
                    if session is None:
                        db.commit()
                    else:
                        db.flush()
                except IntegrityError:
                    if session is not None:
                        raise  # The owner must roll back the entire business document.
                    db.rollback()
                    raced = _posted_stock_out(
                        db, stock_model, resolved_product_id, str(reference_type), reference_id
                    )
                    if raced is None:
                        raise
                    if (
                        Decimal(str(-raced.quantity)) != Decimal(str(quantity))
                        or raced.warehouse_id != resolved_warehouse_id
                        or raced.batch_no != batch_no
                        or raced.location_id != location_id
                    ):
                        return {
                            "success": False,
                            "error_code": "inventory_replay_conflict",
                            "message": "并发出库身份冲突，原请求的参数不一致",
                        }
                    return {
                        "success": True,
                        "message": "该业务单据已出库，未重复扣减",
                        "data": {
                            "already_posted": True,
                            "ledger_id": raced.ledger_id,
                            "quantity": quantity,
                        },
                    }
                return {
                    "success": True,
                    "message": "出库成功",
                    "data": {
                        "ledger_id": ledger.id,
                        "quantity": quantity,
                        "remaining_quantity": float(ledger.quantity),
                    },
                }
            except RECOVERABLE_ERRORS as e:
                if session is None:
                    db.rollback()
                _facade().logger.error("出库失败: %s", e)
                if session is not None:
                    return {
                        "success": False,
                        "error_code": "storage_error",
                        "message": "库存写入失败",
                    }
                return {"success": False, "message": str(e)}

    def inventory_transfer(
        self,
        product_id: int,
        from_warehouse_id: int,
        to_warehouse_id: int,
        quantity: float,
        from_location_id: int | None = None,
        to_location_id: int | None = None,
        batch_no: str | None = None,
        operator: str | None = None,
        remark: str | None = None,
        *,
        execution_key: str | None = None,
    ) -> dict[str, Any]:
        try:
            quantity = _positive_movement_quantity(quantity)
        except ValueError:
            return {"success": False, "message": "调拨数量必须是有效正数"}
        if from_warehouse_id == to_warehouse_id:
            return {"success": False, "message": "调拨的源仓库和目标仓库不能相同"}
        facade = _facade()
        with facade.get_db() as db, worker_write_guard(db):
            try:
                warehouses = (
                    db.query(facade.Warehouse)
                    .filter(
                        facade.Warehouse.id.in_((from_warehouse_id, to_warehouse_id)),
                        facade.Warehouse.status == "active",
                    )
                    .all()
                )
                if {w.id for w in warehouses} != {from_warehouse_id, to_warehouse_id}:
                    return {"success": False, "message": "调拨仓库不存在或未启用"}
                if not _active_location(db, to_warehouse_id, to_location_id):
                    return {"success": False, "message": "目标库位不属于目标仓库或未启用"}
                source = db.query(facade.InventoryLedger).filter(
                    facade.InventoryLedger.product_id == product_id,
                    facade.InventoryLedger.warehouse_id == from_warehouse_id,
                    facade.InventoryLedger.available_quantity >= quantity,
                )
                if batch_no is not None:
                    source = source.filter(facade.InventoryLedger.batch_no == batch_no)
                if from_location_id is not None:
                    source = source.filter(facade.InventoryLedger.location_id == from_location_id)
                source_rows = source.limit(2).all()
                if len(source_rows) > 1:
                    return {
                        "success": False,
                        "error_code": "inventory_identity_ambiguous",
                        "message": "调拨来源存在多个批次或库位，请明确选择",
                    }
                from_ledger = source_rows[0] if source_rows else None
                if not from_ledger:
                    return {"success": False, "message": "源仓库库存不足"}
                now = datetime.now()
                source_before = Decimal(str(from_ledger.quantity))
                if not _move_available(db, from_ledger, -Decimal(str(quantity)), now):
                    return {
                        "success": False,
                        "error_code": "inventory_concurrent_change",
                        "message": "源仓库存已被并发修改或账实不一致，未调拨",
                    }
                target_rows = _physical_ledgers(
                    db, product_id, to_warehouse_id, from_ledger.batch_no, to_location_id
                )
                if len(target_rows) > 1:
                    db.rollback()
                    return {
                        "success": False,
                        "error_code": "inventory_identity_ambiguous",
                        "message": "目标物理库存重复，原调出已回滚",
                    }
                to_ledger = target_rows[0] if target_rows else None
                target_before = Decimal(str(to_ledger.quantity)) if to_ledger else Decimal(0)
                if to_ledger:
                    if not _move_available(db, to_ledger, Decimal(str(quantity)), now):
                        db.rollback()
                        return {
                            "success": False,
                            "error_code": "inventory_concurrent_change",
                            "message": "目标仓库存已被并发修改或账实不一致，原调出已回滚",
                        }
                else:
                    to_ledger = facade.InventoryLedger(
                        product_id=product_id,
                        warehouse_id=to_warehouse_id,
                        location_id=to_location_id,
                        batch_no=from_ledger.batch_no,
                        quantity=quantity,
                        available_quantity=quantity,
                        reserved_quantity=0,
                        unit=from_ledger.unit,
                        in_date=now.date(),
                        created_at=now,
                        updated_at=now,
                    )
                    db.add(to_ledger)
                db.flush()
                _, out_note, in_note = transfer_notes(
                    from_warehouse_id, to_warehouse_id, execution_key, remark
                )
                moves = [
                    facade.InventoryTransaction(
                        ledger_id=row.id,
                        transaction_type=kind,
                        product_id=product_id,
                        warehouse_id=row.warehouse_id,
                        location_id=row.location_id,
                        batch_no=row.batch_no,
                        quantity=delta,
                        before_quantity=before,
                        after_quantity=row.quantity,
                        reference_type="transfer",
                        transaction_date=now,
                        operator=operator,
                        remark=note,
                        created_at=now,
                    )
                    for row, kind, delta, before, note in (
                        (from_ledger, "transfer_out", -quantity, source_before, out_note),
                        (to_ledger, "transfer_in", quantity, target_before, in_note),
                    )
                ]
                db.add_all(moves)
                db.flush()
                data = {
                    "from_ledger_id": from_ledger.id,
                    "to_ledger_id": to_ledger.id,
                    "from_movement_id": moves[0].id,
                    "to_movement_id": moves[1].id,
                    "from_before": str(source_before),
                    "to_before": str(target_before),
                    "batch_no": from_ledger.batch_no,
                    "from_location_id": from_ledger.location_id,
                    "quantity": quantity,
                }
                db.commit()
                return {"success": True, "message": "调拨成功", "data": data}
            except RECOVERABLE_ERRORS as e:
                db.rollback()
                facade.logger.error("调拨失败: %s", e)
                return {"success": False, "message": str(e)}
