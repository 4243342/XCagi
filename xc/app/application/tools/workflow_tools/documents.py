"""Office generation and the downloadable artifact response."""

from __future__ import annotations

import io
import json
from collections.abc import Callable
from pathlib import Path
from typing import Literal

from app.application.tools.workflow_tools.contracts import Payload


def _cell_text(value: object) -> object:
    if value is None or isinstance(value, (str, int, float)):
        return value
    return json.dumps(value, ensure_ascii=False)


def _table_grid(rows: list, values: dict) -> tuple[list, list[list]]:
    dict_rows = [row for row in rows if isinstance(row, dict)]
    if rows and len(dict_rows) == len(rows):
        headers = list(dict.fromkeys(str(k) for row in dict_rows for k in row))
        return headers, [[row.get(h, "") for h in headers] for row in rows]
    if rows:
        width = max((len(r) if isinstance(r, (list, tuple)) else 1 for r in rows), default=1)
        headers = [f"列{i}" for i in range(1, width + 1)]
        body = []
        for row in rows:
            cells = (
                [_cell_text(v) for v in row]
                if isinstance(row, (list, tuple))
                else [_cell_text(row)]
            )
            body.append((cells + [""] * width)[:width])
        return headers, body
    return ["字段", "值"], [[str(k), _cell_text(v)] for k, v in values.items()]


def _render_table_document(rows: list, values: dict, output_format: str, title: str) -> bytes:
    headers, body = _table_grid(rows, values)
    buffer = io.BytesIO()
    if output_format == "xlsx":
        from openpyxl import Workbook

        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "明细" if rows else "字段"
        sheet.append(headers)
        for row in body:
            sheet.append(row)
        if rows and values:
            summary = workbook.create_sheet("汇总字段")
            summary.append(["字段", "值"])
            for k, v in values.items():
                summary.append([str(k), _cell_text(v)])
        workbook.save(buffer)
        workbook.close()
    else:
        from docx import Document

        document = Document()
        document.add_heading(title[:80] or "业务单据", level=1)
        table = document.add_table(rows=len(body) + 1, cols=len(headers))
        for col, header in enumerate(headers):
            table.cell(0, col).text = str(header)
        for r_idx, row in enumerate(body, start=1):
            for col, value in enumerate(row):
                table.cell(r_idx, col).text = "" if value is None else str(value)
        if rows and values:
            kv = document.add_table(rows=len(values) + 1, cols=2)
            kv.cell(0, 0).text, kv.cell(0, 1).text = "字段", "值"
            for r_idx, (k, v) in enumerate(values.items(), start=1):
                kv.cell(r_idx, 0).text, kv.cell(r_idx, 1).text = str(k), str(_cell_text(v) or "")
        document.save(buffer)
    return buffer.getvalue()


def _fill_from_template(args: Payload, runtime_context: Payload | None) -> Payload | None:
    template_id = str(args.get("template_id") or "").strip()
    template_name = str(args.get("template_name") or args.get("template") or "").strip()
    if not template_id and not template_name:
        return None
    from app.domain.shared_services.kitten_ai_document.template_fill import (
        fill_document_from_template,
    )

    tenant_raw = (runtime_context or {}).get("tenant_id")
    try:
        filled = fill_document_from_template(
            template_id=template_id or None,
            template_name=template_name or None,
            rows=args.get("rows") if isinstance(args.get("rows"), list) else None,
            values=args.get("values") if isinstance(args.get("values"), dict) else None,
            replacements=args.get("replacements")
            if isinstance(args.get("replacements"), dict)
            else None,
            file_path=str(args.get("file_path") or args.get("source_file") or "").strip() or None,
            sheet_name=str(args.get("sheet_name") or "").strip() or None,
            field_mapping=args.get("field_mapping")
            if isinstance(args.get("field_mapping"), dict)
            else None,
            output_name=str(args.get("output_name") or "").strip() or None,
            tenant_id=int(str(tenant_raw)) if str(tenant_raw or "").isdigit() else None,
            workspace_root=str((runtime_context or {}).get("workspace_root") or "") or None,
            runtime_context=runtime_context,
        )
    except ValueError as error:
        return {"success": False, "error": "template_fill_failed", "message": str(error)}
    output_format = str(filled.get("output_format") or "xlsx")
    return {
        "success": True,
        "message": f"已按模板《{filled['template_name']}》写入 {filled['row_count']} 行真实数据。",
        "file_name": filled["file_name"],
        "output_format": output_format,
        "content": filled["content"],
        "template": {
            "template_id": filled.get("template_id"),
            "template_name": filled.get("template_name"),
            "template_type": filled.get("template_type"),
            "output_format": output_format,
            "row_count": filled.get("row_count"),
            "field_mapping": filled.get("field_mapping"),
            "unmapped_labels": filled.get("unmapped_labels"),
            "unfilled_placeholders": filled.get("unfilled_placeholders") or [],
        },
    }


