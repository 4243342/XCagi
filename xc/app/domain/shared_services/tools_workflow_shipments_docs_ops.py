"""单据工具域工作流路由：Excel 分析器 / 工具箱 / 标签与文档模板。"""

from __future__ import annotations

import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)


def _registered_router_excel_analyzer(
    action: str, params: dict, runtime_context: dict, profile: str, user_message: str
) -> dict:
    if action != "analyze":
        return {"success": False, "message": f"未知 excel_analyzer action: {action}"}
    file_path = str(params.get("file_path") or "").strip()
    if not file_path:
        return {"success": False, "message": "excel_analyzer.analyze 缺少 file_path 参数"}
    try:
        from app.infrastructure.skills.excel_analyzer.excel_template_analyzer import (
            get_excel_analyzer_skill,
        )
    except ImportError:
        return {"success": False, "message": "Excel Analyzer Skill 未正确安装"}
    result = get_excel_analyzer_skill().execute(
        file_path=file_path,
        sheet_name=params.get("sheet_name"),
        output_json=params.get("output_json"),
    )
    if isinstance(result, dict):
        result.setdefault("file_path", file_path)
    return result if isinstance(result, dict) else {"success": False, "message": "技能返回值无效"}


def _registered_router_excel_toolkit(
    action: str, params: dict, runtime_context: dict, profile: str, user_message: str
) -> dict:
    normalized = str(action or "view").strip().lower() or "view"
    if normalized not in {"view", "merged", "styles", "structure"}:
        return {"success": False, "message": f"未知 excel_toolkit action: {action}"}
    file_path = str(params.get("file_path") or "").strip()
    if not file_path:
        return {"success": False, "message": f"excel_toolkit.{normalized} 缺少 file_path 参数"}
    try:
        from app.infrastructure.skills.excel_toolkit.excel_toolkit import get_excel_toolkit_skill
    except ImportError:
        return {"success": False, "message": "Excel Toolkit Skill 未正确安装"}
    kwargs = {}
    if params.get("max_rows") is not None:
        kwargs["max_rows"] = params.get("max_rows")
    result = get_excel_toolkit_skill().execute(
        file_path=file_path, action=normalized, sheet_name=params.get("sheet_name"), **kwargs
    )
    if isinstance(result, dict):
        result.setdefault("file_path", file_path)
    return result if isinstance(result, dict) else {"success": False, "message": "技能返回值无效"}


def _registered_router_label_template_generator(
    action: str, params: dict, runtime_context: dict, profile: str, user_message: str
) -> dict:
    if action != "execute":
        return {"success": False, "message": f"未知 label_template_generator action: {action}"}
    image_path = str(params.get("image_path") or "").strip()
    if not image_path:
        return {
            "success": False,
            "message": "label_template_generator.execute 缺少 image_path 参数",
        }
    try:
        from app.infrastructure.skills.label_template_generator import (
            get_label_template_generator_skill,
        )
    except ImportError:
        return {"success": False, "message": "Label Template Generator Skill 未正确安装"}
    result = get_label_template_generator_skill().execute(
        image_path=image_path,
        class_name=params.get("class_name") or "LabelTemplateGenerator",
        output_file=params.get("output_file"),
        enable_ocr=bool(params.get("enable_ocr", True)),
        verbose=bool(params.get("verbose", False)),
    )
    if isinstance(result, dict):
        result.setdefault("image_path", image_path)
    return result if isinstance(result, dict) else {"success": False, "message": "技能返回值无效"}


def _clear_document_templates(runtime_context: dict) -> tuple[dict, int]:
    from app.application.template_app_service import clear_document_templates

    return clear_document_templates(runtime_context)


def _read_owned_template_input(file_path: str, runtime_context: dict) -> bytes | None:
    """Verify staged input ownership and content; ordinary workspace files retain their gate."""
    from app.utils.path_io.upload_helpers import (
        _capability_upload_directory,
        get_upload_dir,
        read_capability_upload,
    )

    root = Path(os.path.abspath(get_upload_dir())) / "capability-inputs"
    requested = Path(os.path.abspath(file_path))
    resolved = requested.resolve()
    try:
        relative = requested.relative_to(root)
    except ValueError:
        try:
            relative = resolved.relative_to(root.resolve())
        except ValueError:
            return None
    if len(relative.parts) != 3:
        raise PermissionError("模板上传路径无效")
    namespace, _, filename = relative.parts
    expected = _capability_upload_directory(runtime_context, namespace) / filename
    if resolved != expected.resolve():
        raise PermissionError("模板上传不属于当前账号")
    source = Path(filename)
    return read_capability_upload(
        {"saved_name": filename, "sha256": source.stem},
        runtime_context,
        namespace=namespace,
        suffixes=frozenset({source.suffix.lower()}),
    )


def _template_item_for_ai(template: dict) -> dict:
    path = str(template.get("path") or template.get("file_path") or "").strip()
    preview = template.get("preview_data") if isinstance(template.get("preview_data"), dict) else {}
    labels: list[str] = []
    for field in template.get("fields") if isinstance(template.get("fields"), list) else []:
        label = str(field.get("label") if isinstance(field, dict) else field or "").strip()
        if label and label not in labels:
            labels.append(label)
    placeholders = [
        str(item).strip() for item in (preview.get("placeholders") or []) if str(item).strip()
    ]
    return {
        "id": template.get("id"),
        "db_id": template.get("db_id"),
        "name": template.get("name"),
        "category": template.get("category"),
        "template_type": template.get("template_type"),
        "business_scope": template.get("business_scope"),
        "source": template.get("source"),
        "filename": Path(path).name if path else "",
        "file_format": Path(path).suffix.lower().lstrip(".") if path else "",
        "fields": labels[:60],
        "placeholders": placeholders[:60],
        "text_snippet": str(preview.get("text_snippet") or "")[:200],
        "has_file": bool(path and Path(path).is_file()),
    }


