"""Generated direct_python employee entrypoint."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
from pathlib import Path
from typing import Any, Dict

from app.mod_sdk.errors import BOUNDARY_ERRORS
from app.mod_sdk.file_employee_support import FileEmployeeSupport

EMPLOYEE_ID = "excel-generate-employee"
EMPLOYEE_LABEL = "Excel 生成员"
DESC = (
    "Excel 数据表生成员工：支持上传 .json/.txt/.xlsx 文件或直接传 table_json（含 sheets 或 columns/rows）、"
    "顶层 rows/columns/sheets 或 user_query，用 openpyxl 写出扁平 .xlsx 数据表（返回顶层 output_path），禁止编造数据；"
    "按企业单据模板套打（如生产单/对账单）请直接调用 generate_office_document（template_id + rows/values），无需走本员工。"
)
SYSTEM_PROMPT = (
    "你是 Excel 生成员，负责把真实 JSON 表格数据（table_json/rows/sheets 或输入文件）写成 .xlsx 数据表并返回 output_path；"
    "按模板套打单据请改用 generate_office_document。"
)
RULE_SPEC = {
    "brief": DESC.rstrip("。") + "。",
    "mode": "direct_python_file_transform",
    "accepted_extensions": [".json", ".txt"],
    "default_action": "convert",
    "default_output_relpath": "outputs/output.xlsx",
    "runtime_kind": "excel_generate",
    "output_schema": ["sheets", "columns", "rows", "sheet_count", "meta"],
    "requirements": [
        'Use direct_python only; handlers must be ["direct_python"].',
        "Accept input file or inline payload.table_json / rows / columns / sheets / user_query; write real .xlsx via openpyxl.",
        "Accept Excel 读取员 workbook.json by flattening row_records/cells into sheet rows.",
        "Template-based 单据（生产单/对账单套打）走 generate_office_document，不走本员工扁平表转换。",
        "Never fabricate rows when inputs/ is empty and payload has no table.",
        "Return {ok, summary, items, warnings, error, meta, output_path}.",
    ],
    "pack_id": "excel-generate-employee",
}


_file_support = FileEmployeeSupport(__file__, RULE_SPEC)
_ok = _file_support._ok
_err = _file_support._err
_summary = _file_support._summary
_pack_root = _file_support._pack_root
_workspace_root = _file_support._workspace_root
_resolve_input = _file_support._resolve_input
_resolve_output = _file_support._resolve_output
_resolve_template = _file_support._resolve_template


async def run(payload: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    payload = dict(payload or {})
    ctx = dict(ctx or {})
    action = (
        str(payload.get("action") or RULE_SPEC.get("default_action") or "convert").strip().lower()
    )
    if action in ("help", "说明", "status"):
        return _ok(
            {"employee": EMPLOYEE_LABEL, "rule_spec": RULE_SPEC},
            meta={"handler": "direct_python", "action": "help"},
        )
    if action not in ("convert", "upload", "转换", ""):
        return _err(
            f"不支持的 action：{action}", meta={"handler": "direct_python", "action": action}
        )
    try:
        vendor_dir = _pack_root() / "vendor"
        if str(vendor_dir) not in sys.path:
            sys.path.insert(0, str(vendor_dir))
        from excel_generate.convert import convert_file

        try:
            src = _resolve_input(payload, ctx)
        except FileNotFoundError:
            src = None
        out = _resolve_output(payload, ctx)
        template = _resolve_template(payload, ctx)
        if src is None:
            inline = payload.get("table_json")
            if not (isinstance(inline, dict) and inline):
                inline = {
                    key: payload[key]
                    for key in ("sheets", "columns", "rows", "sheet")
                    if payload.get(key)
                }
            text_query = str(
                payload.get("user_query")
                or payload.get("plain_text")
                or payload.get("user_request")
                or ""
            ).strip()
            if not inline and not text_query:
                return _err(
                    "缺少 file_path 或内联数据：请提供输入文件或 table_json/rows/user_query。",
                    meta={"handler": "direct_python", "action": "convert"},
                )
            spec_data: Dict[str, Any] = inline if inline else {"user_query": text_query}
            if inline:
                payload.setdefault("table_json", inline)
            else:
                payload.setdefault("user_query", text_query)
            seed = hashlib.sha256(
                json.dumps(spec_data, ensure_ascii=False, sort_keys=True).encode("utf-8")
            ).hexdigest()[:12]
            if not payload.get("output_relpath") and not payload.get("output_path"):
                out = out.with_name(f"output_{seed}.xlsx")
            src = (
                Path(str(ctx.get("workspace_root") or out.parent)).resolve()
                / ".xcagi"
                / "employee-inputs"
                / f"{EMPLOYEE_ID}-{seed}.json"
            )
            src.parent.mkdir(parents=True, exist_ok=True)
            src.write_text(json.dumps(spec_data, ensure_ascii=False), encoding="utf-8")
        result = convert_file(
            src, out, template_path=template, payload=payload, ctx=ctx, rule_spec=RULE_SPEC
        )
        if asyncio.iscoroutine(result):
            result = await result
        if isinstance(result, dict):
            result.setdefault("output_path", str(out))
            result.setdefault("template_path", str(template or ""))
        else:
            result = {
                "output_path": str(out),
                "template_path": str(template or ""),
                "result": result,
            }
        if not out.is_file():
            return _err(
                f"转换未生成输出文件：{out}", meta={"handler": "direct_python", "action": "convert"}
            )
        normalized = _ok(
            result,
            meta={"handler": "direct_python", "action": "convert", "runtime": "generated_python"},
        )
        return {
            "ok": normalized["ok"],
            "summary": normalized["summary"],
            "items": normalized["items"],
            "warnings": normalized["warnings"],
            "error": normalized["error"],
            "meta": normalized["meta"],
            "output_path": str(out),
        }
    except BOUNDARY_ERRORS as exc:
        return _err(
            str(exc),
            warnings=["请检查输入文件、模板文件和题目规则是否匹配。"],
            meta={"handler": "direct_python", "action": "convert", "runtime": "generated_python"},
        )
