from __future__ import annotations

"""Branch coverage for all neuro_bus/events/* event modules."""

from unittest.mock import patch

import pytest

from app.neuro_bus.events.events_base import EventPriority, NeuroEvent


def _make(cls, payload: dict, **fields):
    ev = object.__new__(cls)
    ev.event_type = fields.get("event_type", getattr(cls, "event_type", "test.event"))
    ev.priority = fields.get("priority", EventPriority.NORMAL)
    ev.payload = payload
    return ev


def _call_post_init(ev):
    with patch.object(NeuroEvent, "__post_init__", lambda self: None, create=True):
        type(ev).__post_init__(ev)


# ---------------------------------------------------------------------------
# order_events
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# auth_events
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# payment_events
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# inventory_events
# ---------------------------------------------------------------------------
from app.neuro_bus.events.inventory_events import (
    InventoryCheckCompletedEvent,
    InventoryLowStockAlertEvent,
    InventoryStockChangedEvent,
    InventoryStockInEvent,
    InventoryStockOutEvent,
    InventoryTransferEvent,
)


class TestInventoryEvents:
    def test_stock_changed_ok(self):
        ev = _make(
            InventoryStockChangedEvent,
            {
                "product_id": "p1",
                "warehouse_id": "w1",
                "quantity_delta": -1,
                "reason": "sale",
            },
        )
        _call_post_init(ev)
        assert ev.event_type == "inventory.stock_changed"

    def test_stock_changed_missing(self):
        ev = _make(InventoryStockChangedEvent, {"product_id": "p1"})
        with pytest.raises(ValueError):
            _call_post_init(ev)

    def test_low_stock_alert_ok(self):
        ev = _make(
            InventoryLowStockAlertEvent, {"product_id": "p1", "current_stock": 2, "threshold": 5}
        )
        _call_post_init(ev)
        assert ev.event_type == "inventory.low_stock_alert"

    def test_low_stock_alert_missing(self):
        ev = _make(InventoryLowStockAlertEvent, {"product_id": "p1"})
        with pytest.raises(ValueError):
            _call_post_init(ev)

    def test_stock_in_ok(self):
        ev = _make(
            InventoryStockInEvent,
            {
                "product_id": "p1",
                "warehouse_id": "w1",
                "quantity": 10,
                "batch_no": "B001",
            },
        )
        _call_post_init(ev)
        assert ev.event_type == "inventory.stock_in"

    def test_stock_in_missing(self):
        ev = _make(InventoryStockInEvent, {"product_id": "p1"})
        with pytest.raises(ValueError):
            _call_post_init(ev)

    def test_stock_out_ok(self):
        ev = _make(
            InventoryStockOutEvent,
            {
                "product_id": "p1",
                "warehouse_id": "w1",
                "quantity": 5,
                "reference_id": "ref1",
            },
        )
        _call_post_init(ev)
        assert ev.event_type == "inventory.stock_out"

    def test_stock_out_missing(self):
        ev = _make(InventoryStockOutEvent, {"product_id": "p1"})
        with pytest.raises(ValueError):
            _call_post_init(ev)

    def test_transfer_ok(self):
        ev = _make(
            InventoryTransferEvent,
            {
                "product_id": "p1",
                "from_warehouse": "w1",
                "to_warehouse": "w2",
                "quantity": 3,
            },
        )
        _call_post_init(ev)
        assert ev.event_type == "inventory.transfer"

    def test_transfer_missing(self):
        ev = _make(InventoryTransferEvent, {"product_id": "p1"})
        with pytest.raises(ValueError):
            _call_post_init(ev)

    def test_check_completed_ok(self):
        ev = _make(
            InventoryCheckCompletedEvent,
            {"warehouse_id": "w1", "check_date": "2026-01-01", "differences": []},
        )
        _call_post_init(ev)
        assert ev.event_type == "inventory.check_completed"

    def test_check_completed_missing(self):
        ev = _make(InventoryCheckCompletedEvent, {"warehouse_id": "w1"})
        with pytest.raises(ValueError):
            _call_post_init(ev)


# ---------------------------------------------------------------------------
# conversation_events
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# print_events
# ---------------------------------------------------------------------------
from app.neuro_bus.events.print_events import (
    LabelPrintRequestEvent,
    PrinterStatusChangedEvent,
    PrintJobCompletedEvent,
    PrintJobFailedEvent,
    PrintJobStartedEvent,
    PrintJobSubmittedEvent,
)