def generate_office_document(
    args: Payload,
    generate: Callable[[str, Literal["docx", "xlsx"]], tuple[bytes, str]],
    store: Callable[[bytes, str, str], str],
    *,
    runtime_context: Payload | None = None,
) -> Payload:
    from app.domain.office_draft import DRAFT

    if DRAFT in args:
        from app.infrastructure.xiaox.office_drafts import publish_approved_draft

        return publish_approved_draft(args, runtime_context or {})
    template_result = _fill_from_template(args, runtime_context)
    if template_result is not None:
        if not template_result.get("success"):
            return template_result
        content = template_result.pop("content")
        output_format = str(template_result.get("output_format") or "xlsx")
        return _store_result(
            content,
            str(template_result["file_name"]),
            output_format,
            str(args.get("user_request") or "").strip(),
            store,
            {"generator": "generate_office_document:template_fill", **template_result["template"]},
            runtime_context=runtime_context,
        )

    request = str(
        args.get("user_request")
        or args.get("prompt")
        or args.get("request")
        or args.get("message")
        or ""
    ).strip()
    rows = args.get("rows") if isinstance(args.get("rows"), list) else []
    values = args.get("values") if isinstance(args.get("values"), dict) else {}
    raw_format = str(args.get("output_format") or ("xlsx" if rows or values else "docx")).lower().strip()
    output_format: Literal["docx", "xlsx"] = "xlsx" if raw_format == "xlsx" else "docx"
    if rows or values:
        stem = Path(str(args.get("output_name") or "").strip()).stem or "业务明细表"
        name = f"{stem}.{output_format}"
        content = _render_table_document(rows, values, output_format, stem)
        return _store_result(
            content,
            name,
            output_format,
            request or f"结构化业务数据（{len(rows)} 行明细）",
            store,
            {"output_format": output_format, "row_count": len(rows)},
            runtime_context=runtime_context,
        )
    if not request:
        return {"success": False, "error": "missing_user_request"}
    content, name = generate(request, output_format)
    return _store_result(
        content,
        name,
        output_format,
        request,
        store,
        {"output_format": output_format},
        runtime_context=runtime_context,
    )


def _store_result(
    content: bytes,
    name: str,
    output_format: str,
    summary: str,
    store: Callable[[bytes, str, str], str],
    metadata_extra: Payload | None = None,
    *,
    runtime_context: Payload | None = None,
) -> Payload:
    context = runtime_context or {}
    published = None
    if context.get("run_id"):
        from app.application.agent_orchestrator.artifact_files import store_scoped_run_file

        published = store_scoped_run_file(content, name=name, context=context)
    mime = (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        if output_format == "xlsx"
        else "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    )
    token = store(content, name, mime)
    url = published["uri"] if published is not None else f"/api/ai/kitten/document/pickup/{token}"
    metadata = {"pickup_token": token, "generator": "generate_office_document"}
    if metadata_extra:
        metadata.update(metadata_extra)
    artifact = {
        "artifact_type": "office_document",
        "name": name,
        "source": "generate_office_document",
        "uri": url,
        "mime_type": mime,
        "summary": summary[:500],
        "preview": {
            "file_name": name,
            "download_url": url,
            "output_format": output_format,
        },
        "metadata": metadata,
    }
    if published is not None:
        artifact.update(published, artifact_type="office_document")
        artifact["metadata"] = {**metadata, **published["metadata"]}
    return {
        "success": True,
        "message": (
            f"已生成《{name}》。可在原任务中重新下载此版本。"
            if published is not None
            else f"已生成《{name}》。请让用户在浏览器打开以下路径下载（一次性有效，勿泄露 token）："
        ),
        "pickup_token": token,
        "file_name": name,
        "download_url": url,
        "artifacts": [artifact],
        "assistant_hint": "将 download_url 原样写入回复（可做成 Markdown 链接）；不要再次调用 generate_office_document，除非用户明确要求重新生成。",
    }
