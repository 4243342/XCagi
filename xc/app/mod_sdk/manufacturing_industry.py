"""SDK assembly for the manufacturing industry Mods (18–23).

The ERP continues to own inventory/BOM/order facts. No Mod route here posts a
movement, releases a batch, signs a document or creates a parallel task runtime.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import date
from inspect import signature
from typing import Any

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request

from app.application.manufacturing_batch_evidence import (
    read_batch_evidence,
    read_expiry_candidates,
)
from app.application.tenant_workspace_prefs import enterprise_intelligence_scope
from app.domain.app_pure.manufacturing_industry_rules import (
    furniture_material_estimate,
    lot_evidence_gaps,
    print_production_estimate,
    review_print_delivery_cost,
    scale_material_plan,
    textile_variant_plan,
)
from app.infrastructure.auth.dependencies import require_permission
from app.infrastructure.mods.mod_auth import get_mod_context
from app.mod_sdk.industry_handover import lookup
from app.mod_sdk.owner_workspace import owner_workspace

_INDUSTRIES = {
    "chemical-materials-industry": "chemical",
    "food-beverage-industry": "food",
    "textile-apparel-industry": "textile",
    "pharma-medical-industry": "medical",
    "packaging-printing-industry": "printing",
    "home-furniture-industry": "furniture",
}
_require_business_read = require_permission("shipment.view")


def _tenant(user: Any) -> int:
    tenant_id = getattr(user, "tenant_id", None)
    if type(tenant_id) is not int or tenant_id <= 0:
        raise HTTPException(403, detail="企业归属缺失")
    return tenant_id


def _plan(operation, body: dict[str, Any], **fixed) -> dict[str, Any]:
    if set(body) & set(fixed):
        raise HTTPException(422, detail="禁止覆盖行业或企业身份")
    try:
        args = signature(operation).bind(**body, **fixed)
    except TypeError as exc:
        raise HTTPException(422, detail="业务参数缺失或包含未知字段") from exc
    try:
        result = operation(*args.args, **args.kwargs)
    except ValueError as exc:
        raise HTTPException(422, detail=str(exc)) from exc
    return {"success": True, "data": result, "committed": False}


def register_industry_manufacturing_routes(app: FastAPI, mod_id: str) -> None:
    """Expose only the actual operations implemented for the installed Mod."""
    industry = _INDUSTRIES.get(mod_id)
    if industry is None:
        raise ValueError("unknown manufacturing industry Mod")
    router = APIRouter(prefix=f"/api/mod/{mod_id}", tags=[mod_id])

    if industry in {"chemical", "food", "medical"}:
        @router.get("/batch-evidence")
        def batch_evidence(
            product_id: int = Query(gt=0),
            batch_no: str = Query(min_length=1, max_length=50),
            user: Any = Depends(_require_business_read),
        ):
            return _plan(read_batch_evidence, {"product_id": product_id, "batch_no": batch_no},
                         tenant_id=_tenant(user))

        @router.post("/evidence-gaps")
        def evidence_gaps(body: dict[str, Any], user: Any = Depends(_require_business_read)):
            _tenant(user)
            result = _plan(lot_evidence_gaps, body, industry=industry)
            return {"success": True, "data": {
                "missing_fields": result["data"],
                "references_verified": False,
                "release_authorized": False,
            }, "committed": False}

    if industry in {"chemical", "food", "textile"}:
        @router.post("/material-plan")
        def material_plan(body: dict[str, Any], user: Any = Depends(_require_business_read)):
            _tenant(user)
            return _plan(scale_material_plan, body)

    if industry in {"food", "medical"}:
        @router.post("/expiry-candidates")
        def expiry_candidates(body: dict[str, Any], user: Any = Depends(_require_business_read)):
            try:
                planned_date = date.fromisoformat(body.get("as_of", ""))
            except (TypeError, ValueError) as exc:
                raise HTTPException(422, detail="需要 ISO 日期") from exc
            if planned_date < date.today():
                raise HTTPException(422, detail="当前库存不能用于历史时点的可用量推断")
            return _plan(read_expiry_candidates, body, tenant_id=_tenant(user))

    if industry == "textile":
        @router.post("/variant-plan")
        def variant_plan(body: dict[str, Any], user: Any = Depends(_require_business_read)):
            _tenant(user)
            return _plan(textile_variant_plan, body)

    if industry == "printing":
        @router.post("/production-estimate")
        def production_estimate(body: dict[str, Any], user: Any = Depends(_require_business_read)):
            _tenant(user)
            return _plan(print_production_estimate, body)

        @router.post("/delivery-cost-review")
        def delivery_cost_review(body: dict[str, Any], request: Request, user: Any = Depends(_require_business_read)):
            _tenant(user)
            if get_mod_context(request).mod_id != mod_id:
                raise HTTPException(403, "扩展上下文不匹配")
            scope = enterprise_intelligence_scope(user)
            if not scope or not scope[1]:
                raise HTTPException(403, "须由企业主账号办理")
            code = body.get("handover_code")
            if not isinstance(code, str) or not 1 <= len(code) <= 64:
                raise HTTPException(422, "交接单号无效")
            path = owner_workspace(mod_id, owner_id=scope[0]).file_path("handovers.db")
            if not path.is_file():
                raise HTTPException(404, "找不到原交接账本")
            try:
                with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
                    conn.row_factory = sqlite3.Row
                    delivery = lookup(conn, code)
            except sqlite3.Error as exc:
                raise HTTPException(503, "原交接账本暂不可读取") from exc
            return _plan(review_print_delivery_cost, {k: v for k, v in body.items() if k != "handover_code"},
                         delivery=delivery)

    if industry == "furniture":
        @router.post("/material-estimate")
        def material_estimate(body: dict[str, Any], user: Any = Depends(_require_business_read)):
            _tenant(user)
            return _plan(furniture_material_estimate, body)

    app.include_router(router)