class TestPrintEvents:
    def test_job_submitted_ok(self):
        ev = _make(
            PrintJobSubmittedEvent,
            {
                "job_id": "j1",
                "document_id": "d1",
                "printer_id": "p1",
                "copies": 1,
            },
        )
        _call_post_init(ev)
        assert ev.event_type == "print.job_submitted"

    def test_job_submitted_missing(self):
        ev = _make(PrintJobSubmittedEvent, {"job_id": "j1"})
        with pytest.raises(ValueError):
            _call_post_init(ev)

    def test_job_started_ok(self):
        ev = _make(PrintJobStartedEvent, {"job_id": "j1"})
        _call_post_init(ev)
        assert ev.event_type == "print.job_started"

    def test_job_started_missing(self):
        ev = _make(PrintJobStartedEvent, {})
        with pytest.raises(ValueError):
            _call_post_init(ev)

    def test_job_completed_ok(self):
        ev = _make(PrintJobCompletedEvent, {"job_id": "j1", "pages_printed": 2, "print_time": 3})
        _call_post_init(ev)
        assert ev.event_type == "print.job_completed"

    def test_job_completed_missing(self):
        ev = _make(PrintJobCompletedEvent, {"job_id": "j1"})
        with pytest.raises(ValueError):
            _call_post_init(ev)

    def test_job_failed_ok(self):
        ev = _make(
            PrintJobFailedEvent, {"job_id": "j1", "error_code": "E01", "error_message": "fail"}
        )
        _call_post_init(ev)
        assert ev.event_type == "print.job_failed"

    def test_job_failed_missing(self):
        ev = _make(PrintJobFailedEvent, {"job_id": "j1"})
        with pytest.raises(ValueError):
            _call_post_init(ev)

    def test_printer_status_changed_ok(self):
        ev = _make(
            PrinterStatusChangedEvent,
            {"printer_id": "p1", "old_status": "idle", "new_status": "busy"},
        )
        _call_post_init(ev)
        assert ev.event_type == "print.printer_status_changed"

    def test_printer_status_changed_missing(self):
        ev = _make(PrinterStatusChangedEvent, {"printer_id": "p1"})
        with pytest.raises(ValueError):
            _call_post_init(ev)

    def test_label_print_request_ok(self):
        ev = _make(
            LabelPrintRequestEvent,
            {
                "label_id": "l1",
                "product_id": "p1",
                "quantity": 5,
                "printer_id": "pr1",
            },
        )
        _call_post_init(ev)
        assert ev.event_type == "print.label_requested"

    def test_label_print_request_missing(self):
        ev = _make(LabelPrintRequestEvent, {"label_id": "l1"})
        with pytest.raises(ValueError):
            _call_post_init(ev)


# ---------------------------------------------------------------------------
# ocr_events
# ---------------------------------------------------------------------------
from app.neuro_bus.events.ocr_events import (
    OCRBatchProcessingCompletedEvent,
    OCRResultValidatedEvent,
    OCRTaskCompletedEvent,
    OCRTaskFailedEvent,
    OCRTaskStartedEvent,
    OCRTaskSubmittedEvent,
)


class TestOcrEvents:
    def test_task_submitted_ok(self):
        ev = _make(
            OCRTaskSubmittedEvent,
            {"task_id": "t1", "image_url": "http://img.jpg", "ocr_type": "general"},
        )
        _call_post_init(ev)
        assert ev.event_type == "ocr.task_submitted"

    def test_task_submitted_missing(self):
        ev = _make(OCRTaskSubmittedEvent, {"task_id": "t1"})
        with pytest.raises(ValueError):
            _call_post_init(ev)

    def test_task_started_ok(self):
        ev = _make(OCRTaskStartedEvent, {"task_id": "t1"})
        _call_post_init(ev)
        assert ev.event_type == "ocr.task_started"

    def test_task_started_missing(self):
        ev = _make(OCRTaskStartedEvent, {})
        with pytest.raises(ValueError):
            _call_post_init(ev)

    def test_task_completed_ok(self):
        ev = _make(OCRTaskCompletedEvent, {"task_id": "t1", "result": "text", "confidence": 0.99})
        _call_post_init(ev)
        assert ev.event_type == "ocr.task_completed"

    def test_task_completed_missing(self):
        ev = _make(OCRTaskCompletedEvent, {"task_id": "t1"})
        with pytest.raises(ValueError):
            _call_post_init(ev)

    def test_task_failed_ok(self):
        ev = _make(
            OCRTaskFailedEvent, {"task_id": "t1", "error_code": "E01", "error_message": "fail"}
        )
        _call_post_init(ev)
        assert ev.event_type == "ocr.task_failed"

    def test_task_failed_missing(self):
        ev = _make(OCRTaskFailedEvent, {"task_id": "t1"})
        with pytest.raises(ValueError):
            _call_post_init(ev)

    def test_result_validated_ok(self):
        ev = _make(
            OCRResultValidatedEvent,
            {
                "task_id": "t1",
                "validated_by": "u1",
                "is_correct": True,
                "corrections": [],
            },
        )
        _call_post_init(ev)
        assert ev.event_type == "ocr.result_validated"

    def test_result_validated_missing(self):
        ev = _make(OCRResultValidatedEvent, {"task_id": "t1"})
        with pytest.raises(ValueError):
            _call_post_init(ev)

    def test_batch_completed_ok(self):
        ev = _make(
            OCRBatchProcessingCompletedEvent,
            {
                "batch_id": "b1",
                "total_count": 10,
                "success_count": 8,
                "failed_count": 2,
            },
        )
        _call_post_init(ev)
        assert ev.event_type == "ocr.batch_completed"

    def test_batch_completed_missing(self):
        ev = _make(OCRBatchProcessingCompletedEvent, {"batch_id": "b1"})
        with pytest.raises(ValueError):
            _call_post_init(ev)


