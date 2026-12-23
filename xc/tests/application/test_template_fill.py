"""模板填充：只用源数据写入租户模板，不编造行列。"""

from __future__ import annotations

from io import BytesIO

import openpyxl
import pytest


def _make_template(path: str) -> None:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "生产打印单"
    ws["A1"] = "生产单"
    ws.merge_cells("A1:D2")
    ws["A4"] = "原材料编号"
    ws["B4"] = "原料数量（KG)"
    ws["C4"] = "工艺流程"
    ws["D4"] = "备注"
    ws.merge_cells("C5:C25")
    ws.merge_cells("D5:D25")
    ws["A26"] = "配方总量（KG)："
    ws["C26"] = "包装重量（KG)："
    wb.save(path)


def _make_source(path: str) -> None:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "宗南"
    ws.append(["成都国圣工业有限公司（五星花）送货单"])
    ws.append([])
    ws.append(["产 品 型 号", "产 品 名 称", "数量/件", "规格/KG", "数量/KG", "单价/元", "备注"])
    ws.append(["6821AA\n", "PE白底漆", 1, 600, 600, 9, None])
    ws.append(["5559B", "PU净味七分光米白色漆", 2, 26, 52, 18.5, "加急"])
    ws.append(["合计", None, 3, None, 652, None, None])
    ws.append(["大 写 人 民 币", None, None, None, None, None, None])
    ws.append(["销售协议", None, None, None, None, None, None])
    wb.save(path)


def _patch_template(monkeypatch, template_path: str) -> None:
    from app.domain.shared_services.kitten_ai_document import template_fill

    monkeypatch.setattr(
        template_fill,
        "_resolve_template",
        lambda template_id, template_name, tenant_id: {
            "id": "db:46",
            "name": "生产打印单",
            "path": template_path,
        },
    )


def test_fill_uses_source_rows_and_skips_total(tmp_path, monkeypatch):
    from app.domain.shared_services.kitten_ai_document.template_fill import (
        fill_document_from_template,
    )

    template_path = str(tmp_path / "template.xlsx")
    source_path = str(tmp_path / "source.xlsx")
    _make_template(template_path)
    _make_source(source_path)
    _patch_template(monkeypatch, template_path)

    result = fill_document_from_template(
        template_name="生产打印单", file_path=source_path, tenant_id=1
    )

    assert result["row_count"] == 2
    assert result["skipped_rows"] == 0
    assert result["field_mapping"]["原材料编号"] == "产 品 型 号"
    assert result["field_mapping"]["原料数量（KG)"] == "数量/KG"
    assert result["field_mapping"]["备注"] == "备注"
    assert result["unmapped_labels"] == ["工艺流程"]

    wb = openpyxl.load_workbook(BytesIO(result["content"]))
    ws = wb.active
    assert ws["A5"].value == "6821AA\n"
    assert ws["B5"].value == 600
    assert ws["A6"].value == "5559B"
    assert ws["B6"].value == 52
    assert ws["D5"].value == "加急"  # 纵向合并的备注块取第一个非空值
    assert ws["A7"].value is None
    assert all("大写" not in str(ws.cell(row, 1).value or "") for row in range(5, 20))
    assert all("销售协议" not in str(ws.cell(row, 1).value or "") for row in range(5, 20))


def test_fill_requires_data_source(tmp_path, monkeypatch):
    from app.domain.shared_services.kitten_ai_document.template_fill import (
        fill_document_from_template,
    )

    template_path = str(tmp_path / "template.xlsx")
    _make_template(template_path)
    _patch_template(monkeypatch, template_path)

    with pytest.raises(ValueError, match="缺少数据来源"):
        fill_document_from_template(template_name="生产打印单", tenant_id=1)


def test_fill_accepts_inline_rows(tmp_path, monkeypatch):
    from app.domain.shared_services.kitten_ai_document.template_fill import (
        fill_document_from_template,
    )

    template_path = str(tmp_path / "template.xlsx")
    _make_template(template_path)
    _patch_template(monkeypatch, template_path)

    result = fill_document_from_template(
        template_name="生产打印单",
        rows=[{"产品型号": "0018#", "数量/KG": 25}],
        tenant_id=1,
    )
    wb = openpyxl.load_workbook(BytesIO(result["content"]))
    assert wb.active["A5"].value == "0018#"
    assert wb.active["B5"].value == 25


def _make_word_template(path: str) -> None:
    import docx

    document = docx.Document()
    document.add_paragraph("送 货 单")
    document.add_paragraph("客户：{{客户名称}}  截止日期：{{截止日期}}")
    table = document.add_table(rows=1, cols=4)
    for index, header in enumerate(["产品型号", "产品名称", "数量/KG", "备注"]):
        table.rows[0].cells[index].text = header
    sample = table.add_row()
    for index, value in enumerate(["OLD", "旧数据", "999", "旧备注"]):
        sample.cells[index].text = value
    footer = table.add_row()
    footer.cells[0].text = "合计"
    footer.cells[2].text = "9999"
    document.add_paragraph("制单：{{制单人}}")
    document.save(path)


