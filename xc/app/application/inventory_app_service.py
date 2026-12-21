"""库存 HTTP 应用服务 — 委托 InventoryService facade（读路径）；写路径可逐步切 v2 事件驱动。"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy.exc import TimeoutError as SQLAlchemyTimeoutError

from app.application.facades.inventory_facade import InventoryService
from app.utils.operational_errors import RECOVERABLE_ERRORS


class InventoryAppService:
    def __init__(self) -> None:
        self._facade = InventoryService()

    def review_committed_replenishment(self, params: dict, runtime_context: dict) -> dict:
        from app.application.agent_orchestrator.tool_permission import actor_tool_denial
        from app.db.session import get_db
        from app.domain.shared_services.replenishment_service import suggest_replenishment
        from app.infrastructure.auth.agent_mod_scope import (
            AgentModAuthorizationError,
            _bound_actor,
            agent_mod_execution_scope,
        )
        from app.infrastructure.auth.enterprise_scope import SourceScope
        from app.infrastructure.enterprise_cognition_events import verified_inventory_source
        from app.infrastructure.tenant_scope import owned_tenant_scope

        if type(params["source_event_log_id"]) is not int or set(params) != {
            "source_event_log_id"
        }:
            return {"success": False, "error_code": "invalid_inventory_source_request"}
        try:
            if "_inventory_review_duty" in runtime_context:
                from app.application.employee_runtime.inventory_review import check_queued_duty

                check_queued_duty(runtime_context, params["source_event_log_id"])
            actor = _bound_actor(runtime_context)
            if not actor.tenant_id or str(actor.tenant_id) != str(
                runtime_context.get("tenant_id")
            ):
                raise PermissionError("inventory_source_requires_owned_tenant")
            for read_action in ("query_transactions", "replenishment_suggest"):
                authorization = dict(runtime_context)
                if read_action == "query_transactions":
                    authorization.pop("_inventory_review_duty", None)
                denial = actor_tool_denial("inventory", read_action, authorization, resolved_actor=actor)
                if denial:
                    return denial
            mod_id = (runtime_context.get("_mod_authorization") or {}).get("mod_id", "")
            with agent_mod_execution_scope(runtime_context.get("_mod_authorization")):
                SourceScope(actor.tenant_id, str(actor.id), mod_id).validate()
                with owned_tenant_scope(actor.tenant_id), get_db() as db:
                    receipt_id = params["source_event_log_id"]
                    movement = verified_inventory_source(db, receipt_id)
                    if movement is None:
                        return {"success": False, "error_code": "inventory_source_unavailable"}
                    result = suggest_replenishment(product_id=movement["product_id"], session=db)
                    result["source"] = {"event_log_id": receipt_id, "transaction_id": movement["id"]}
                    return result
        except (PermissionError, AgentModAuthorizationError):
            return {"success": False, "error_code": "inventory_source_access_denied"}

    def get_inventory(self, **kwargs: Any) -> dict:
        return self._facade.get_inventory(**kwargs)

    def export_inventory(self, *, output_format: str = "xlsx", **filters: Any) -> dict:
        from app.domain.app_pure.inventory_export import (
            render_inventory_csv,
            render_inventory_workbook,
        )

        renderer = {"xlsx": render_inventory_workbook, "csv": render_inventory_csv}[output_format]

        result = self._facade.get_inventory_export(**filters)
        if not result.get("success"):
            return result
        return {
            "success": True,
            "total": result["total"],
            "content": renderer(result["data"]),
        }

    def get_inventory_summary(self, warehouse_id: int | None = None) -> dict:
        return self._facade.get_inventory_summary(warehouse_id=warehouse_id)

    def get_inventory_transactions(self, **kwargs: Any) -> dict:
        return self._facade.get_inventory_transactions(**kwargs)

    def get_inventory_alert(self) -> dict:
        return self._facade.get_inventory_alert()

    def get_combined_alert(self, threshold: float | None = None) -> dict:
        try:
            inventory = self.get_inventory_alert()
        except (SQLAlchemyTimeoutError, *RECOVERABLE_ERRORS):
            inventory = {}
        try:
            from app.application import get_material_application_service

            materials = get_material_application_service().get_low_stock_materials(threshold=threshold)
        except (SQLAlchemyTimeoutError, *RECOVERABLE_ERRORS):
            materials = {}

        alerts: dict[str, list] = {}
        unavailable = []
        for name, result in (("inventory_alerts", inventory), ("material_low_stock", materials)):
            if isinstance(result, dict) and result.get("success") is True:
                rows = result.get("data")
                if rows is None and name == "inventory_alerts":
                    rows = result.get("alerts")
                if isinstance(rows, list) and all(isinstance(row, dict) for row in rows):
                    alerts[name] = rows
                    continue
            alerts[name] = []
            unavailable.append(name)

        known_count = sum(len(rows) for rows in alerts.values())
        if unavailable:
            return {
                "success": False, **alerts, "unavailable_sources": unavailable,
                "known_alert_count": known_count, "total_alerts": None,
            }
        return {"success": True, **alerts, "total_alerts": known_count}

    def get_storage_locations(self, **kwargs: Any) -> dict:
        return self._facade.get_storage_locations(**kwargs)

    def create_storage_location(self, body: dict) -> dict:
        return self._facade.create_storage_location(body)

    def update_storage_location(self, location_id: int, body: dict) -> dict:
        return self._facade.update_storage_location(location_id, body)

    def get_warehouses(self, status: str | None = None) -> dict:
        return self._facade.get_warehouses(status=status)

    def get_warehouse(self, warehouse_id: int) -> dict:
        return self._facade.get_warehouse(warehouse_id)

    def create_warehouse(self, body: dict) -> dict:
        return self._facade.create_warehouse(body)

    def update_warehouse(self, warehouse_id: int, body: dict) -> dict:
        return self._facade.update_warehouse(warehouse_id, body)

    def delete_warehouse(self, warehouse_id: int) -> dict:
        return self._facade.delete_warehouse(warehouse_id)

    def inventory_in(self, **kwargs: Any) -> dict:
        return self._facade.inventory_in(**kwargs)

    def inventory_out(self, **kwargs: Any) -> dict:
        return self._facade.inventory_out(**kwargs)

    def inventory_transfer(self, **kwargs: Any) -> dict:
        return self._facade.inventory_transfer(**kwargs)

    @staticmethod
    def parse_optional_datetime(value: str | None) -> datetime | None:
        return datetime.fromisoformat(value) if value else None


def verify_agent_stock_movement(
    step: Any, output: dict[str, Any], context: dict[str, Any]
) -> dict[str, Any]:
    """Read the original claim and current stock; never post another movement."""
    from decimal import Decimal

    from app.application.agent_orchestrator.tool_permission import (
        _fingerprint,
        _reread_claim,
        idempotency_scope_key,
    )
    from app.application.agent_orchestrator.verification_readback import _report
    from app.application.agent_orchestrator.verification_transactions import (
        _decimal,
        _transaction_read_scope,
    )
    from app.db.models import (
        InventoryLedger,
        InventoryTransaction,
        Product,
        StorageLocation,
        Warehouse,
    )
    from app.domain.shared_services.inventory_movements import _positive_id, _stock_out_warehouse_id
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest as canonical_hash

    source, params, data = "inventory_sql", step.params, output.get("data")
    inbound = step.action == "stock_in"
    transfer = step.action == "transfer"
    ids = (
        ("from_ledger_id", "to_ledger_id", "from_movement_id", "to_movement_id")
        if transfer else ("ledger_id",)
    )
    if not isinstance(data, dict) or any(type(data.get(k)) is not int or data[k] <= 0 for k in ids):
        return _report("inconclusive", "result_inventory_identity_missing", source)
    if not inbound and data.get("already_posted"):
        return _report("inconclusive", "result_inventory_movement_unavailable", source)
    key = idempotency_scope_key(context, step.tool_id, step.action, params)
    receipt = _reread_claim(key, durable_read_only=True)
    if receipt is None or receipt.get("inflight") or not isinstance(receipt.get("output"), dict):
        return _report("inconclusive", "result_receipt_unavailable", source)
    if receipt.get("fingerprint") != _fingerprint(params, context) or canonical_hash(
        receipt["output"]
    ) != canonical_hash(output):
        return _report("failed", "result_receipt_mismatch", source)
    if step.action == "inventory_count":
        return _verify_count_snapshot(params, output, context)
    quantity = _decimal(params.get("quantity"))
    if quantity <= 0 or _decimal(data.get("quantity")) != quantity:
        return _report("failed", "result_inventory_state_mismatch", source)
    required = {"tool.inventory.query_transactions"}
    if transfer:
        required.add("tool.inventory.transfer")
    with _transaction_read_scope(context, required, "inventory") as (db, tenant):
        if transfer:
            if not _transfer_matches(db, tenant, params, data, quantity, context):
                return _report("failed", "result_inventory_state_mismatch", source)
            return _report(
                "verified", "result_verified", source, tenant_id=str(tenant),
                **{k: data[k] for k in ids}, quantity=str(quantity),
                scope="current_inventory_state", receipt_sha256=canonical_hash(output),
                receipt_key_sha256=canonical_hash(key),
            )
        signed_quantity = quantity if inbound else -quantity
        total = _decimal(data.get("total_quantity" if inbound else "remaining_quantity")).quantize(
            Decimal("0.0001")
        )
        ledger = (
            db.query(InventoryLedger)
            .filter_by(id=data["ledger_id"], tenant_id=tenant)
            .one_or_none()
        )
        if ledger is None:
            return _report("failed", "result_inventory_state_mismatch", source)
        for model, key_name, label_name, row_id in (
            (Product, "product_id", "model_number", ledger.product_id),
            (Warehouse, "warehouse_id", "warehouse_name", ledger.warehouse_id),
        ):
            query = db.query(model).filter(model.tenant_id == tenant)
            if model is Warehouse and not inbound:
                warehouse_id, _, _ = _stock_out_warehouse_id(db, params.get(key_name))
                query = query.filter(model.id == warehouse_id)
            elif params.get(key_name) is not None:
                query = query.filter(model.id == _positive_id(params[key_name]))
            else:
                column = Product.model_number if model is Product else Warehouse.name
                query = query.filter(column == params.get(label_name))
            rows = query.limit(2).all()
            if len(rows) != 1 or rows[0].id != row_id:
                return _report("failed", "result_inventory_identity_mismatch", source)
            row = rows[0]
            label = row.model_number if model is Product else row.name
            if params.get(label_name) and params[label_name] != label:
                return _report("failed", "result_inventory_identity_mismatch", source)
            if model is Warehouse and row.status != "active":
                return _report("failed", "result_inventory_state_mismatch", source)
        if (
            ((inbound or params.get("batch_no")) and ledger.batch_no != params.get("batch_no"))
            or _decimal(ledger.quantity) != total
            or _decimal(ledger.available_quantity) < 0
            or _decimal(ledger.reserved_quantity) < 0
            or _decimal(ledger.available_quantity) + _decimal(ledger.reserved_quantity) != total
        ):
            return _report("failed", "result_inventory_state_mismatch", source)
        if params.get("location_id") is not None:
            location = (
                db.query(StorageLocation)
                .filter_by(
                    id=_positive_id(params["location_id"]),
                    tenant_id=tenant,
                    warehouse_id=ledger.warehouse_id,
                )
                .one_or_none()
            )
            if location is None or location.id != ledger.location_id:
                return _report("failed", "result_inventory_identity_mismatch", source)
        movements = (
            db.query(InventoryTransaction)
            .filter_by(
                tenant_id=tenant,
                ledger_id=ledger.id,
                transaction_type="in" if inbound else "out",
                document_posting=not inbound,
                product_id=ledger.product_id,
                warehouse_id=ledger.warehouse_id,
                quantity=signed_quantity,
                after_quantity=total,
                **{
                    name: params.get(name)
                    for name in (
                        "batch_no",
                        "location_id",
                        "reference_type",
                        "reference_id",
                        "operator",
                        "remark",
                    )
                },
            )
            .limit(2)
            .all()
        )
        # The original API returns a ledger id, not a movement id. Ambiguous
        # matches cannot become proof of a particular movement or its authorship.
        if len(movements) != 1:
            return _report("inconclusive", "result_inventory_movement_unavailable", source)
        movement = movements[0]
        price = _decimal(params["unit_price"]) if params.get("unit_price") is not None else None
        amount = (quantity * price).quantize(Decimal("0.01")) if price else None
        if (
            _decimal(movement.before_quantity) + signed_quantity
            != _decimal(movement.after_quantity)
            or movement.unit_price
            != (price.quantize(Decimal("0.0001")) if price is not None else None)
            or movement.total_amount != amount
        ):
            return _report("failed", "result_inventory_state_mismatch", source)
        return _report(
            "verified",
            "result_verified",
            source,
            tenant_id=str(tenant),
            ledger_id=ledger.id,
            movement_id=movement.id,
            product_id=ledger.product_id,
            warehouse_id=ledger.warehouse_id,
            quantity=str(quantity),
            total_quantity=str(total),
            scope="current_inventory_state",
            attribution="not_inferred",
            receipt_sha256=canonical_hash(receipt["output"]),
            receipt_key_sha256=canonical_hash(key),
        )


def _transfer_matches(db, tenant, params, data, quantity, context) -> bool:
    from app.application.agent_orchestrator.verification_transactions import _decimal
    from app.application.sales.verification import inventory_movements_match
    from app.db.models import InventoryTransaction, Product, Warehouse
    from app.domain.shared_services.inventory_movements import _positive_id, transfer_notes

    source = _positive_id(params["from_warehouse_id"])
    target = _positive_id(params["to_warehouse_id"])
    product = _positive_id(params["product_id"])
    key = context.get("idempotency_key")
    warehouses = db.query(Warehouse.id).filter_by(tenant_id=tenant, status="active")
    destination = _positive_id(params.get("to_location_id"))
    if (
        not key or not source or not target or source == target or not product
        or data["from_ledger_id"] == data["to_ledger_id"]
        or (params.get("batch_no") is not None and params["batch_no"] != data["batch_no"])
        or (params.get("to_location_id") is not None and not destination)
        or (
            params.get("from_location_id") is not None
            and _positive_id(params["from_location_id"]) != data["from_location_id"]
        )
        or not db.query(Product.id).filter_by(id=product, tenant_id=tenant).first()
        or warehouses.filter(Warehouse.id.in_((source, target))).count() != 2
    ):
        return False
    marker, out_note, in_note = transfer_notes(source, target, key, params.get("remark"))
    # Select by the original step, not its claimed row IDs. A third row is a duplicate.
    moves = (
        db.query(InventoryTransaction)
        .filter_by(tenant_id=tenant, reference_type="transfer")
        .filter(InventoryTransaction.remark.contains(marker))
        .limit(3).all()
    )
    by_id = {m.id: m for m in moves}
    if len(moves) != 2 or set(by_id) != {data["from_movement_id"], data["to_movement_id"]}:
        return False
    if moves[0].transaction_date != moves[1].transaction_date:
        return False
    for side, kind, warehouse, delta, location, note in (
        ("from", "transfer_out", source, -quantity, data["from_location_id"], out_note),
        ("to", "transfer_in", target, quantity, destination, in_note),
    ):
        move = by_id[data[f"{side}_movement_id"]]
        if (
            move.product_id != product or move.operator != params.get("operator")
            or move.reference_id is not None or move.document_posting
            or move.batch_no != data["batch_no"]
            or move.ledger_id != data[f"{side}_ledger_id"] or move.warehouse_id != warehouse
            or move.location_id != location or move.transaction_type != kind
            or move.quantity != delta or move.before_quantity != _decimal(data[f"{side}_before"])
            or move.remark != note
        ):
            return False
    return inventory_movements_match(db, tenant, moves)


def _verify_count_snapshot(params: dict, output: dict, context: dict) -> dict:
    """Verify the previously claimed preview or adjustment against its exact ERP identity."""
    from sqlalchemy import func

    from app.application.agent_orchestrator.tool_spec import get_tool_action_spec
    from app.application.agent_orchestrator.verification_readback import _report
    from app.application.agent_orchestrator.verification_transactions import (
        _decimal,
        _transaction_read_scope,
    )
    from app.db.models import InventoryLedger, InventoryTransaction
    from app.domain.shared_services.inventory_counting import _count_baseline

    source = "inventory_count_sql"
    data = output["data"]
    actual = _decimal(params["actual_quantity"])
    book = _decimal(data["book_quantity_exact"])
    delta = _decimal(data["diff_exact"])
    if (
        actual != _decimal(data["actual_quantity_exact"])
        or book + delta != actual
        or (params.get("ledger_id") is not None and data["ledger_id"] != params["ledger_id"])
        or output.get("confirmed") is not params.get("confirmed", False)
    ):
        return _report("failed", "result_inventory_count_mismatch", source)
    spec = get_tool_action_spec("inventory", "inventory_count")
    if spec is None or not spec.permission:
        return _report("inconclusive", "result_read_permission_unavailable", source)
    with _transaction_read_scope(context, {spec.permission}, source) as (db, tenant):
        ledger = (
            db.query(InventoryLedger)
            .filter_by(
                tenant_id=tenant,
                id=data["ledger_id"],
                product_id=params["product_id"],
                warehouse_id=params["warehouse_id"],
                batch_no=params.get("batch_no"),
            )
            .one_or_none()
        )
        if ledger is None or (
            params.get("location_id") is not None and ledger.location_id != params["location_id"]
        ):
            return _report("failed", "result_inventory_identity_mismatch", source)
        movements = db.query(InventoryTransaction).filter_by(tenant_id=tenant, ledger_id=ledger.id)
        latest = movements.with_entities(func.max(InventoryTransaction.id)).scalar() or 0
        if not output["confirmed"]:
            baseline = _count_baseline(ledger, latest, actual, params.get("location_id"))
            if baseline != data.get("baseline_version") or book != ledger.quantity:
                return _report("failed", "result_inventory_count_stale", source)
            return _report(
                "verified",
                "result_inventory_count_preview_verified",
                source,
                ledger_id=ledger.id,
                baseline_version=baseline,
            )

        movement = movements.filter_by(
            id=data.get("movement_id"),
            transaction_type="count",
            reference_type="inventory_count",
            product_id=ledger.product_id,
            warehouse_id=ledger.warehouse_id,
            batch_no=data.get("batch_no"),
            location_id=data.get("location_id"),
            operator=params.get("operator"),
            remark=params.get("remark"),
        ).one_or_none()
        if (
            movement is None
            or movement.before_quantity != book
            or movement.after_quantity != actual
            or movement.quantity != delta
            or data.get("baseline_version") != params.get("expected_baseline_version")
            or (latest == movement.id and ledger.quantity != actual)
            or ledger.available_quantity < 0
            or ledger.reserved_quantity < 0
            or ledger.available_quantity + ledger.reserved_quantity != ledger.quantity
        ):
            return _report("failed", "result_inventory_count_mismatch", source)
        return _report(
            "verified",
            "result_inventory_count_verified",
            source,
            tenant_id=tenant,
            ledger_id=ledger.id,
            movement_id=movement.id,
            actual_quantity=str(actual),
        )
