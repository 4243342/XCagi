import logging
from contextlib import closing
from typing import TYPE_CHECKING, Any

from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from app.application.customer_creation_receipt import record_customer_creation
from app.infrastructure.tenant_scope import (
    apply_tenant_filter,
    current_tenant_id,
    owned_tenant_id,
)
from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)


def _scoped_units(query: Any, model: Any) -> Any:
    """Tenant-scoped when a server tenant is active; legacy callers stay unchanged."""
    if current_tenant_id() is None and owned_tenant_id() is None:
        return query
    return apply_tenant_filter(query, model)


def _explicit_version(data: dict[str, Any]) -> tuple[int | None, bool]:
    """Return (version, invalid). Missing key means the caller did not opt in."""
    if "expected_version" not in data:
        return None, False
    raw = data.get("expected_version")
    if isinstance(raw, bool):
        return None, True
    if isinstance(raw, int):
        return raw, False
    if isinstance(raw, str) and raw.strip().lstrip("-").isdigit():
        return int(raw.strip()), False
    return None, True


def _versioned_update(
    session: Any, model: Any, customer_id: int, data: dict[str, Any], expected: int
) -> int:
    """Atomic compare-and-set. Returns the number of rows the database changed."""
    from sqlalchemy import text
    from sqlalchemy import update as sql_update

    values: dict[str, Any] = {"version": model.version + 1}
    if "customer_name" in data:
        values["unit_name"] = data["customer_name"]
    if "contact_person" in data:
        values["contact_person"] = data["contact_person"]
    if "contact_phone" in data:
        values["contact_phone"] = data["contact_phone"]
    if "contact_address" in data:
        values["address"] = data["contact_address"]
    conditions = [model.id == customer_id, model.version == expected]
    tenant_id = current_tenant_id()
    if tenant_id is not None:
        conditions.append(model.tenant_id == tenant_id)
    statement = (
        sql_update(model)
        .where(*conditions)
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    result = session.execute(statement)
    matched = result.rowcount
    if matched is None or matched < 0:
        bind = session.get_bind()
        if bind is not None and bind.dialect.name == "sqlite":
            matched = int(session.execute(text("SELECT changes()")).scalar_one())
        else:
            matched = 0
    return int(matched)


class CustomerCrudMixin:
    if TYPE_CHECKING:

        def _get_session(self) -> Any: ...

    def get_all(
        self, keyword: str | None = None, page: int = 1, per_page: int = 20
    ) -> dict[str, Any]:
        """获取所有购买单位（分页）；拒绝无界或非法分页参数。"""
        if type(page) is not int or type(per_page) is not int or page < 1 or not 1 <= per_page <= 100:
            return {
                "success": False,
                "error_code": "invalid_pagination",
                "message": "分页参数无效：page 必须为正整数，per_page 必须为 1～100",
                "data": [],
                "total": 0,
            }
        try:
            with closing(self._get_session()) as session:
                from app.db.models.purchase_unit import PurchaseUnit as Unit

                query = _scoped_units(session.query(Unit).filter(Unit.is_active == True), Unit)
                if keyword:
                    query = query.filter(Unit.unit_name.like(f"%{keyword}%"))
                total = query.count()
                ordered = query.order_by(Unit.unit_name, Unit.id)
                units = ordered.offset((page - 1) * per_page).limit(per_page).all()
                return {
                    "success": True,
                    "data": [Unit.to_dict(unit) for unit in units],
                    "total": total,
                    "page": page,
                    "per_page": per_page,
                }
        except RECOVERABLE_ERRORS:
            logger.exception("获取客户列表失败")
            return {"success": False, "message": "获取客户列表失败", "data": [], "total": 0}

    def query_exact_names(self, params: dict[str, Any]) -> dict[str, Any]:
        """Resolve one bounded list in the current authorized customer store."""
        from app.db.models.purchase_unit import PurchaseUnit as Unit

        names = params.get("customer_names")
        tenant = current_tenant_id()
        if (
            set(params) - {"customer_names", "_runtime_context"}
            or not isinstance(names, list)
            or not 1 <= len(names) <= 100
            or any(not isinstance(n, str) or not n.strip() or len(n) > 255 or "\0" in n for n in names)
            or len(set(names)) != len(names)
        ):
            return {"success": False, "error_code": "invalid_customer_names", "data": []}
        if type(tenant) is not int or tenant <= 0:
            return {"success": False, "error_code": "tool_scope_unavailable", "data": []}
        with closing(self._get_session()) as db:
            rows = db.query(Unit).filter(
                Unit.tenant_id == tenant, Unit.is_active.is_(True), Unit.unit_name.in_(names)
            )
            # Legacy stores may lack tenant/name uniqueness. One extra row proves a conflict.
            by_name: dict[str, dict[str, Any] | None] = dict.fromkeys(names)
            for row in rows.limit(len(names) + 1):
                name = row.unit_name
                if name not in by_name or by_name[name] is not None:
                    label = f"名单第 {names.index(name) + 1} 项" if name in by_name else "名单"
                    return {
                        "success": False,
                        "error_code": "ambiguous_customer_name",
                        "message": f"{label}无法唯一匹配有效档案，请按客户 ID 分别核对",
                        "data": [],
                    }
                by_name[name] = row.to_dict()
        return {
            "success": True,
            "data": [item for item in by_name.values() if item is not None],
            "missing_names": [name for name in names if by_name[name] is None],
        }

    def get_by_id(self, customer_id: int) -> dict[str, Any]:
        """根据 ID 获取单个购买单位"""
        try:
            with closing(self._get_session()) as session:
                from app.db.models.purchase_unit import PurchaseUnit as Unit

                query = apply_tenant_filter(session.query(Unit), Unit)
                unit = query.filter(Unit.id == customer_id).first()
                if not unit:
                    return {"success": False, "message": "客户不存在", "data": None}
                return {"success": True, "data": Unit.to_dict(unit)}
        except RECOVERABLE_ERRORS:
            logger.exception("获取客户失败")
            return {"success": False, "message": "获取客户失败", "data": None}

    def create(self, data: dict[str, Any]) -> dict[str, Any]:
        """创建购买单位"""
        commit_attempted = False
        payload: dict[str, Any] = {}
        try:
            session = self._get_session()
            try:
                from app.db.models.purchase_unit import PurchaseUnit as PurchaseUnitModel

                customer_name = data.get("customer_name")
                if not customer_name:
                    return {"success": False, "message": "客户名称不能为空"}

                existing = (
                    _scoped_units(session.query(PurchaseUnitModel), PurchaseUnitModel)
                    .filter(PurchaseUnitModel.unit_name == customer_name)
                    .first()
                )

                if existing:
                    return {
                        "success": False,
                        "message": "客户名称已存在",
                        "error_code": "customer_name_exists",
                    }

                stamped = owned_tenant_id()
                if stamped is None:
                    stamped = current_tenant_id()
                unit = PurchaseUnitModel(
                    unit_name=customer_name,
                    contact_person=data.get("contact_person", ""),
                    contact_phone=data.get("contact_phone", ""),
                    address=data.get("contact_address", ""),
                    tenant_id=stamped,
                    is_active=True,
                )

                session.add(unit)
                try:
                    session.flush()
                except IntegrityError:
                    session.rollback()
                    return {
                        "success": False,
                        "message": "客户名称已存在",
                        "error_code": "customer_name_exists",
                    }
                record_customer_creation(session, unit)
                payload = PurchaseUnitModel.to_dict(unit)
                commit_attempted = True
                session.commit()

                try:
                    from app.neuro_bus.application_neuro_bridge import (
                        neuro_notify_customer_changed,
                    )

                    neuro_notify_customer_changed(
                        "created", customer_id=payload["id"], customer_name=payload["customer_name"]
                    )
                except RECOVERABLE_ERRORS:
                    logger.debug("neuro_notify_customer_changed skipped", exc_info=True)

                return {
                    "success": True,
                    "message": "客户创建成功",
                    "data": payload,
                }
            finally:
                session.close()

        except RECOVERABLE_ERRORS:
            logger.exception("创建客户失败")
            if commit_attempted:
                return {
                    "success": False,
                    "outcome": "unknown",
                    "retryable": False,
                    "reconciliation_required": True,
                    "error_code": "customer_commit_unknown",
                    "message": "客户创建结果待核验，请勿重复提交",
                    "data": payload,
                }
            return {"success": False, "message": "创建客户失败"}

    def update(self, customer_id: int, data: dict[str, Any]) -> dict[str, Any]:
        """更新购买单位；提交状态未知时禁止调用方自动重放。"""
        commit_attempted = False
        try:
            session = self._get_session()
            try:
                from app.db.models.purchase_unit import PurchaseUnit as PurchaseUnitModel

                unit = (
                    _scoped_units(session.query(PurchaseUnitModel), PurchaseUnitModel)
                    .filter(PurchaseUnitModel.id == customer_id)
                    .first()
                )

                if not unit:
                    return {"success": False, "message": "客户不存在"}

                old_name, unit_tenant = unit.unit_name, unit.tenant_id
                new_name = data.get("customer_name", old_name)

                def rename_children() -> None:
                    if not new_name or new_name == old_name:
                        return
                    from sqlalchemy import inspect, or_

                    from app.db.models.product import Product
                    from app.db.models.shipment import ShipmentRecord

                    inspector = inspect(session.connection())
                    if inspector.has_table(Product.__tablename__):
                        session.query(Product).filter(
                            Product.tenant_id == unit_tenant, Product.unit == old_name
                        ).update({Product.unit: new_name}, synchronize_session=False)
                    if inspector.has_table(ShipmentRecord.__tablename__):
                        session.query(ShipmentRecord).filter(
                            ShipmentRecord.tenant_id == unit_tenant,
                            ShipmentRecord.purchase_unit == old_name,
                            or_(
                                ShipmentRecord.unit_id == customer_id,
                                ShipmentRecord.unit_id.is_(None),
                            ),
                        ).update(
                            {ShipmentRecord.purchase_unit: new_name}, synchronize_session=False
                        )

                expected_version, version_invalid = _explicit_version(data)
                if version_invalid:
                    return {
                        "success": False,
                        "error_code": "version_conflict",
                        "message": "客户版本不正确，本次修改没有写入",
                    }

                if "customer_name" in data:
                    existing = (
                        _scoped_units(session.query(PurchaseUnitModel), PurchaseUnitModel)
                        .filter(
                            PurchaseUnitModel.unit_name == data["customer_name"],
                            PurchaseUnitModel.id != customer_id,
                        )
                        .first()
                    )
                    if existing:
                        return {"success": False, "message": "客户名称已存在"}

                if expected_version is not None:
                    session.expunge(unit)
                    matched = _versioned_update(
                        session, PurchaseUnitModel, customer_id, data, expected_version
                    )
                    if matched != 1:
                        session.rollback()
                        return {
                            "success": False,
                            "error_code": "version_conflict",
                            "message": "客户版本已变化，本次修改没有写入",
                        }
                    rename_children()
                    commit_attempted = True
                    session.commit()
                    unit = (
                        _scoped_units(session.query(PurchaseUnitModel), PurchaseUnitModel)
                        .filter(PurchaseUnitModel.id == customer_id)
                        .first()
                    )
                else:
                    if "customer_name" in data:
                        unit.unit_name = data["customer_name"]
                    if "contact_person" in data:
                        unit.contact_person = data["contact_person"]
                    if "contact_phone" in data:
                        unit.contact_phone = data["contact_phone"]
                    if "contact_address" in data:
                        unit.address = data["contact_address"]
                    current_version = getattr(unit, "version", None)
                    if isinstance(current_version, int) and not isinstance(current_version, bool):
                        unit.version = current_version + 1
                    rename_children()
                    commit_attempted = True
                    session.commit()
                    session.refresh(unit)

                try:
                    from app.neuro_bus.application_neuro_bridge import (
                        neuro_notify_customer_changed,
                    )

                    neuro_notify_customer_changed(
                        "updated", customer_id=unit.id, customer_name=unit.unit_name
                    )
                except RECOVERABLE_ERRORS:
                    logger.debug("neuro_notify_customer_changed skipped", exc_info=True)

                saved = {
                    "id": unit.id,
                    "customer_name": unit.unit_name,
                    "contact_person": unit.contact_person or "",
                    "contact_phone": unit.contact_phone or "",
                    "contact_address": unit.address or "",
                    "created_at": unit.created_at.isoformat() if unit.created_at else None,
                    "updated_at": unit.updated_at.isoformat() if unit.updated_at else None,
                }
                saved_version = getattr(unit, "version", None)
                if isinstance(saved_version, int) and not isinstance(saved_version, bool):
                    saved["version"] = saved_version
                return {"success": True, "message": "客户更新成功", "data": saved}
            finally:
                session.close()

        except (SQLAlchemyError, OSError):
            logger.exception("更新客户失败")
            if commit_attempted:
                return {
                    "success": False,
                    "outcome": "unknown",
                    "retryable": False,
                    "reconciliation_required": True,
                    "error_code": "customer_update_commit_unknown",
                    "message": "客户更新结果待核验，请勿重复提交",
                }
            return {"success": False, "message": "更新客户失败"}

    def _check_shipment_associations(self, unit_name: str) -> dict[str, Any]:
        """查询发货关联；失败时返回未知状态。"""
        try:
            from app.db.models.shipment import ShipmentRecord
            from app.db.session import get_db

            with get_db() as db:
                records = (
                    db.query(ShipmentRecord)
                    .filter(ShipmentRecord.purchase_unit == unit_name)
                    .order_by(ShipmentRecord.created_at.desc())
                    .limit(3)
                    .all()
                )

                total_count = (
                    db.query(ShipmentRecord)
                    .filter(ShipmentRecord.purchase_unit == unit_name)
                    .count()
                )

                sample_records = []
                for r in records:
                    sample_records.append(
                        {
                            "id": r.id,
                            "product_name": r.product_name,
                            "quantity_kg": r.quantity_kg,
                            "created_at": r.created_at.isoformat() if r.created_at else None,
                        }
                    )

                return {
                    "has_associations": total_count > 0,
                    "shipment_count": total_count,
                    "sample_records": sample_records,
                }
        except RECOVERABLE_ERRORS:
            logger.warning("检查发货记录关联失败", exc_info=True)
            return {
                "has_associations": None,
                "shipment_count": 0,
                "sample_records": [],
                "message": "关联发货记录检查失败",
            }

    def delete(
        self, customer_id: int, force: bool = False, *, runtime_context=None
    ) -> dict[str, Any]:
        """删除客户；force 级联删除关联产品/发货，必须提供可信跨域授权。"""
        return self.batch_delete([customer_id], force=force, runtime_context=runtime_context)

    def batch_delete(
        self, ids: list[int], force: bool = False, *, runtime_context=None
    ) -> dict[str, Any]:
        """全量校验后原子删除；force 不是跳过校验，而是授权的级联删除。"""
        from app.application.customer_deletion import delete_customers
        from app.infrastructure.auth.agent_mod_scope import AgentModAuthorizationError

        session = None
        try:
            session = self._get_session()
            return delete_customers(session, ids, force=force, runtime_context=runtime_context)
        except (PermissionError, AgentModAuthorizationError):
            if session is not None:
                session.rollback()
            return {
                "success": False,
                "error_code": "cascade_permission_denied",
                "message": "级联删除需要有效登录及产品、发货编辑权限，未删除任何数据",
                "deleted_count": 0,
            }
        except RECOVERABLE_ERRORS:
            if session is not None:
                session.rollback()
            logger.exception("删除客户失败")
            return {"success": False, "message": "删除客户失败", "deleted_count": 0}
        finally:
            if session is not None:
                session.close()
