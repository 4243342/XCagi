"""Workflow composition and the retained spreadsheet analysis contract."""

import json
import os
import tempfile
from unittest.mock import patch

import pytest


class TestParseExcelHeaderRow1based:
    def test_valid_integer(self):
        from app.application.tools.workflow import _parse_excel_header_row_1based

        assert _parse_excel_header_row_1based({"header_row": 3}) == 3

    def test_string_integer(self):
        from app.application.tools.workflow import _parse_excel_header_row_1based

        assert _parse_excel_header_row_1based({"header_row": "5"}) == 5

    def test_header_row_index_fallback(self):
        from app.application.tools.workflow import _parse_excel_header_row_1based

        assert _parse_excel_header_row_1based({"header_row_index": 2}) == 2

    def test_none(self):
        from app.application.tools.workflow import _parse_excel_header_row_1based

        assert _parse_excel_header_row_1based({"header_row": None}) is None

    def test_empty_string(self):
        from app.application.tools.workflow import _parse_excel_header_row_1based

        assert _parse_excel_header_row_1based({"header_row": ""}) is None

    def test_zero_rejected(self):
        from app.application.tools.workflow import _parse_excel_header_row_1based

        assert _parse_excel_header_row_1based({"header_row": 0}) is None

    def test_invalid_string(self):
        from app.application.tools.workflow import _parse_excel_header_row_1based

        assert _parse_excel_header_row_1based({"header_row": "abc"}) is None


class TestExecuteWorkflowTool:
    def test_unknown_tool(self):
        from app.application.tools.workflow import execute_workflow_tool

        result = json.loads(execute_workflow_tool("nonexistent_tool", {}))
        assert result["success"] is False
        assert "unknown_tool" in result.get("error", "")

    def test_excel_chart_recommend(self):
        from app.application.tools.workflow import execute_workflow_tool

        result = json.loads(execute_workflow_tool("excel_chart_recommend", {}))
        assert result["error_code"] == "unknown_tool"
        assert result["execution_status"] == "not_started"

    def test_excel_analysis_missing_path(self):
        from app.application.tools.workflow import execute_workflow_tool

        result = json.loads(execute_workflow_tool("excel_analysis", {"action": "read"}))
        assert result["success"] is False

    def test_generate_office_document_missing_request(self):
        from app.application.tools.workflow import execute_workflow_tool

        result = json.loads(
            execute_workflow_tool("generate_office_document", {"output_format": "docx"})
        )
        assert result["success"] is False

    def test_generate_office_document_word_template_uses_docx_artifact(self, tmp_path, monkeypatch):
        import docx

        from app.application.tools.workflow_tools import documents
        from app.domain.shared_services.kitten_ai_document import template_fill

        document = docx.Document()
        document.add_paragraph("对 账 单")
        table = document.add_table(rows=1, cols=2)
        table.rows[0].cells[0].text = "欠款年月"
        table.rows[0].cells[1].text = "欠款金额/元"
        template_path = str(tmp_path / "statement.docx")
        document.save(template_path)
        monkeypatch.setattr(
            template_fill,
            "_resolve_template",
            lambda template_id, template_name, tenant_id: {
                "id": "db:1",
                "name": "客户对账单",
                "path": template_path,
            },
        )
        seen: dict[str, str] = {}

        def _store(content: bytes, name: str, mime: str) -> str:
            seen.update(name=name, mime=mime, size=str(len(content)))
            return "token-1"

        result = documents.generate_office_document(
            {
                "template_id": "db:1",
                "rows": [{"欠款年月": "2026-10", "欠款金额/元": 100}],
                "user_request": "生成对账单",
            },
            lambda request, output_format: (b"", "unused.docx"),
            _store,
            runtime_context={"tenant_id": 1},
        )

        assert result["success"] is True
        assert result["artifacts"][0]["preview"]["output_format"] == "docx"
        assert seen["mime"] == (
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        )
        assert seen["name"].endswith(".docx")
        assert int(seen["size"]) > 0

    def test_string_args_parsed(self):
        from app.application.tools.workflow import execute_workflow_tool

        result = json.loads(execute_workflow_tool("excel_chart_recommend", "{}"))
        assert result["error_code"] == "unknown_tool"
        assert result["execution_status"] == "not_started"

    def test_invalid_string_args(self):
        from app.application.tools.workflow import execute_workflow_tool

        result = json.loads(execute_workflow_tool("excel_chart_recommend", "not json"))
        assert result["error_code"] == "unknown_tool"
        assert result["execution_status"] == "not_started"


class TestHandleExcelAnalysis:
    def test_missing_file_path(self):
        from app.application.tools.workflow import handle_excel_analysis

        result = handle_excel_analysis({"action": "read"})
        assert result["success"] is False
        assert "file_path" in result["error"]

    def test_unsupported_action(self, tmp_path):
        from openpyxl import Workbook

        from app.application.tools.workflow import handle_excel_analysis

        path = tmp_path / "sample.xlsx"
        workbook = Workbook()
        workbook.active.append(["a"])
        workbook.active.append([1])
        workbook.save(path)
        workbook.close()
        result = handle_excel_analysis(
            {"file_path": str(path), "action": "unknown_action"}, workspace_root=str(tmp_path)
        )
        assert result["success"] is False
        assert "unsupported_action" in result["error"]


def test_excel_query_reports_original_rows_after_filter_and_aggregation(tmp_path):
    from openpyxl import Workbook

    from app.application.tools.workflow import handle_excel_analysis
    from app.infrastructure.excel.pandas_translator import LLMPandasTranslator

    path = tmp_path / "sample.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "出货"
    for row in (["标题"], ["数量", "金额"], [3, 800], [1, 100], [4, 900]):
        sheet.append(row)
    workbook.save(path)
    args = {"action": "query", "file_path": str(path), "header_row": 2}
    with patch.object(
        LLMPandasTranslator,
        "translate",
        return_value=json.dumps(
            {
                "query_expression": "c0 > 2",
                "metrics": [{"column": "金额", "op": "sum"}],
            }
        ),
    ):
        result = handle_excel_analysis({**args, "question": "数量超过两件的金额合计"})
    assert result["success"], result
    assert result["sheet_name"] == "出货"
    assert result["records"] == [{"金额_sum": 1700}]
    assert result["source_rows"] == {
        "row_ranges": [[3, 3], [5, 5]],
        "row_ranges_truncated": False,
        "source_row_count": 2,
    }