def _list_document_templates_for_ai(
    action: str, payload: dict, runtime_context: dict, user_message: str
) -> dict:
    from app.application import get_template_app_service

    svc = get_template_app_service()
    tenant_raw = (runtime_context or {}).get("tenant_id")
    tenant_id = int(str(tenant_raw)) if str(tenant_raw or "").isdigit() else None
    result = svc.get_templates(tenant_id=tenant_id)
    raw_templates = result.get("templates") if isinstance(result, dict) else result
    templates = [item for item in (raw_templates or []) if isinstance(item, dict)]
    items = [_template_item_for_ai(item) for item in templates]

    if action == "get":
        wanted = str(payload.get("id") or payload.get("name") or payload.get("template_name") or "")
        wanted_norm = wanted.strip().lower()
        picked = next(
            (
                item
                for item in items
                if wanted_norm
                and (
                    str(item.get("id") or "").lower() == wanted_norm
                    or str(item.get("name") or "").strip().lower() == wanted_norm
                )
            ),
            None,
        )
        if picked is None:
            return {
                "success": False,
                "message": "模板库中未找到该模板",
                "template": None,
                "http_status_code": 404,
            }
        return {"success": True, "template": picked, "http_status_code": 200}

    category = str(payload.get("category") or "").strip().lower()
    template_type = str(payload.get("template_type") or "").strip().lower()
    scope = str(payload.get("business_scope") or "").strip().lower()
    filtered = [
        item
        for item in items
        if (not category or str(item.get("category") or "").lower() == category)
        and (not template_type or str(item.get("template_type") or "").lower() == template_type)
        and (not scope or scope in str(item.get("business_scope") or "").lower())
    ]
    query = str(payload.get("query") or payload.get("name") or user_message or "").strip()
    if query and filtered:
        needle = query.lower()
        narrowed = [
            item
            for item in filtered
            if needle
            in " ".join(
                [
                    str(item.get("name") or ""),
                    str(item.get("category") or ""),
                    str(item.get("template_type") or ""),
                    str(item.get("business_scope") or ""),
                    str(item.get("filename") or ""),
                    str(item.get("file_format") or ""),
                    " ".join(str(label) for label in item.get("fields") or []),
                    str(item.get("text_snippet") or ""),
                ]
            ).lower()
        ]
        if narrowed:
            filtered = narrowed
    try:
        limit = int(payload.get("limit") or 50)
    except (TypeError, ValueError):
        limit = 50
    limit = max(1, min(limit, 100))
    total = len(filtered)
    payload_out: dict = {
        "success": True,
        "templates": filtered[:limit],
        "count": len(filtered[:limit]),
        "total": total,
        "http_status_code": 200,
    }
    if query:
        from app.domain.shared_services.tools_workflow_workspace import (
            _match_template_requirement,
        )

        payload_out = _match_template_requirement(
            payload_out, {"query": query}, user_message, action
        )
    return payload_out


def _registered_router_document_template(
    action: str, params: dict, runtime_context: dict, profile: str, user_message: str
) -> dict:
    payload = dict(params or {})
    if action in ("list", "query", "get"):
        return _list_document_templates_for_ai(action, payload, runtime_context, user_message)
    if action == "create":
        from app.application.document_template_operations import run_archive_template_create

        data, status_code = run_archive_template_create(payload)
    elif action == "update":
        from app.application.document_template_operations import run_archive_template_update

        data, status_code = run_archive_template_update(payload)
    elif action == "delete":
        from app.application.document_template_operations import run_archive_template_delete

        data, status_code = run_archive_template_delete(payload)
    elif action == "clear":
        data, status_code = _clear_document_templates(runtime_context)
    elif action in ("ingest", "upload"):
        from app.application.office_template_ingest_app_service import (
            ingest_office_bytes_to_template_library,
            ingest_office_path_to_template_library,
        )

        file_path = str(payload.get("file_path") or payload.get("original_file_path") or "").strip()
        file_body = payload.get("file_body")
        template_name = str(payload.get("template_name") or payload.get("name") or "").strip()
        template_scope = str(
            payload.get("template_scope") or payload.get("business_scope") or ""
        ).strip()
        source = (
            str(payload.get("source") or "document_template_ingest").strip()
            or "document_template_ingest"
        )
        if file_path:
            try:
                verified_body = _read_owned_template_input(file_path, runtime_context)
            except (ValueError, PermissionError, OSError):
                return {
                    "success": False,
                    "error_code": "template_input_unavailable",
                    "message": "原始模板输入不可用或已变化，请重新上传",
                    "execution_status": "not_started",
                    "retryable": False,
                }
            if verified_body is not None:
                file_body = verified_body
                payload.setdefault("filename", Path(file_path).name)
        if isinstance(file_body, (bytes, bytearray)):
            data, status_code = ingest_office_bytes_to_template_library(
                file_body=bytes(file_body),
                filename=str(payload.get("filename") or "upload.bin"),
                template_name=template_name,
                template_scope=template_scope,
                source=source,
            )
        elif file_path:
            data, status_code = ingest_office_path_to_template_library(
                file_path, template_name=template_name, template_scope=template_scope, source=source
            )
        else:
            return {"success": False, "message": "缺少 file_path 或 file_body"}
    else:
        return {"success": False, "message": f"未知 document_template action: {action}"}
    from app.application.template_app_service import publish_document_template_change

    result = dict(data or {})
    result["http_status_code"] = int(status_code or (200 if result.get("success") else 400))
    publish_document_template_change(action, result)
    return result
