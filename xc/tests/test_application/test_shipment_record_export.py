"""Shipment record export formats, template validation and status filters."""

from __future__ import annotations

from datetime import datetime
from unittest.mock import MagicMock, patch

from app.application.shipment_app_service import ShipmentApplicationService
from tests.test_application.test_shipment_app_service import (
    DummyRecordQuery,
    DummyRepository,
)
from tests.test_application.test_shipment_app_service import (
    _noop_shipment_hooks as _noop_shipment_hooks,
)


def _assert_shared_export_status_filter_printed_0(
    self, tmp_path, _shared_literal_0, _shared_literal_1
):
    rq = DummyRecordQuery(
        data=[
            {
                "id": 1,
                "status": "printed",
                "purchase_unit": "",
                "product_name": "",
                "model_number": "",
                "quantity_kg": 0,
                "quantity_tins": 0,
                "tin_spec": "",
                "unit_price": 0,
                "amount": 0,
                "created_at": None,
                "printed_at": None,
                "printer_name": "",
            },
            {
                "id": 2,
                "status": _shared_literal_1,
                "purchase_unit": "",
                "product_name": "",
                "model_number": "",
                "quantity_kg": 0,
                "quantity_tins": 0,
                "tin_spec": "",
                "unit_price": 0,
                "amount": 0,
                "created_at": None,
                "printed_at": None,
                "printer_name": "",
            },
        ]
    )
    with patch("app.utils.path_io.path_utils.get_data_dir", return_value=str(tmp_path)):
        svc = ShipmentApplicationService(repository=DummyRepository(), record_query=rq)
        result = svc.export_shipment_records(status_filter=_shared_literal_0)
        assert result["success"] is True
        assert result["count"] == 1


def _assert_shared_export_status_filter_chinese_printed_1(
    self, tmp_path, _shared_literal_0, _shared_literal_1
):
    rq = DummyRecordQuery(
        data=[
            {
                "id": 1,
                "status": _shared_literal_1,
                "purchase_unit": "",
                "product_name": "",
                "model_number": "",
                "quantity_kg": 0,
                "quantity_tins": 0,
                "tin_spec": "",
                "unit_price": 0,
                "amount": 0,
                "created_at": None,
                "printed_at": None,
                "printer_name": "",
            }
        ]
    )
    with patch("app.utils.path_io.path_utils.get_data_dir", return_value=str(tmp_path)):
        svc = ShipmentApplicationService(repository=DummyRepository(), record_query=rq)
        result = svc.export_shipment_records(status_filter=_shared_literal_0)
        assert result["success"] is True
        assert result["count"] == 1


