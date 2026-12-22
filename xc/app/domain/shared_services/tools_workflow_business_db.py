"""业务数据库域工作流路由：business_db / dataset_rag / memory_v2。"""

from __future__ import annotations

from app.domain.context.current_request import owned_tenant_id, tenant_id_for_write
from app.domain.shared_services.tools_workflow_common import (
    _DEFAULT_PREPARE_BUSINESS_DB_WRITE_TARGET,
    _business_db_payload_contains_key,
    _business_db_update_fields,
    _normalize_business_db_entity,
    prepare_business_db_write_target,
)
from app.utils.json_safe import json_safe
from app.utils.operational_errors import RECOVERABLE_ERRORS

BUSINESS_READ_ID_LIMIT = 100
# Only selectors consumed by the actual read ports may reach a default list.
CUSTOMER_READ_FIELDS = {"keyword", "name", "unit_name", "customer_name", "id", "customer_id", "customer_names"}
BUSINESS_READ_FIELDS = {
    "customers": (CUSTOMER_READ_FIELDS - {"customer_names"}) | {"query"},
    "products": {"keyword", "query", "unit", "measure_unit", "unit_name", "model_number", "product_code", "product_name", "name"},
    "materials": {"keyword", "query", "search", "category", "page", "per_page"},
    "shipment_records": {"unit", "unit_name"},
}


def supported_read_fields(tool: str, entity: str, params: dict) -> bool:
    fields = params.keys() - {"_runtime_context"}
    if tool == "business_db":
        allowed = BUSINESS_READ_FIELDS.get(entity, set()) | {"entity", "id", "ids"}
        array = "ids"
    else:
        allowed, array = CUSTOMER_READ_FIELDS, "customer_names"
    return fields <= allowed and all(
        not isinstance(params[key], (list, dict)) for key in fields - {array}
    )


def business_read_ids(params: dict) -> list[int]:
    """A batch names one entity and exact distinct IDs, with no secondary selector."""
    ids = params.get("ids", [params.get("id")])
    if (
        ("ids" in params and params.keys() != {"entity", "ids"})
        or not isinstance(ids, list)
        or not 1 <= len(ids) <= BUSINESS_READ_ID_LIMIT
        or any(type(i) is not int or not 0 < i < 2**63 for i in ids)
        or len(set(ids)) != len(ids)
    ):
        return []
    return ids


def unique_active_customer_name(table):
    from sqlalchemy import select

    peer = table.alias()
    conflict = select(peer.c.id).where(
        peer.c.tenant_id == table.c.tenant_id, peer.c.unit_name == table.c.unit_name,
        peer.c.id != table.c.id, peer.c.is_active.is_(True),
    ).correlate(table).exists()
    return table.c.is_active.is_(True) & ~conflict


def _facade():
    """跨域路由经组合根晚绑定：测试 patch facade 属性与运行时装饰同样生效。"""
    from app.services import tools_workflow_registered as facade

    return facade