def test_word_template_fill_rows_values_and_keeps_layout(tmp_path, monkeypatch):
    import docx

    from app.domain.shared_services.kitten_ai_document.template_fill import (
        fill_document_from_template,
    )

    template_path = str(tmp_path / "template.docx")
    _make_word_template(template_path)
    _patch_template(monkeypatch, template_path)

    result = fill_document_from_template(
        template_name="送货模板",
        rows=[
            {"产品型号": "6821AA", "产品名称": "PE白底漆", "数量/KG": 600, "备注": "加急"},
            {"产品型号": "5559B", "产品名称": "PU漆", "数量/KG": 52},
        ],
        values={"客户名称": "成都国圣", "截止日期": "2026-10-31", "制单人": "张三"},
        replacements={"送 货 单": "出 货 单"},
        tenant_id=1,
    )

    assert result["output_format"] == "docx"
    assert result["template_type"] == "word"
    assert result["file_name"].endswith(".docx")
    assert result["row_count"] == 2
    assert result["unfilled_placeholders"] == []

    document = docx.Document(BytesIO(result["content"]))
    texts = [paragraph.text for paragraph in document.paragraphs]
    assert "出 货 单" in texts
    assert "客户：成都国圣  截止日期：2026-10-31" in texts
    assert "制单：张三" in texts
    rows = [[cell.text for cell in row.cells] for row in document.tables[0].rows]
    assert rows[0] == ["产品型号", "产品名称", "数量/KG", "备注"]
    assert rows[1] == ["6821AA", "PE白底漆", "600", "加急"]
    assert rows[2][:3] == ["5559B", "PU漆", "52"]
    assert rows[-1][0] == "合计"
    assert rows[-1][2] == ""


def test_word_template_fill_from_excel_source(tmp_path, monkeypatch):
    import docx

    from app.domain.shared_services.kitten_ai_document.template_fill import (
        fill_document_from_template,
    )

    template_path = str(tmp_path / "template.docx")
    source_path = str(tmp_path / "source.xlsx")
    _make_word_template(template_path)
    _make_source(source_path)
    _patch_template(monkeypatch, template_path)

    result = fill_document_from_template(
        template_name="送货模板",
        file_path=source_path,
        values={"客户名称": "成都国圣", "截止日期": "2026-10-31", "制单人": "张三"},
        tenant_id=1,
    )

    assert result["row_count"] == 2
    assert result["field_mapping"]["产品型号"] == "产 品 型 号"
    document = docx.Document(BytesIO(result["content"]))
    rows = [[cell.text for cell in row.cells] for row in document.tables[0].rows]
    assert rows[1][0] == "6821AA\n"
    assert rows[1][2] == "600"
    assert rows[2][0] == "5559B"


def test_word_placeholder_only_template_uses_values(tmp_path, monkeypatch):
    import docx

    from app.domain.shared_services.kitten_ai_document.template_fill import (
        fill_document_from_template,
    )

    template_path = str(tmp_path / "letter.docx")
    document = docx.Document()
    document.add_paragraph("兹证明 {{单位名称}} 截至 {{截止日}} 共欠款 {{金额}} 元。")
    document.save(template_path)
    _patch_template(monkeypatch, template_path)

    result = fill_document_from_template(
        template_name="欠款证明",
        values={"单位名称": "甲公司", "截止日": "2026-10-31", "金额": 100},
        tenant_id=1,
    )
    assert result["output_format"] == "docx"
    filled = docx.Document(BytesIO(result["content"]))
    assert filled.paragraphs[0].text == "兹证明 甲公司 截至 2026-10-31 共欠款 100 元。"


def test_document_template_list_filters_and_tenant(monkeypatch):
    from app.application.agent_orchestrator.tool_spec import _special_permission
    from app.domain.shared_services.tools_workflow_shipments_docs_ops import (
        _registered_router_document_template,
    )

    seen: dict[str, object] = {}

    class _Service:
        def get_templates(self, tenant_id=None):
            seen["tenant"] = tenant_id
            return {
                "templates": [
                    {
                        "id": "db:1",
                        "name": "客户对账单",
                        "category": "word",
                        "template_type": "Word",
                        "business_scope": "对账",
                        "path": "/tmp/对账单.docx",
                        "fields": [{"label": "欠款年月"}, {"label": "欠款金额/元"}],
                        "preview_data": {"placeholders": []},
                    },
                    {
                        "id": "db:2",
                        "name": "出货单",
                        "category": "excel",
                        "template_type": "Excel",
                        "path": "/tmp/出货单.xlsx",
                        "fields": [],
                    },
                ]
            }

    monkeypatch.setattr(
        "app.application.get_template_app_service", lambda: _Service(), raising=False
    )
    out = _registered_router_document_template(
        "list", {"category": "word", "query": "对账单"}, {"tenant_id": "7"}, "normal", ""
    )
    assert seen["tenant"] == 7
    assert out["success"] is True
    assert out["count"] == 1
    assert out["templates"][0]["name"] == "客户对账单"
    assert out["templates"][0]["file_format"] == "docx"
    assert out["templates"][0]["fields"] == ["欠款年月", "欠款金额/元"]
    assert out["http_status_code"] == 200
    assert _special_permission("document_template", "list") == "elt.read"
    assert _special_permission("document_template", "ingest") == "elt.template.manage"


def test_template_preview_list_uses_runtime_tenant(monkeypatch):
    from app.domain.shared_services import tools_workflow_workspace as module

    seen: dict[str, object] = {}

    class _Service:
        def get_templates(self, tenant_id=None):
            seen["tenant"] = tenant_id
            return {"templates": [{"id": "db:46", "name": "生产打印单"}]}

    monkeypatch.setattr(
        "app.application.get_template_app_service", lambda: _Service(), raising=False
    )
    out = module._registered_router_template_preview("list", {}, {"tenant_id": "1"}, "normal", "")
    assert seen["tenant"] == 1
    assert out["count"] == 1
    assert out["templates"][0]["id"] == "db:46"