class TestExportShipmentRecords:
    def test_export_without_template(self, tmp_path):
        rq = DummyRecordQuery(
            data=[
                {
                    "id": 1,
                    "purchase_unit": "单位A",
                    "product_name": "产品A",
                    "model_number": "M1",
                    "quantity_kg": 100,
                    "quantity_tins": 5,
                    "tin_spec": "20kg",
                    "unit_price": 10,
                    "amount": 1000,
                    "status": "pending",
                    "created_at": datetime(2026, 1, 1),
                    "printed_at": None,
                    "printer_name": "",
                }
            ]
        )
        with patch("app.utils.path_io.path_utils.get_data_dir", return_value=str(tmp_path)):
            svc = ShipmentApplicationService(repository=DummyRepository(), record_query=rq)
            result = svc.export_shipment_records()
            assert result["success"] is True
            assert result["count"] == 1
            assert result["file_path"].endswith(".xlsx")

    def test_export_with_unit_name(self, tmp_path):
        rq = DummyRecordQuery(
            data=[
                {
                    "id": 1,
                    "purchase_unit": "单位A",
                    "product_name": "产品A",
                    "model_number": "M1",
                    "quantity_kg": 100,
                    "quantity_tins": 5,
                    "tin_spec": "20kg",
                    "unit_price": 10,
                    "amount": 1000,
                    "status": "pending",
                    "created_at": None,
                    "printed_at": None,
                    "printer_name": "",
                },
            ]
        )
        with patch("app.utils.path_io.path_utils.get_data_dir", return_value=str(tmp_path)):
            svc = ShipmentApplicationService(repository=DummyRepository(), record_query=rq)
            result = svc.export_shipment_records(unit_name="单位A")
            assert result["success"] is True

    def test_export_status_filter_printed(self, tmp_path):
        return _assert_shared_export_status_filter_printed_0(self, tmp_path, "printed", "pending")

    def test_export_status_filter_pending(self, tmp_path):
        return _assert_shared_export_status_filter_printed_0(self, tmp_path, "pending", "")

    def test_export_template_not_found(self, tmp_path):
        rq = DummyRecordQuery(data=[{"id": 1}])
        mock_template_svc = MagicMock()
        mock_template_svc.get_templates.return_value = {"templates": []}

        with (
            patch("app.utils.path_io.path_utils.get_data_dir", return_value=str(tmp_path)),
            patch("app.application.get_template_app_service", return_value=mock_template_svc),
        ):
            svc = ShipmentApplicationService(repository=DummyRepository(), record_query=rq)
            result = svc.export_shipment_records(template_id="99")
            assert result["success"] is False
            assert "模板不存在" in result["message"]

    def test_export_template_wrong_scope(self, tmp_path):
        rq = DummyRecordQuery(data=[{"id": 1}])
        mock_template_svc = MagicMock()
        mock_template_svc.get_templates.return_value = {
            "templates": [
                {
                    "id": "1",
                    "business_scope": "orders",
                    "template_type": "订单",
                    "path": "/tmp/t.xlsx",
                }
            ]
        }

        with (
            patch("app.utils.path_io.path_utils.get_data_dir", return_value=str(tmp_path)),
            patch("app.application.get_template_app_service", return_value=mock_template_svc),
        ):
            svc = ShipmentApplicationService(repository=DummyRepository(), record_query=rq)
            result = svc.export_shipment_records(template_id="1")
            assert result["success"] is False
            assert "不属于出货记录" in result["message"]

    def test_export_template_no_file_path(self, tmp_path):
        rq = DummyRecordQuery(data=[{"id": 1}])
        mock_template_svc = MagicMock()
        mock_template_svc.get_templates.return_value = {
            "templates": [
                {
                    "id": "1",
                    "business_scope": "shipmentRecords",
                    "template_type": "出货记录",
                    "path": "",
                    "file_path": "",
                }
            ]
        }

        with (
            patch("app.utils.path_io.path_utils.get_data_dir", return_value=str(tmp_path)),
            patch("app.application.get_template_app_service", return_value=mock_template_svc),
        ):
            svc = ShipmentApplicationService(repository=DummyRepository(), record_query=rq)
            result = svc.export_shipment_records(template_id="1")
            assert result["success"] is False
            assert "未绑定 Excel" in result["message"]

    def test_export_template_file_not_exists(self, tmp_path):
        rq = DummyRecordQuery(data=[{"id": 1}])
        mock_template_svc = MagicMock()
        mock_template_svc.get_templates.return_value = {
            "templates": [
                {
                    "id": "1",
                    "business_scope": "shipmentRecords",
                    "template_type": "出货记录",
                    "path": "/nonexistent/template.xlsx",
                }
            ]
        }

        with (
            patch("app.utils.path_io.path_utils.get_data_dir", return_value=str(tmp_path)),
            patch("app.application.get_template_app_service", return_value=mock_template_svc),
            patch("os.path.exists", return_value=False),
        ):
            svc = ShipmentApplicationService(repository=DummyRepository(), record_query=rq)
            result = svc.export_shipment_records(template_id="1")
            assert result["success"] is False
            assert "文件不存在" in result["message"]

    def test_export_error_handling(self, tmp_path):
        rq = MagicMock()
        rq.get_shipment_records.side_effect = OSError("DB error")
        svc = ShipmentApplicationService(repository=DummyRepository(), record_query=rq)
        result = svc.export_shipment_records()
        assert result["success"] is False
        assert "导出失败" in result["message"]

    def test_export_with_empty_records(self, tmp_path):
        rq = DummyRecordQuery(data=[])
        with patch("app.utils.path_io.path_utils.get_data_dir", return_value=str(tmp_path)):
            svc = ShipmentApplicationService(repository=DummyRepository(), record_query=rq)
            result = svc.export_shipment_records()
            assert result["success"] is True
            assert result["count"] == 0

    def test_export_status_filter_chinese_printed(self, tmp_path):
        return _assert_shared_export_status_filter_chinese_printed_1(
            self, tmp_path, "已打印", "printed"
        )

    def test_export_status_filter_chinese_pending(self, tmp_path):
        return _assert_shared_export_status_filter_chinese_printed_1(self, tmp_path, "未打印", "")