# ---------------------------------------------------------------------------
# material_events
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# ai_events
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# shipment_events
# ---------------------------------------------------------------------------
from app.neuro_bus.events.shipment_events import (
    ShipmentCancelledEvent,
    ShipmentCreatedEvent,
    ShipmentDeletedEvent,
    ShipmentExportedEvent,
    ShipmentInventoryDeductedEvent,
    ShipmentItemAddedEvent,
    ShipmentPrintedEvent,
)


class TestShipmentEvents:
    def test_created_ok(self):
        ev = _make(ShipmentCreatedEvent, {"shipment_id": "s1", "unit_name": "公司A"})
        _call_post_init(ev)
        assert ev.event_type == "shipment.created"

    def test_created_missing(self):
        ev = _make(ShipmentCreatedEvent, {"shipment_id": "s1"})
        with pytest.raises(ValueError):
            _call_post_init(ev)

    def test_item_added_ok(self):
        ev = _make(ShipmentItemAddedEvent, {"shipment_id": "s1", "product_id": "p1", "quantity": 2})
        _call_post_init(ev)
        assert ev.event_type == "shipment.item_added"

    def test_item_added_missing(self):
        ev = _make(ShipmentItemAddedEvent, {"shipment_id": "s1"})
        with pytest.raises(ValueError):
            _call_post_init(ev)

    def test_printed_ok(self):
        ev = _make(ShipmentPrintedEvent, {"shipment_id": "s1"})
        _call_post_init(ev)
        assert ev.event_type == "shipment.printed"

    def test_printed_missing(self):
        ev = _make(ShipmentPrintedEvent, {})
        with pytest.raises(ValueError):
            _call_post_init(ev)

    def test_cancelled_ok(self):
        ev = _make(ShipmentCancelledEvent, {"shipment_id": "s1"})
        _call_post_init(ev)
        assert ev.event_type == "shipment.cancelled"

    def test_cancelled_missing(self):
        ev = _make(ShipmentCancelledEvent, {})
        with pytest.raises(ValueError):
            _call_post_init(ev)

    def test_deleted_ok(self):
        ev = _make(ShipmentDeletedEvent, {"shipment_id": "s1"})
        _call_post_init(ev)
        assert ev.event_type == "shipment.deleted"

    def test_deleted_missing(self):
        ev = _make(ShipmentDeletedEvent, {})
        with pytest.raises(ValueError):
            _call_post_init(ev)

    def test_exported_ok(self):
        ev = _make(ShipmentExportedEvent, {"file_path": "/tmp/out.xlsx"})
        _call_post_init(ev)
        assert ev.event_type == "shipment.exported"

    def test_exported_missing(self):
        ev = _make(ShipmentExportedEvent, {})
        with pytest.raises(ValueError):
            _call_post_init(ev)

    def test_inventory_deducted_ok(self):
        ev = _make(ShipmentInventoryDeductedEvent, {"shipment_id": "s1", "items": []})
        _call_post_init(ev)
        assert ev.event_type == "shipment.inventory_deducted"

    def test_inventory_deducted_missing(self):
        ev = _make(ShipmentInventoryDeductedEvent, {"shipment_id": "s1"})
        with pytest.raises(ValueError):
            _call_post_init(ev)


# ---------------------------------------------------------------------------
# customer_events
# ---------------------------------------------------------------------------


