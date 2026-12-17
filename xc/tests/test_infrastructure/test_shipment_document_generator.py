"""
基础设施层测试
"""

from unittest.mock import MagicMock, patch

import pytest

from app.infrastructure.documents.shipment_document_generator_impl import (
    LegacyShipmentDocumentGenerator,
)


class TestLegacyShipmentDocumentGenerator:
    """发货单文档生成器测试"""

    @patch.object(LegacyShipmentDocumentGenerator, "_load_products_from_main_db", return_value=[])
    @patch(
        "app.infrastructure.documents.shipment_document_generator_impl.prepare_parsed_products",
        return_value=[{"name": "测试产品", "quantity": 1}],
    )
    @patch("app.infrastructure.documents.shipment_document_generator_impl.resolve_purchase_unit")
    @patch("app.infrastructure.documents.shipment_workbook.ShipmentDocumentGenerator")
    def test_generate_success(
        self, workbook_generator, mock_resolve, _mock_prepare, _mock_products_db, tmp_path
    ):
        resolved = MagicMock()
        resolved.unit_name = "测试单位"
        resolved.contact_person = "张三"
        resolved.contact_phone = "13800138000"
        resolved.address = "地址"
        resolved.id = 1
        mock_resolve.return_value = resolved

        fake_doc = MagicMock()
        fake_doc.to_dict.return_value = {
            "filename": "test.xlsx",
            "filepath": "/tmp/test.xlsx",
            "order_number": "ORD1",
            "total_amount": 100.0,
            "total_quantity": 60.0,
        }
        workbook_generator.return_value.generate_document.return_value = fake_doc

        gen = LegacyShipmentDocumentGenerator()
        with patch(
            "app.infrastructure.documents.shipment_document_generator_impl.get_resource_path",
            return_value=str(tmp_path / "labels"),
        ):
            result = gen.generate(unit_name="测试单位", products=[])

        assert result["success"] is True
        assert workbook_generator.call_args.kwargs["output_dir"] == gen.output_dir

    @patch("app.infrastructure.documents.shipment_document_generator_impl.resolve_purchase_unit")
    def test_generate_unit_not_found(self, mock_resolve):
        mock_resolve.return_value = None
        gen = LegacyShipmentDocumentGenerator()
        result = gen.generate(unit_name="未知单位", products=[])
        assert result["success"] is False


def test_host_writes_workbook_from_template_data_without_importing_resource_code(
    tmp_path, monkeypatch
):
    from openpyxl import Workbook, load_workbook

    from app.infrastructure.documents import shipment_document_generator_impl as adapter
    from app.infrastructure.documents import shipment_workbook
    from app.infrastructure.lookups.purchase_unit_resolver import ResolvedPurchaseUnit

    assets = tmp_path / "assets"
    templates = assets / "templates"
    templates.mkdir(parents=True)
    (assets / "shipment_document.py").write_text(
        "raise AssertionError('resource file was executed')"
    )
    template = Workbook()
    template.active.title = "客户送货单"
    template.active["A1"] = "客户原模板"
    template.save(templates / "customer.xlsx")
    template.close()
    monkeypatch.setattr(
        "app.utils.path_io.path_utils.get_resource_path", lambda *parts: str(assets)
    )
    monkeypatch.setattr(shipment_workbook.ShipmentDocumentGenerator, "SCRIPT_DIR", str(assets))
    monkeypatch.setattr(adapter, "get_shipment_output_dir", lambda: str(tmp_path / "outputs"))
    monkeypatch.setattr(
        adapter, "resolve_purchase_unit", lambda _: ResolvedPurchaseUnit(1, "客户", "", "", "")
    )
    monkeypatch.setattr(
        LegacyShipmentDocumentGenerator, "_load_products_from_main_db", lambda self: []
    )

    result = LegacyShipmentDocumentGenerator().generate(
        unit_name="客户",
        products=[{"name": "商品", "quantity_tins": 2, "tin_spec": 10, "unit_price": 5}],
        date="2026-12-06",
        template_name="customer.xlsx",
        order_number="26-12-00001A",
    )

    assert result["success"] and result["order_number"] == "26-12-00001A"
    assert result["total_quantity"] == 20
    workbook = load_workbook(result["file_path"])
    try:
        assert workbook.sheetnames == ["客户送货单"]
        assert workbook.active["A1"].value == "客户原模板"
        assert "26-12-00001A" in workbook.active["A2"].value
    finally:
        workbook.close()



def test_fixed_customer_template_never_overwrites_detail_with_totals(tmp_path, monkeypatch):
    from openpyxl import Workbook, load_workbook

    from app.infrastructure.documents.shipment_workbook import ShipmentDocumentGenerator

    path = tmp_path / "customer.xlsx"
    output = tmp_path / "outputs"
    workbook = Workbook()
    worksheet = workbook.active
    worksheet["G3"] = "数量/KG"
    worksheet.merge_cells("A15:D15")
    worksheet.merge_cells("D16:I16")
    workbook.save(path)
    workbook.close()
    generator = ShipmentDocumentGenerator(output_dir=str(output))
    monkeypatch.setattr(generator, "_find_template", lambda _: str(path))
    rows = [
        dict(model_number=f"规格{i:02}", name=f"货品{i:02}", quantity_tins=i,
             tin_spec=2, quantity_kg=2 * i, unit_price=3, amount=6 * i)
        for i in range(1, 14)
    ]

    def build(count):
        return generator.generate_document(
            "", {"products": rows[:count], "date": "2026-12-18"},
            custom_order_number=f"TEST-{count}",
        )

    doc = build(11)
    actual = load_workbook(doc.filepath)
    try:
        sheet = actual.active
        assert [sheet.cell(14, c).value for c in (1, 4, 5, 7, 9)] == [
            "规格11", "货品11", 11, 22, 66
        ]
        assert [sheet.cell(15, c).value for c in (1, 5, 7)] == ["合计", 66, 132]
        assert sheet["D16"].value == 396
    finally:
        actual.close()
    before = set(output.iterdir())
    for count in (12, 13):
        with pytest.raises(ValueError, match=f"收到 {count} 条"):
            build(count)
        assert set(output.iterdir()) == before
