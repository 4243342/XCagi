"""PPTX/PDF 模版 analyze 处理器（从 analyzer 拆出，控制巨型文件）。"""

from __future__ import annotations

import logging
from typing import Any

from app.domain.shared_services.document_templates.analyzer import (
    _cleanup_progress_tracking,
    _j,
    _mark_progress_completed,
    _safe_remove,
    _update_progress,
)
from app.domain.shared_services.document_templates.variables import (
    _get_template_scope_required_terms,
    _validate_required_terms,
)
from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)


def _word_fallback_fields(structure: dict[str, Any]) -> list[dict[str, Any]]:
    """无模型时的确定性回退：先取表格表头，再取正文非空行。"""
    from app.application.office_template_media_bridge import fields_from_text_lines

    labels: list[str] = []
    seen: set[str] = set()
    for table in structure.get("tables") or []:
        for cell in table.get("header") or []:
            label = " ".join(str(cell or "").split())
            if label and label not in seen:
                seen.add(label)
                labels.append(label)
    for field in fields_from_text_lines(str(structure.get("text") or ""), limit=40):
        label = " ".join(str(field.get("label") or "").split())
        if label and label not in seen:
            seen.add(label)
            labels.append(label)
    return [{"label": label[:80], "value": "", "type": "dynamic"} for label in labels[:40] if label]


def analyze_word_template(
    file_path: str,
    template_name: str,
    original_filename: str,
    task_id: str,
    template_scope: str = "",
) -> Any:
    try:
        from app.application.template_ai import infer_document_fields
        from app.domain.shared_services.document_templates.analyzer import (
            extract_word_document_structure,
        )

        _update_progress(task_id, 15, 1, "文件上传成功")
        _update_progress(task_id, 45, 2, "解析 Word 正文、表格与占位符...")

        structure = extract_word_document_structure(file_path)
        raw_placeholders = list(structure.get("placeholders") or [])
        full_text = str(structure.get("text") or "")
        fields = [{"label": token, "value": "", "type": "dynamic"} for token in raw_placeholders]
        fields_source = "placeholders" if fields else ""
        suggested_name = ""
        if not fields:
            # AI 优先：真实企业 Word 模板（如对账单）往往没有占位符，
            # 由模型识别需要填充的业务字段与表头；模型不可用时走确定性回退。
            inferred = infer_document_fields(
                document_text=full_text,
                document_kind="Word",
                table_headers=[
                    table.get("header") or [] for table in structure.get("tables") or []
                ],
            )
            if inferred and inferred.get("fields"):
                fields = list(inferred["fields"])
                fields_source = "ai"
                suggested_name = str(inferred.get("suggested_name") or "")
            else:
                fields = _word_fallback_fields(structure)
                fields_source = "deterministic" if fields else ""
        if not fields:
            _cleanup_progress_tracking(task_id)
            _safe_remove(file_path)
            return _j(
                {
                    "success": False,
                    "message": "未能从 Word 提取可用文本或表格，请确认文档内容后可重试。",
                },
                400,
            )

        valid, missing_terms = _validate_required_terms({}, fields, template_scope)
        if not valid:
            _cleanup_progress_tracking(task_id)
            _safe_remove(file_path)
            return _j(
                {
                    "success": False,
                    "message": "模板缺少必备词条，请补全后重试",
                    "required_terms": _get_template_scope_required_terms().get(template_scope, []),
                    "missing_terms": missing_terms,
                },
                400,
            )

        name = (
            template_name
            if template_name
            else original_filename.replace(".docx", "").replace(".doc", "")
        )

        snippet = full_text.strip().replace("\n", " ")
        if len(snippet) > 400:
            snippet = snippet[:400] + "…"
        tables_preview = [
            {
                "header": table.get("header") or [],
                "row_count": table.get("row_count"),
                "column_count": table.get("column_count"),
                "sample_rows": (table.get("rows") or [])[:4],
            }
            for table in structure.get("tables") or []
        ]

        _mark_progress_completed(task_id, 100, 3, "分析完成！")

        return _j(
            {
                "success": True,
                "task_id": task_id,
                "template_name": name,
                "template_type": "word",
                "fields": fields,
                "preview_data": {
                    "file_path": file_path,
                    "original_filename": original_filename,
                    "placeholders": raw_placeholders,
                    "text_snippet": snippet,
                    "paragraphs": structure.get("paragraphs") or [],
                    "tables": tables_preview,
                    "table_count": structure.get("table_count") or 0,
                    "paragraph_count": structure.get("paragraph_count") or 0,
                    "fields_source": fields_source,
                    "suggested_name": suggested_name or None,
                },
            }
        )
    except RECOVERABLE_ERRORS as e:
        logger.error("分析 Word 模板失败：%s", e)
        _cleanup_progress_tracking(task_id)
        _safe_remove(file_path)
        return _j({"success": False, "message": "分析 Word 失败，请稍后重试"}, 500)