def _registered_router_business_db(
    action: str, params: dict, runtime_context: dict, profile: str, user_message: str
) -> dict:
    entity = _normalize_business_db_entity(params.get("entity"), user_message)
    if not entity:
        return {
            "success": False,
            "message": "缺少或不支持的 entity；允许 customers/products/materials/shipment_records。",
            "allowed_entities": ["customers", "products", "materials", "shipment_records"],
        }
    if any(k in params for k in ("sql", "raw_sql", "query_sql")):
        return {
            "success": False,
            "message": "business_db 不接受任意 SQL，请使用 entity/operation/payload。",
        }
    if action in ("read", "query", "list"):
        if not supported_read_fields("business_db", entity, params):
            return {"success": False, "message": "批量读取请用 ids，批量客户全名请用 customers.query"}
        if "id" in params or "ids" in params:
            from app.application.agent_orchestrator.tool_permission import actor_tool_denial
            from app.application.business_db_write_verification import _model_config
            from app.db.session import get_db

            ids = business_read_ids(params)
            if not ids or ("ids" in params and params["entity"] != entity):
                return {"success": False, "data": [], "message": "请单独指定 id 或不重复的正整数 ids"}
            if "ids" in params:
                tenant = owned_tenant_id()
                if (
                    tenant is None
                    or str(tenant) != str(runtime_context.get("tenant_id"))
                    or not isinstance(runtime_context.get("_actor_authorization"), dict)
                ):
                    return {"success": False, "error_code": "tool_identity_required"}
                if denied := actor_tool_denial("business_db", "read", runtime_context, params):
                    return denied
            else:
                tenant = tenant_id_for_write()
            model, _, _ = _model_config(entity)
            result = {"success": True}
            with get_db() as db:
                rows = db.query(model).filter(model.tenant_id == tenant, model.id.in_(ids))
                if entity == "customers" and "ids" in params:
                    hits = rows.add_columns(unique_active_customer_name(model.__table__)).all()
                    result["unique_active_names"] = len(hits) == len(ids) and all(ok for _, ok in hits)
                    rows = [row for row, _ in hits]
                indexed = {
                    row.id: {c.name: getattr(row, c.name) for c in model.__table__.columns}
                    for row in rows
                }
            return {**result, "data": json_safe([indexed[i] for i in ids if i in indexed])}
        read_params = dict(params)
        read_params.setdefault("keyword", params.get("keyword") or params.get("query") or "")
        router = getattr(_facade(), f"_registered_router_{entity}")
        if entity == "customers":
            read_params.pop("entity", None)
            read_params.pop("query", None)
        if entity == "products":
            profile = "admin"
        return router("query", read_params, runtime_context, profile, user_message)
    if action != "write":
        return {"success": False, "message": f"未注册的 business_db 动作: {action}"}
    operation = str(params.get("operation") or params.get("op") or "create").strip().lower()
    payload = params.get("payload")
    if not isinstance(payload, dict):
        return {"success": False, "message": "business_db.write 需要 dict payload。"}
    if _business_db_payload_contains_key(payload, {"sql", "raw_sql", "query_sql"}):
        return {
            "success": False,
            "message": "business_db 不接受任意 SQL，请使用 entity/operation/payload。",
        }
    if _business_db_payload_contains_key(payload, {"tenant_id"}):
        return {"success": False, "message": "tenant_id 只能来自当前登录会话，拒绝跨租户目标。"}
    try:
        tenant_id_for_write()
    except RECOVERABLE_ERRORS as exc:
        return {"success": False, "message": f"缺少有效租户上下文，拒绝写入：{exc}"}
    # Preserve both historical patch seams: direct callers patch this extracted
    # function's globals, while integration callers patch the public facade.
    # Compare against the module-load-time default so a globals patch cannot
    # skew the facade-override detection.
    facade_prepare = getattr(_facade(), "prepare_business_db_write_target", None)
    if (
        facade_prepare is not None
        and facade_prepare is not _DEFAULT_PREPARE_BUSINESS_DB_WRITE_TARGET
    ):
        prepare_target = facade_prepare
    else:
        prepare_target = globals().get(
            "prepare_business_db_write_target", prepare_business_db_write_target
        )
    prepared = prepare_target(entity, operation, payload)
    if not prepared.get("success"):
        return dict(prepared)
    payload = dict(prepared.get("payload") or {})

    def verified(result: dict) -> dict:
        from app.application.business_db_write_verification import verify_business_db_write

        return verify_business_db_write(
            entity=entity,
            operation=operation,
            payload=payload,
            result=result,
        )

    if entity == "customers":
        if operation in ("create", "ensure_exists", "upsert"):
            return verified(
                _facade()._registered_router_customers(
                    operation, payload, runtime_context, profile, user_message
                )
            )
        if operation == "update":
            fields = _business_db_update_fields(payload)
            if not fields:
                return {"success": False, "message": "customers.update 缺少 changes/fields。"}
            return verified(
                _facade()._registered_router_customers(
                    "update",
                    {"id": payload["id"], **fields},
                    runtime_context,
                    profile,
                    user_message,
                )
            )
        if operation == "delete":
            return verified(
                _facade()._registered_router_customers(
                    "delete",
                    {"id": payload["id"], "force": False},
                    runtime_context,
                    profile,
                    user_message,
                )
            )
        return {
            "success": False,
            "message": "customers 支持 create/ensure_exists/upsert/update/delete。",
        }
    if entity == "products":
        if operation == "create":
            return verified(
                _facade()._registered_router_products(
                    "create", payload, runtime_context, profile, user_message
                )
            )
        if operation == "update":
            fields = _business_db_update_fields(payload)
            if not fields:
                return {"success": False, "message": "products.update 缺少 changes/fields。"}
            return verified(
                _facade()._registered_router_products(
                    "update",
                    {"id": payload["id"], **fields},
                    runtime_context,
                    profile,
                    user_message,
                )
            )
        if operation == "delete":
            return verified(
                _facade()._registered_router_products(
                    "delete", {"id": payload["id"]}, runtime_context, profile, user_message
                )
            )
        return {"success": False, "message": "products 支持 create/update/delete；查询请用 read。"}
    if entity == "materials":
        if operation == "create":
            return verified(
                _facade()._registered_router_materials(
                    "create", payload, runtime_context, profile, user_message
                )
            )
        if operation == "update":
            fields = _business_db_update_fields(payload)
            if not fields:
                return {"success": False, "message": "materials.update 缺少 changes/fields。"}
            return verified(
                _facade()._registered_router_materials(
                    "update",
                    {"id": payload["id"], **fields},
                    runtime_context,
                    profile,
                    user_message,
                )
            )
        if operation == "delete":
            result = _facade()._registered_router_materials(
                "delete", {"id": payload["id"]}, runtime_context, profile, user_message
            )
            if result.get("success"):
                from app.db.models.material import Material
                from app.db.session import get_db

                with get_db() as db:
                    deleted = (
                        db.query(Material)
                        .filter(
                            Material.id == int(payload["id"]),
                            Material.tenant_id == tenant_id_for_write(),
                        )
                        .delete(synchronize_session=False)
                    )
                if deleted != 1:
                    return {
                        "success": False,
                        "message": "原材料软删除后物理清理未命中唯一租户记录。",
                    }
            return verified(result)
        return {"success": False, "message": "materials 支持 create/update/delete。"}
    if entity == "shipment_records":
        if operation == "create":
            return verified(
                _facade()._registered_router_shipment_records(
                    "create", payload, runtime_context, profile, user_message
                )
            )
        if operation == "update":
            fields = _business_db_update_fields(payload)
            if not fields:
                return {
                    "success": False,
                    "message": "shipment_records.update 缺少 changes/fields。",
                }
            return verified(
                _facade()._registered_router_shipment_records(
                    "update",
                    {"id": payload["id"], **fields},
                    runtime_context,
                    profile,
                    user_message,
                )
            )
        if operation == "delete":
            return verified(
                _facade()._registered_router_shipment_records(
                    "delete", {"id": payload["id"]}, runtime_context, profile, user_message
                )
            )
        return {"success": False, "message": "shipment_records 支持 create/update/delete。"}
    return {"success": False, "message": f"不支持的 entity: {entity}"}
