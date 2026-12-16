# ruff: noqa: F401
"""Shipment ETL and extraction-log routes for Excel data."""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi import Depends, File, Form, Query, Request, UploadFile
from fastapi.responses import JSONResponse

from app.fastapi_routes.domains.excel.extract_context import (
    TEMP_EXCEL_DIR,
    _form_include_ledger,
    _form_truthy,
    logger,
    router,
)
from app.infrastructure.auth.dependencies import require_identified_user
from app.infrastructure.auth.shipment_elt_access_gate import (
    require_legacy_shipment_elt_access,
    require_tenant_elt_preview,
)
from app.utils.operational_errors import RECOVERABLE_ERRORS

_PUBLIC_ETL_ERRORS = {
    "unsafe_path": "非法文件路径",
    "missing_path": "缺少文件路径",
    "missing_file": "文件不存在",
    "not_ocr_source": "不支持的 OCR 文件类型",
    "ocr_empty": "OCR 未识别到有效内容",
    "ocr_grid_empty": "OCR 内容无法识别为表格",
    "ocr_failed": "OCR 处理失败，请稍后重试",
    "ledger_confirm_required": "检测到出货流水，请确认客户归属后再入库",
    "direct_execute_denied": "无预览直写未开启",
    "batch_disabled": "批量入库功能未开启",
    "batch_too_large": "批量文件过多，请缩小范围",
    "no_delivery_notes": "没有可导入的单据",
    "unsupported_profile_target": "识别到不支持直接入库的模板",
    "product_import_failed": "客户或产品导入失败，已中止发货单写入",
}


def _safe_failed_elt_result(result: dict[str, Any], fallback: str) -> dict[str, Any]:
    """Keep operational failure metadata without exposing internal exception text."""
    # Failed dry-runs still carry private paths in message/errors; only success
    # previews may pass through unchanged.
    if result.get("success"):
        return result
    requested_code = str(result.get("error_code") or "").strip()
    error_code = requested_code if requested_code in _PUBLIC_ETL_ERRORS else "operation_failed"
    payload: dict[str, Any] = {
        "success": False,
        "message": _PUBLIC_ETL_ERRORS.get(error_code, fallback),
        "error_code": error_code,
    }
    for key in (
        "dry_run",
        "note_count",
        "ledger_note_count",
        "shipment_created",
        "shipment_failed",
        "shipment_skipped",
        "would_create",
        "would_skip",
        "safe_to_retry",
        "closed_loop",
    ):
        value = result.get(key)
        if isinstance(value, (bool, int)):
            payload[key] = value
    return payload


def _temporary_upload_path(prefix: str, original_name: str, allowed_suffixes: set[str]) -> str:
    suffix = Path(original_name).suffix.lower()
    if suffix not in allowed_suffixes:
        suffix = next(iter(sorted(allowed_suffixes)))
    return str(Path(TEMP_EXCEL_DIR) / f"{prefix}_{uuid4().hex}{suffix}")


def _build_elt_http():
    """Compose shipment_elt HTTP adapters (upload ownership + public errors)."""
    from datetime import datetime as _dt

    from app.application.office_template_ingest_app_service import (
        attach_template_ingest_to_elt_result,
    )
    from app.application.shipment_excel_elt_app_service import (
        get_shipment_excel_elt_app_service,
        preview_shipment_excel_elt,
    )
    from app.application.shipment_excel_elt_ocr import parse_ocr_document
    from app.application.shipment_excel_elt_security import (
        resolve_elt_output_path,
        resolve_elt_path,
    )
    from app.bootstrap import get_extract_log_service
    from app.fastapi_routes.shipment_elt.history import HistoryViews
    from app.fastapi_routes.shipment_elt.imports import ShipmentImports
    from app.fastapi_routes.shipment_elt.ocr import OcrPreview
    from app.fastapi_routes.shipment_elt.responses import EltResponses
    from app.fastapi_routes.shipment_elt.templates import TemplateOutputs
    from app.fastapi_routes.shipment_elt.uploads import UploadStager

    responses = EltResponses(sanitize=_safe_failed_elt_result, logger=logger)
    uploads = UploadStager(_temporary_upload_path, logger)
    imports = ShipmentImports(
        get_shipment_excel_elt_app_service,
        attach_template_ingest_to_elt_result,
        uploads,
        responses,
    )
    ocr = OcrPreview(parse_ocr_document, preview_shipment_excel_elt, uploads, responses)
    history = HistoryViews(get_extract_log_service, responses)
    templates = TemplateOutputs(
        get_shipment_excel_elt_app_service,
        resolve_elt_path,
        resolve_elt_output_path,
        lambda: TEMP_EXCEL_DIR,
        _dt.now,
        responses,
    )
    return imports, ocr, history, templates


# --- shipment ETL HTTP handlers (formerly part01/part02; no dynamic facade) ---
@router.post(
    "/shipment-elt/preview",
    dependencies=[Depends(require_legacy_shipment_elt_access)],
)
async def shipment_elt_preview(
    file: UploadFile | None = File(default=None),
    file_path: str = Form(""),
    workspace_root: str = Form(""),
    include_ledger: str = Form("auto"),
    save_as_template: str = Form("0"),
    template_name: str = Form(""),
    template_scope: str = Form(""),
):
    from app.application.shipment_elt.protocols import TemplateCapture

    imports, *_rest = _build_elt_http()
    return await imports.preview(
        file,
        file_path,
        str(workspace_root or "").strip() or None,
        _form_include_ledger(include_ledger),
        TemplateCapture(
            enabled=_form_truthy(save_as_template, False),
            name=str(template_name or "").strip(),
            scope=str(template_scope or "").strip(),
        ),
    )