def analyze_pptx_template(
    file_path: str,
    template_name: str,
    original_filename: str,
    task_id: str,
    template_scope: str = "",
) -> Any:
    try:
        from app.application.office_template_media_bridge import build_pptx_template_analysis

        _update_progress(task_id, 15, 1, "文件上传成功")
        _update_progress(task_id, 45, 2, "解析 PPTX 正文与占位符...")
        analyzed = build_pptx_template_analysis(
            file_path,
            template_name=template_name,
            original_filename=original_filename,
        )
        if not analyzed.get("success"):
            _cleanup_progress_tracking(task_id)
            _safe_remove(file_path)
            return _j(
                {
                    "success": False,
                    "message": str(analyzed.get("message") or "PPTX 解析失败"),
                },
                400,
            )

        raw_fields = analyzed.get("fields")
        fields = list(raw_fields) if isinstance(raw_fields, list) else []
        valid, missing_terms = _validate_required_terms({}, fields, template_scope)
        if not valid:
            _cleanup_progress_tracking(task_id)
            _safe_remove(file_path)
            return _j(
                {
                    "success": False,
                    "message": "模板缺少必备词条，请补全占位符后重试",
                    "required_terms": _get_template_scope_required_terms().get(template_scope, []),
                    "missing_terms": missing_terms,
                },
                400,
            )

        _mark_progress_completed(task_id, 100, 3, "分析完成！")
        return _j(
            {
                "success": True,
                "task_id": task_id,
                "template_name": analyzed.get("template_name"),
                "template_type": "pptx",
                "fields": fields,
                "preview_data": analyzed.get("preview_data") or {},
            }
        )
    except RECOVERABLE_ERRORS as e:
        logger.error("分析 PPTX 模板失败：%s", e)
        _cleanup_progress_tracking(task_id)
        _safe_remove(file_path)
        return _j({"success": False, "message": "分析 PPTX 失败，请稍后重试"}, 500)


def analyze_pdf_template(
    file_path: str,
    template_name: str,
    original_filename: str,
    task_id: str,
    template_scope: str = "",
) -> Any:
    try:
        from app.application.office_template_media_bridge import build_pdf_template_analysis

        _update_progress(task_id, 15, 1, "文件上传成功")
        _update_progress(task_id, 40, 2, "解析 PDF（文本 / OCR / 可选 VLM）...")
        analyzed = build_pdf_template_analysis(
            file_path,
            template_name=template_name,
            original_filename=original_filename,
        )
        if not analyzed.get("success"):
            _cleanup_progress_tracking(task_id)
            _safe_remove(file_path)
            return _j(
                {
                    "success": False,
                    "message": str(analyzed.get("message") or "PDF 解析失败"),
                    "warnings": analyzed.get("warnings") or [],
                    "vlm": analyzed.get("vlm"),
                },
                400,
            )

        raw_fields = analyzed.get("fields")
        fields = list(raw_fields) if isinstance(raw_fields, list) else []
        valid, missing_terms = _validate_required_terms({}, fields, template_scope)
        if not valid:
            _cleanup_progress_tracking(task_id)
            _safe_remove(file_path)
            return _j(
                {
                    "success": False,
                    "message": "模板缺少必备词条，请补全占位符后重试",
                    "required_terms": _get_template_scope_required_terms().get(template_scope, []),
                    "missing_terms": missing_terms,
                },
                400,
            )

        _mark_progress_completed(task_id, 100, 3, "分析完成！")
        return _j(
            {
                "success": True,
                "task_id": task_id,
                "template_name": analyzed.get("template_name"),
                "template_type": "pdf",
                "fields": fields,
                "preview_data": analyzed.get("preview_data") or {},
            }
        )
    except RECOVERABLE_ERRORS as e:
        logger.error("分析 PDF 模板失败：%s", e)
        _cleanup_progress_tracking(task_id)
        _safe_remove(file_path)
        return _j({"success": False, "message": "分析 PDF 失败，请稍后重试"}, 500)