@router.post(
    "/shipment-elt/execute",
    dependencies=[Depends(require_legacy_shipment_elt_access)],
)
async def shipment_elt_execute(
    file: UploadFile | None = File(default=None),
    file_path: str = Form(""),
    workspace_root: str = Form(""),
    notes_json: str = Form(""),
    import_products: str = Form("1"),
    import_shipments: str = Form("1"),
    idempotent: str = Form("1"),
    include_ledger: str = Form("0"),
    confirm_ledger: str = Form("0"),
    dry_run: str = Form("0"),
    direct: str = Form("0"),
    force_shipment_target: str = Form("0"),
    save_as_template: str = Form("0"),
    template_name: str = Form(""),
    template_scope: str = Form(""),
    _user: Any = Depends(require_identified_user),
):
    from app.application.shipment_elt.protocols import TemplateCapture

    imports, *_rest = _build_elt_http()
    return await imports.execute(
        file,
        file_path,
        str(workspace_root or "").strip() or None,
        notes_json,
        import_products=_form_truthy(import_products, True),
        import_shipments=_form_truthy(import_shipments, True),
        idempotent=_form_truthy(idempotent, True),
        include_ledger=_form_include_ledger(include_ledger, default="0"),
        confirm_ledger=_form_truthy(confirm_ledger, False),
        dry_run=_form_truthy(dry_run, False),
        direct=_form_truthy(direct, False),
        force_shipment_target=_form_truthy(force_shipment_target, False),
        template=TemplateCapture(
            enabled=_form_truthy(save_as_template, False),
            name=str(template_name or "").strip(),
            scope=str(template_scope or "").strip(),
        ),
    )


@router.post(
    "/shipment-elt/ocr-preview",
    dependencies=[Depends(require_tenant_elt_preview)],
)
async def shipment_elt_ocr_preview(
    file: UploadFile | None = File(default=None),
    file_path: str = Form(""),
    workspace_root: str = Form(""),
    include_ledger: str = Form("auto"),
    _user: Any = Depends(require_identified_user),
):
    _imports, ocr, *_rest = _build_elt_http()
    return await ocr.run(
        file,
        file_path,
        str(workspace_root or "").strip() or None,
        _form_include_ledger(include_ledger),
    )


@router.post(
    "/shipment-elt/batch-preview",
    dependencies=[Depends(require_legacy_shipment_elt_access)],
)
async def shipment_elt_batch_preview(
    directory: str = Form(""),
    workspace_root: str = Form(""),
    include_ledger: str = Form("auto"),
    _user: Any = Depends(require_identified_user),
):
    imports, *_rest = _build_elt_http()
    return imports.batch_preview(
        directory,
        str(workspace_root or "").strip() or None,
        _form_include_ledger(include_ledger),
    )


@router.post(
    "/shipment-elt/batch-execute",
    dependencies=[Depends(require_legacy_shipment_elt_access)],
)
async def shipment_elt_batch_execute(
    directory: str = Form(""),
    workspace_root: str = Form(""),
    include_ledger: str = Form("0"),
    confirm_ledger: str = Form("0"),
    idempotent: str = Form("1"),
    import_products: str = Form("1"),
    import_shipments: str = Form("1"),
    dry_run: str = Form("0"),
    _user: Any = Depends(require_identified_user),
):
    imports, *_rest = _build_elt_http()
    return imports.batch_execute(
        directory,
        str(workspace_root or "").strip() or None,
        include_ledger=_form_include_ledger(include_ledger, default="0"),
        confirm_ledger=_form_truthy(confirm_ledger, False),
        idempotent=_form_truthy(idempotent, True),
        import_products=_form_truthy(import_products, True),
        import_shipments=_form_truthy(import_shipments, True),
        dry_run=_form_truthy(dry_run, False),
    )


@router.post(
    "/shipment-elt/generate-template",
    dependencies=[Depends(require_legacy_shipment_elt_access)],
)
async def shipment_elt_generate_template(
    kind: str = Form("delivery"),
    output_path: str = Form(""),
    unit_name: str = Form("闭环测试客户"),
    _user: Any = Depends(require_identified_user),
):
    _i, _o, _h, templates = _build_elt_http()
    return templates.generate(kind, output_path, unit_name)


@router.post(
    "/shipment-elt/regenerate",
    dependencies=[Depends(require_legacy_shipment_elt_access)],
)
async def shipment_elt_regenerate(
    file_path: str = Form(""),
    output_path: str = Form(""),
    workspace_root: str = Form(""),
    include_ledger: str = Form("auto"),
    _user: Any = Depends(require_identified_user),
):
    _i, _o, _h, templates = _build_elt_http()
    return templates.regenerate(
        file_path,
        output_path,
        str(workspace_root or "").strip() or None,
        _form_include_ledger(include_ledger),
    )


@router.get("/logs")
def get_extract_logs(
    data_type: str | None = Query(default=None),
    status: str | None = Query(default=None),
    limit: int = Query(default=50),
    offset: int = Query(default=0),
):
    _i, _o, history, _t = _build_elt_http()
    return history.list(data_type, status, limit, offset)


@router.get("/logs/{log_id}")
def get_extract_log(log_id: int):
    _i, _o, history, _t = _build_elt_http()
    return history.detail(log_id)


@router.get("/preview/{log_id}")
def get_preview(log_id: int):
    _i, _o, history, _t = _build_elt_http()
    return history.detail(log_id, preview=True)
