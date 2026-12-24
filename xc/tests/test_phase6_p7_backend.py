"""COVERAGE_RAMP Phase 6 round 7: backend low-coverage modules.

Targets:
- ``app/fastapi_routes/ai_assistant.py`` (~64% line coverage, 80 lines uncovered)
- ``app/infrastructure/skills/template_manager/template_manager.py``
  (~36.7% line coverage, 81 lines uncovered)

Tests follow the phase-4 style: ``from __future__ import annotations``,
``unittest.mock`` + ``pytest``, mock only external boundaries (DB / app service /
external facade). The router functions themselves are exercised through real
FastAPI sub-apps via ``fastapi.testclient.TestClient`` so the route bodies are
truly covered (铁律 4: mock 最小化).
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.application.agent_orchestrator import InMemoryAgentRunRepository
from app.fastapi_routes import ai_assistant

# ---------------------------------------------------------------------------
# Shared helpers — ai_assistant router sub-app
# ---------------------------------------------------------------------------


def _ai_assistant_client() -> TestClient:
    """Build an isolated FastAPI sub-app that only mounts the ai_assistant router.

    This avoids pulling in the full application factory (which would trigger
    heavy bootstrap side effects) while still exercising the real route
    function bodies.
    """
    app = FastAPI()
    app.include_router(ai_assistant.router)
    return TestClient(app)


# ---------------------------------------------------------------------------
# ai_assistant — /health. /api/health 只在完整应用的 health 路由上。
# ---------------------------------------------------------------------------


def test_compat_health_returns_ok_status() -> None:
    client = _ai_assistant_client()
    resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    assert body["data"]["status"] == "ok"
    assert "timestamp" in body["data"]
    assert body["build"] == body["data"]["build"]
    assert set(body["build"]) == {
        "admin_console_git_sha",
        "admin_console_sha256",
        "artifact_sha256",
        "built_at",
        "git_sha",
        "image_digest",
        "product_version",
        "release_id",
    }


def test_compat_health_does_not_register_api_health() -> None:
    client = _ai_assistant_client()
    assert client.get("/api/health").status_code == 404


# ---------------------------------------------------------------------------
# ai_assistant — /api/generate
# ---------------------------------------------------------------------------


def test_compat_ai_generate_empty_order_text_returns_400() -> None:
    client = _ai_assistant_client()
    resp = client.post("/api/generate", json={})
    assert resp.status_code == 400
    body = resp.json()
    assert body["success"] is False
    assert "订单" in body["message"]


def test_compat_ai_generate_whitespace_only_order_text_returns_400() -> None:
    client = _ai_assistant_client()
    resp = client.post("/api/generate", json={"order_text": "   "})
    assert resp.status_code == 400
    assert resp.json()["success"] is False


def test_compat_ai_generate_parse_failure_returns_400() -> None:
    client = _ai_assistant_client()
    with patch("app.application.facades.tools_facade._parse_order_text") as mock_parse:
        mock_parse.return_value = {"success": False, "message": "格式错误"}
        resp = client.post("/api/generate", json={"order_text": "乱七八糟"})
    assert resp.status_code == 400
    body = resp.json()
    assert body["success"] is False
    assert body["message"] == "订单解析失败，请检查输入内容"


def test_compat_ai_generate_parse_success_but_empty_products_returns_400() -> None:
    client = _ai_assistant_client()
    with patch("app.application.facades.tools_facade._parse_order_text") as mock_parse:
        mock_parse.return_value = {
            "success": True,
            "unit_name": "",
            "products": [],
        }
        resp = client.post("/api/generate", json={"order_text": "无单位无产品"})
    assert resp.status_code == 400
    body = resp.json()
    assert body["success"] is False
    assert "空" in body["message"]


def test_compat_ai_generate_service_failure_returns_500() -> None:
    client = _ai_assistant_client()
    with (
        patch("app.application.facades.tools_facade._parse_order_text") as mock_parse,
        patch.object(ai_assistant, "_shipment_svc") as mock_svc_get,
    ):
        mock_parse.return_value = {
            "success": True,
            "unit_name": "甲公司",
            "products": [{"name": "漆", "quantity": 1, "price": 10}],
        }
        mock_svc = MagicMock()
        mock_svc.generate_shipment_document.return_value = {
            "success": False,
            "message": "生成失败",
        }
        mock_svc_get.return_value = mock_svc
        resp = client.post(
            "/api/generate",
            json={"order_text": "甲公司 漆 1 10", "template_name": "default"},
        )
    assert resp.status_code == 500
    body = resp.json()
    assert body["success"] is False


def test_compat_ai_generate_success_returns_doc_info() -> None:
    client = _ai_assistant_client()
    with (
        patch("app.application.facades.tools_facade._parse_order_text") as mock_parse,
        patch.object(ai_assistant, "_shipment_svc") as mock_svc_get,
    ):
        mock_parse.return_value = {
            "success": True,
            "unit_name": "甲公司",
            "products": [{"name": "漆", "quantity": 1, "price": 10}],
        }
        mock_svc = MagicMock()
        mock_svc.generate_shipment_document.return_value = {
            "success": True,
            "file_path": "/tmp/shipment/foo.docx",
            "doc_name": "foo.docx",
            "order_number": "ORD-1",
            "total_amount": 10.0,
            "total_quantity": 1,
        }
        mock_svc_get.return_value = mock_svc
        resp = client.post(
            "/api/generate",
            json={"order_text": "甲公司 漆 1 10"},
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    assert body["data"]["doc_name"] == "foo.docx"
    assert body["data"]["download_url"] == "/api/shipment/download/foo.docx"
    assert body["data"]["order_number"] == "ORD-1"
    assert body["filename"] == "foo.docx"


def test_compat_ai_generate_success_attaches_agent_run() -> None:
    client = _ai_assistant_client()
    repo = InMemoryAgentRunRepository()
    with (
        patch("app.application.facades.tools_facade._parse_order_text") as mock_parse,
        patch.object(ai_assistant, "_shipment_svc") as mock_svc_get,
        patch(
            "app.application.agent_orchestrator.chat_trace.get_agent_run_repository",
            return_value=repo,
        ),
    ):
        mock_parse.return_value = {
            "success": True,
            "unit_name": "甲公司",
            "products": [{"name": "漆", "quantity": 1, "price": 10}],
        }
        mock_svc = MagicMock()
        mock_svc.generate_shipment_document.return_value = {
            "success": True,
            "file_path": "/tmp/shipment/foo.docx",
            "doc_name": "foo.docx",
            "order_number": "ORD-1",
            "total_amount": 10.0,
            "total_quantity": 1,
        }
        mock_svc_get.return_value = mock_svc
        resp = client.post("/api/generate", json={"order_text": "甲公司 漆 1 10"})

    assert resp.status_code == 200
    body = resp.json()
    run_id = body["run_id"]
    assert body["agent_run_id"] == run_id
    run = repo.get(run_id)
    assert run is not None
    assert run.intent == "ai_assistant_compat_route"
    assert run.metadata["channel"] == "ai_assistant_compat"
    assert run.metadata["runtime_context"]["route"] == "/api/generate"
    assert run.metadata["runtime_context"]["action"] == "generate_shipment_document"


def test_compat_ai_generate_recoverable_error_returns_500() -> None:
    client = _ai_assistant_client()
    with (
        patch("app.application.facades.tools_facade._parse_order_text") as mock_parse,
        patch.object(ai_assistant, "_shipment_svc") as mock_svc_get,
    ):
        mock_parse.return_value = {
            "success": True,
            "unit_name": "甲公司",
            "products": [{"name": "漆", "quantity": 1, "price": 10}],
        }
        mock_svc_get.side_effect = ConnectionError("shipment service down")
        resp = client.post(
            "/api/generate",
            json={"order_text": "甲公司 漆 1 10"},
        )
    assert resp.status_code == 500
    body = resp.json()
    assert body["success"] is False
    assert body["message"] == "生成失败"
    assert "shipment service down" not in body["message"]


# ---------------------------------------------------------------------------
# ai_assistant — /api/shipment-records/units & /records
# ---------------------------------------------------------------------------


def test_compat_shipment_records_units_returns_list() -> None:
    client = _ai_assistant_client()
    with patch.object(ai_assistant, "_shipment_svc") as mock_svc_get:
        mock_svc = MagicMock()
        mock_svc.get_purchase_units.return_value = ["甲公司", "乙公司"]
        mock_svc_get.return_value = mock_svc
        resp = client.get("/api/shipment-records/units")
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    assert body["data"] == ["甲公司", "乙公司"]
    assert body["count"] == 2


def test_compat_shipment_records_units_empty_list() -> None:
    client = _ai_assistant_client()
    with patch.object(ai_assistant, "_shipment_svc") as mock_svc_get:
        mock_svc = MagicMock()
        mock_svc.get_purchase_units.return_value = []
        mock_svc_get.return_value = mock_svc
        resp = client.get("/api/shipment-records/units")
    assert resp.status_code == 200
    body = resp.json()
    assert body["data"] == []
    assert body["count"] == 0


def test_compat_shipment_records_records_returns_rows() -> None:
    client = _ai_assistant_client()
    with patch.object(ai_assistant, "_shipment_svc") as mock_svc_get:
        mock_svc = MagicMock()
        mock_svc.get_shipment_records.return_value = [{"id": 1, "unit": "甲"}]
        mock_svc_get.return_value = mock_svc
        resp = client.get("/api/shipment-records/records", params={"unit": "甲"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["count"] == 1
    mock_svc.get_shipment_records.assert_called_once_with(unit_name="甲")


def test_compat_shipment_records_records_no_unit_filter() -> None:
    client = _ai_assistant_client()
    with patch.object(ai_assistant, "_shipment_svc") as mock_svc_get:
        mock_svc = MagicMock()
        mock_svc.get_shipment_records.return_value = []
        mock_svc_get.return_value = mock_svc
        resp = client.get("/api/shipment-records/records")
    assert resp.status_code == 200
    mock_svc.get_shipment_records.assert_called_once_with(unit_name=None)


# ---------------------------------------------------------------------------
# ai_assistant — /api/units
# ---------------------------------------------------------------------------


def test_compat_units_alias_returns_data() -> None:
    client = _ai_assistant_client()
    with patch("app.application.facades.query_facade.get_purchase_units") as mock_units:
        mock_units.return_value = [{"id": 1, "unit_name": "甲"}]
        resp = client.get("/api/units")
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    assert body["count"] == 1


def test_compat_units_alias_empty_list() -> None:
    client = _ai_assistant_client()
    with patch("app.application.facades.query_facade.get_purchase_units") as mock_units:
        mock_units.return_value = []
        resp = client.get("/api/units")
    assert resp.status_code == 200
    assert resp.json()["count"] == 0


# ---------------------------------------------------------------------------
# ai_assistant — /api/purchase_units (POST/PUT/DELETE/by_name)
# ---------------------------------------------------------------------------


def test_compat_purchase_units_create_empty_name_returns_400() -> None:
    client = _ai_assistant_client()
    resp = client.post("/api/purchase_units", json={})
    assert resp.status_code == 400
    body = resp.json()
    assert body["success"] is False
    assert "单位名称" in body["message"]


def test_compat_purchase_units_create_already_exists_returns_ok() -> None:
    client = _ai_assistant_client()
    with patch("app.application.facades.query_facade.find_purchase_unit") as mock_find:
        mock_find.return_value = {"id": 7, "unit_name": "甲公司"}
        resp = client.post(
            "/api/purchase_units",
            json={"unit_name": "甲公司", "contact_person": "x"},
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    assert body["data"]["id"] == 7
    assert body["message"] == "已存在"


def test_compat_purchase_units_create_new_unit_success() -> None:
    client = _ai_assistant_client()
    mock_db = MagicMock()
    mock_unit = MagicMock()
    mock_unit.id = 99
    mock_unit.unit_name = "新公司"
    # PurchaseUnit(...) returns mock_unit
    with (
        patch(
            "app.application.facades.query_facade.find_purchase_unit",
            return_value=None,
        ),
        patch("app.db.session.get_db") as mock_get_db,
        patch("app.db.models.PurchaseUnit", return_value=mock_unit) as mock_model,
    ):
        mock_get_db.return_value.__enter__.return_value = mock_db
        mock_get_db.return_value.__exit__.return_value = False
        resp = client.post(
            "/api/purchase_units",
            json={
                "unit_name": "新公司",
                "contact_person": "p",
                "contact_phone": "123",
                "address": "addr",
            },
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    assert body["data"]["id"] == 99
    assert body["message"] == "添加成功"
    mock_db.add.assert_called_once_with(mock_unit)
    mock_db.commit.assert_called_once()
    # Verify the model was constructed with the right kwargs
    _, kwargs = mock_model.call_args
    assert kwargs["unit_name"] == "新公司"
    assert kwargs["contact_person"] == "p"
    assert kwargs["contact_phone"] == "123"
    assert kwargs["address"] == "addr"


def test_compat_purchase_units_create_attaches_agent_run() -> None:
    client = _ai_assistant_client()
    repo = InMemoryAgentRunRepository()
    mock_db = MagicMock()
    mock_unit = MagicMock()
    mock_unit.id = 99
    mock_unit.unit_name = "新公司"
    with (
        patch(
            "app.application.facades.query_facade.find_purchase_unit",
            return_value=None,
        ),
        patch("app.db.session.get_db") as mock_get_db,
        patch("app.db.models.PurchaseUnit", return_value=mock_unit),
        patch(
            "app.application.agent_orchestrator.chat_trace.get_agent_run_repository",
            return_value=repo,
        ),
    ):
        mock_get_db.return_value.__enter__.return_value = mock_db
        mock_get_db.return_value.__exit__.return_value = False
        resp = client.post("/api/purchase_units", json={"unit_name": "新公司"})

    assert resp.status_code == 200
    body = resp.json()
    run_id = body["run_id"]
    assert body["agent_run_id"] == run_id
    run = repo.get(run_id)
    assert run is not None
    assert run.intent == "ai_assistant_compat_route"
    assert run.metadata["runtime_context"]["route"] == "/api/purchase_units"
    assert run.metadata["runtime_context"]["action"] == "purchase_unit_create"


def test_compat_purchase_units_update_not_found_returns_404() -> None:
    client = _ai_assistant_client()
    mock_db = MagicMock()
    # query(...).first() returns None
    mock_db.query.return_value.filter.return_value.first.return_value = None
    with patch("app.db.session.get_db") as mock_get_db:
        mock_get_db.return_value.__enter__.return_value = mock_db
        mock_get_db.return_value.__exit__.return_value = False
        resp = client.put("/api/purchase_units/1", json={"unit_name": "x"})
    assert resp.status_code == 404
    body = resp.json()
    assert body["success"] is False
    assert "不存在" in body["message"]


def test_compat_purchase_units_update_success_returns_200() -> None:
    client = _ai_assistant_client()
    mock_db = MagicMock()
    mock_unit = MagicMock()
    mock_unit.id = 5
    mock_unit.unit_name = "old"
    mock_db.query.return_value.filter.return_value.first.return_value = mock_unit
    with patch("app.db.session.get_db") as mock_get_db:
        mock_get_db.return_value.__enter__.return_value = mock_db
        mock_get_db.return_value.__exit__.return_value = False
        resp = client.put(
            "/api/purchase_units/5",
            json={
                "unit_name": "new",
                "contact_person": "p",
                "contact_phone": "123",
                "address": "addr",
            },
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    assert body["message"] == "更新成功"
    assert mock_unit.unit_name == "new"
    assert mock_unit.contact_person == "p"
    assert mock_unit.contact_phone == "123"
    assert mock_unit.address == "addr"
    mock_db.commit.assert_called_once()


def test_compat_purchase_units_update_empty_unit_name_keeps_old() -> None:
    client = _ai_assistant_client()
    mock_db = MagicMock()
    mock_unit = MagicMock()
    mock_unit.id = 5
    mock_unit.unit_name = "oldname"
    mock_db.query.return_value.filter.return_value.first.return_value = mock_unit
    with patch("app.db.session.get_db") as mock_get_db:
        mock_get_db.return_value.__enter__.return_value = mock_db
        mock_get_db.return_value.__exit__.return_value = False
        resp = client.put(
            "/api/purchase_units/5",
            json={"unit_name": "   "},  # 空白 → 不更新
        )
    assert resp.status_code == 200
    # unit_name 应保持原值（未被 setattr）
    assert mock_unit.unit_name == "oldname"


def test_compat_purchase_units_delete_not_found_returns_404() -> None:
    client = _ai_assistant_client()
    with patch("app.application.facades.query_facade.query_service") as mock_qs:
        mock_qs.delete.return_value = 0
        resp = client.delete("/api/purchase_units/999")
    assert resp.status_code == 404
    body = resp.json()
    assert body["success"] is False
    assert "不存在" in body["message"]


def test_compat_purchase_units_delete_success_returns_200() -> None:
    client = _ai_assistant_client()
    with patch("app.application.facades.query_facade.query_service") as mock_qs:
        mock_qs.delete.return_value = 1
        resp = client.delete("/api/purchase_units/1")
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    assert body["message"] == "删除成功"


def test_compat_purchase_units_by_name_not_found_returns_404() -> None:
    client = _ai_assistant_client()
    with patch(
        "app.application.facades.query_facade.find_purchase_unit",
        return_value=None,
    ):
        resp = client.get("/api/purchase_units/by_name/不存在")
    assert resp.status_code == 404
    assert resp.json()["success"] is False


def test_compat_purchase_units_by_name_found_returns_200() -> None:
    client = _ai_assistant_client()
    with patch("app.application.facades.query_facade.find_purchase_unit") as mock_find:
        mock_find.return_value = {"id": 3, "unit_name": "甲公司"}
        resp = client.get("/api/purchase_units/by_name/甲公司")
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    assert body["data"]["id"] == 3
    # 应去除首尾空白
    mock_find.assert_called_once_with(unit_name="甲公司")


# ---------------------------------------------------------------------------
# ai_assistant — /api/product_names*
# ---------------------------------------------------------------------------


def test_compat_product_names_returns_list() -> None:
    client = _ai_assistant_client()
    with patch.object(ai_assistant, "_distinct_product_names") as mock_names:
        mock_names.return_value = ["漆", "桶"]
        resp = client.get("/api/product_names")
    assert resp.status_code == 200
    body = resp.json()
    assert body["data"] == ["漆", "桶"]
    assert body["count"] == 2


def test_compat_product_names_search_with_keyword() -> None:
    client = _ai_assistant_client()
    with patch.object(ai_assistant, "_distinct_product_names") as mock_names:
        mock_names.return_value = ["漆"]
        resp = client.get("/api/product_names/search", params={"keyword": "漆"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["count"] == 1
    mock_names.assert_called_once_with(keyword="漆")


def test_compat_product_names_search_empty_keyword_passes_none() -> None:
    client = _ai_assistant_client()
    with patch.object(ai_assistant, "_distinct_product_names") as mock_names:
        mock_names.return_value = []
        resp = client.get("/api/product_names/search")
    assert resp.status_code == 200
    mock_names.assert_called_once_with(keyword=None)


def test_compat_product_names_by_unit_returns_list() -> None:
    client = _ai_assistant_client()
    with patch.object(ai_assistant, "_distinct_product_names") as mock_names:
        mock_names.return_value = ["漆"]
        resp = client.get("/api/product_names/by_unit/5")
    assert resp.status_code == 200
    body = resp.json()
    assert body["count"] == 1
    assert body["unit_id"] == 5


def test_compat_product_by_unit_and_name_missing_name_returns_400() -> None:
    client = _ai_assistant_client()
    resp = client.get("/api/product_names/by_unit_and_name")
    assert resp.status_code == 400
    body = resp.json()
    assert body["success"] is False
    assert "name" in body["message"]


def test_compat_product_by_unit_and_name_not_found_returns_404() -> None:
    client = _ai_assistant_client()
    with patch(
        "app.application.facades.query_facade.find_product",
        return_value=None,
    ):
        resp = client.get("/api/product_names/by_unit_and_name", params={"name": "不存在"})
    assert resp.status_code == 404
    assert resp.json()["success"] is False


def test_compat_product_by_unit_and_name_found_returns_200() -> None:
    client = _ai_assistant_client()
    with patch("app.application.facades.query_facade.find_product") as mock_find:
        mock_find.return_value = {"id": 1, "name": "漆"}
        resp = client.get("/api/product_names/by_unit_and_name", params={"name": "  漆  "})
    assert resp.status_code == 200
    body = resp.json()
    assert body["data"]["id"] == 1
    mock_find.assert_called_once_with(name="漆")


# ---------------------------------------------------------------------------
# ai_assistant — /api/printers & /api/print/diagnose
# ---------------------------------------------------------------------------


def test_compat_printers_returns_normalized_payload() -> None:
    client = _ai_assistant_client()
    with patch.object(ai_assistant, "_printer_svc") as mock_svc_get:
        mock_svc = MagicMock()
        mock_svc.get_printers.return_value = {
            "success": True,
            "printers": ["p1"],
            "count": 1,
            "classified": {"a": []},
            "summary": {"total": 1},
            "selection": {"default": "p1"},
        }
        mock_svc_get.return_value = mock_svc
        resp = client.get("/api/printers")
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    assert body["printers"] == ["p1"]
    assert body["count"] == 1
    assert body["classified"] == {"a": []}
    assert body["summary"] == {"total": 1}
    assert body["selection"] == {"default": "p1"}


def test_compat_printers_missing_fields_default_to_empty() -> None:
    client = _ai_assistant_client()
    with patch.object(ai_assistant, "_printer_svc") as mock_svc_get:
        mock_svc = MagicMock()
        mock_svc.get_printers.return_value = {}
        mock_svc_get.return_value = mock_svc
        resp = client.get("/api/printers")
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    assert body["printers"] == []
    assert body["count"] == 0
    assert body["classified"] == {}
    assert body["summary"] == {}
    assert body["selection"] == {}


def test_compat_print_diagnose_success_returns_diagnostic() -> None:
    client = _ai_assistant_client()
    with patch.object(ai_assistant, "_printer_svc") as mock_svc_get:
        mock_svc = MagicMock()
        mock_svc.get_printers.return_value = {"printers": ["p1"]}
        mock_svc_get.return_value = mock_svc
        resp = client.get("/api/print/diagnose")
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    assert body["diagnostic"]["printers"] == ["p1"]


def test_compat_print_diagnose_recoverable_error_returns_500() -> None:
    client = _ai_assistant_client()
    with patch.object(ai_assistant, "_printer_svc") as mock_svc_get:
        mock_svc = MagicMock()
        mock_svc.get_printers.side_effect = OSError("printer driver crash")
        mock_svc_get.return_value = mock_svc
        resp = client.get("/api/print/diagnose")
    assert resp.status_code == 500
    body = resp.json()
    assert body["success"] is False
    assert body["message"] == "打印机诊断失败"
    assert "printer driver crash" not in body["message"]


# ---------------------------------------------------------------------------
# ai_assistant — /api/print/{filename}, /api/print-last, /api/print/pdf_labels
# ---------------------------------------------------------------------------


def test_compat_print_last_returns_501() -> None:
    client = _ai_assistant_client()
    resp = client.post("/api/print-last")
    assert resp.status_code == 501
    body = resp.json()
    assert body["success"] is False
    assert "print-last" in body["message"]


def test_compat_print_pdf_labels_returns_501() -> None:
    resp = _ai_assistant_client().post("/api/print/pdf_labels")
    assert resp.status_code == 501
    body = resp.text
    assert "pdf_labels" in body
    assert "false" in body.lower()


def test_compat_print_shipment_file_not_found_returns_404(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _ai_assistant_client()
    monkeypatch.setattr("app.utils.path_io.path_utils.get_app_data_dir", lambda: str(tmp_path))
    resp = client.post("/api/print/missing.docx", json={})
    assert resp.status_code == 404
    body = resp.json()
    assert body["success"] is False
    assert "文件不存在" in body["message"]


def test_compat_print_shipment_file_success_returns_200(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _ai_assistant_client()
    output_dir = tmp_path / "shipment_outputs"
    output_dir.mkdir()
    file_path = output_dir / "foo.docx"
    file_path.write_bytes(b"fake doc")

    monkeypatch.setattr("app.utils.path_io.path_utils.get_app_data_dir", lambda: str(tmp_path))
    with patch.object(ai_assistant, "_printer_svc") as mock_svc_get:
        mock_svc = MagicMock()
        mock_svc.print_document.return_value = {"success": True, "printer": "p1"}
        mock_svc_get.return_value = mock_svc
        resp = client.post(
            "/api/print/foo.docx",
            json={"printer_name": "p1"},
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    mock_svc.print_document.assert_called_once()
    call_kwargs = mock_svc.print_document.call_args.kwargs
    assert call_kwargs["printer_name"] == "p1"


def test_compat_print_shipment_file_failure_returns_400(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _ai_assistant_client()
    output_dir = tmp_path / "shipment_outputs"
    output_dir.mkdir()
    file_path = output_dir / "bar.docx"
    file_path.write_bytes(b"fake doc")

    monkeypatch.setattr("app.utils.path_io.path_utils.get_app_data_dir", lambda: str(tmp_path))
    with patch.object(ai_assistant, "_printer_svc") as mock_svc_get:
        mock_svc = MagicMock()
        mock_svc.print_document.return_value = {
            "success": False,
            "message": "printer busy",
        }
        mock_svc_get.return_value = mock_svc
        resp = client.post("/api/print/bar.docx", json={})
    assert resp.status_code == 400
    body = resp.json()
    assert body["success"] is False


# ---------------------------------------------------------------------------
# ai_assistant — /api/print/single_label
# ---------------------------------------------------------------------------


def test_compat_print_single_label_no_model_number_uses_defaults() -> None:
    with patch("app.application.print_app_service.get_print_application_service") as mock_get_svc:
        mock_svc = MagicMock()
        mock_svc.print_single_label.return_value = {
            "success": True,
            "message": "ok",
        }
        mock_get_svc.return_value = mock_svc
        resp = _ai_assistant_client().post("/api/print/single_label", json={})
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    call_kwargs = mock_svc.print_single_label.call_args.kwargs
    assert call_kwargs["product_name"] == ""
    assert call_kwargs["model_number"] is None
    assert call_kwargs["unit"] == "个"
    assert call_kwargs["quantity"] == 1


def test_compat_print_single_label_invalid_quantity_defaults_to_1() -> None:
    with patch("app.application.print_app_service.get_print_application_service") as mock_get_svc:
        mock_svc = MagicMock()
        mock_svc.print_single_label.return_value = {"success": True}
        mock_get_svc.return_value = mock_svc
        # quantity=0 → 1, quantity=200 → 1
        resp = _ai_assistant_client().post("/api/print/single_label", json={"quantity": 0})
        assert resp.status_code == 200
        assert mock_svc.print_single_label.call_args.kwargs["quantity"] == 1

        resp = _ai_assistant_client().post("/api/print/single_label", json={"quantity": 200})
        assert resp.status_code == 200
        assert mock_svc.print_single_label.call_args.kwargs["quantity"] == 1


def test_compat_print_single_label_with_model_number_lookup_success() -> None:
    with (
        patch("app.application.get_product_app_service") as mock_get_product,
        patch("app.application.print_app_service.get_print_application_service") as mock_get_print,
    ):
        mock_product_svc = MagicMock()
        mock_product_svc.search_products.return_value = [
            {"name": "高级漆", "specification": "20L", "unit": "桶"}
        ]
        mock_get_product.return_value = mock_product_svc

        mock_print_svc = MagicMock()
        mock_print_svc.print_single_label.return_value = {"success": True}
        mock_get_print.return_value = mock_print_svc

        resp = _ai_assistant_client().post(
            "/api/print/single_label", json={"model_number": "ABC", "quantity": 5}
        )
    assert resp.status_code == 200
    call_kwargs = mock_print_svc.print_single_label.call_args.kwargs
    assert call_kwargs["product_name"] == "高级漆"
    assert call_kwargs["specification"] == "20L"
    assert call_kwargs["unit"] == "桶"
    assert call_kwargs["quantity"] == 5
    assert call_kwargs["model_number"] == "ABC"


def test_compat_print_single_label_product_lookup_failure_falls_back() -> None:
    with (
        patch("app.application.get_product_app_service") as mock_get_product,
        patch("app.application.print_app_service.get_print_application_service") as mock_get_print,
    ):
        mock_get_product.side_effect = ConnectionError("product db down")

        mock_print_svc = MagicMock()
        mock_print_svc.print_single_label.return_value = {"success": True}
        mock_get_print.return_value = mock_print_svc

        resp = _ai_assistant_client().post("/api/print/single_label", json={"model_number": "ABC"})
    assert resp.status_code == 200
    # 查询失败时使用 model_number 作为 product_name
    call_kwargs = mock_print_svc.print_single_label.call_args.kwargs
    assert call_kwargs["product_name"] == "ABC"


def test_compat_print_single_label_print_failure_returns_400() -> None:
    with patch("app.application.print_app_service.get_print_application_service") as mock_get_print:
        mock_print_svc = MagicMock()
        mock_print_svc.print_single_label.return_value = {
            "success": False,
            "message": "no printer",
        }
        mock_get_print.return_value = mock_print_svc
        resp = _ai_assistant_client().post("/api/print/single_label", json={})
    assert resp.status_code == 400
    body = resp.json()
    assert body["success"] is False


def test_compat_print_single_label_recoverable_error_returns_500() -> None:
    with patch("app.application.print_app_service.get_print_application_service") as mock_get_print:
        mock_get_print.side_effect = ValueError("print svc broken")
        resp = _ai_assistant_client().post("/api/print/single_label", json={})
    assert resp.status_code == 500
    body = resp.json()
    assert body["success"] is False
    assert body["message"] == "打印服务暂时不可用，请稍后重试"


# ---------------------------------------------------------------------------
# ai_assistant — /api/tts
# ---------------------------------------------------------------------------


def test_compat_tts_empty_text_returns_422() -> None:
    client = _ai_assistant_client()
    resp = client.post("/api/tts", json={})
    assert resp.status_code == 422
    body = resp.json()
    assert body["success"] is False
    assert "参数" in body["message"]


def test_compat_tts_whitespace_text_returns_422() -> None:
    client = _ai_assistant_client()
    resp = client.post("/api/tts", json={"text": "   "})
    assert resp.status_code == 422


def test_compat_tts_success_returns_audio_payload(monkeypatch) -> None:
    monkeypatch.setenv("XCAGI_TTS_PLATFORM_ONLY", "0")
    client = _ai_assistant_client()
    with (
        patch("app.application.facades.tts_facade.synthesize_to_data_uri") as mock_synth,
        patch("app.application.facades.tts_facade.trigger_common_tts_warmup") as mock_warmup,
    ):
        mock_warmup.return_value = None
        mock_synth.return_value = {
            "audioBase64": "data:audio/mpeg;base64,QUFB",
            "voice": "zh-CN-XiaoxiaoNeural",
            "lang": "zh",
        }
        resp = client.post(
            "/api/tts",
            json={
                "text": "你好",
                "speakerId": "1",
                "lang": "ZH",
                "voice": "v1",
                "rate": "+0%",
                "pitch": "+0Hz",
            },
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    assert body["data"]["audioBase64"] == "data:audio/mpeg;base64,QUFB"
    assert body["data"]["speakerId"] == "1"
    assert body["data"]["lang"] == "zh"
    mock_synth.assert_called_once()
    call_kwargs = mock_synth.call_args.kwargs
    assert call_kwargs["text"] == "你好"
    assert call_kwargs["lang"] == "zh"  # 应被 lower()
    assert call_kwargs["voice"] == "v1"
    assert call_kwargs["speaker_id"] == "1"


def test_compat_tts_trace_redacts_audio_payload(monkeypatch) -> None:
    monkeypatch.setenv("XCAGI_TTS_PLATFORM_ONLY", "0")
    client = _ai_assistant_client()
    repo = InMemoryAgentRunRepository()
    with (
        patch(
            "app.application.facades.tts_facade.synthesize_to_data_uri",
            return_value={
                "audioBase64": "data:audio/mpeg;base64,U0VDUkVUX0FVRElP",
                "voice": "zh",
                "lang": "zh",
            },
        ),
        patch("app.application.facades.tts_facade.trigger_common_tts_warmup", return_value=None),
        patch(
            "app.application.agent_orchestrator.chat_trace.get_agent_run_repository",
            return_value=repo,
        ),
    ):
        resp = client.post("/api/tts", json={"text": "测试语音"})

    assert resp.status_code == 200
    body = resp.json()
    assert body["data"]["audioBase64"] == "data:audio/mpeg;base64,U0VDUkVUX0FVRElP"
    run_id = body["run_id"]
    assert body["agent_run_id"] == run_id
    run = repo.get(run_id)
    assert run is not None
    assert run.metadata["runtime_context"]["route"] == "/api/tts"
    assert run.metadata["runtime_context"]["action"] == "tts_synthesize"
    serialized = str(run.to_dict())
    assert "U0VDUkVUX0FVRElP" not in serialized
    assert "redacted" in serialized


def test_compat_tts_connection_error_returns_502_without_browser_voice(monkeypatch) -> None:
    monkeypatch.setenv("XCAGI_TTS_PLATFORM_ONLY", "0")
    client = _ai_assistant_client()
    with (
        patch("app.application.facades.tts_facade.synthesize_to_data_uri") as mock_synth,
        patch("app.application.facades.tts_facade.trigger_common_tts_warmup") as mock_warmup,
    ):
        mock_warmup.return_value = None
        mock_synth.side_effect = ConnectionError("edge tts offline")
        resp = client.post("/api/tts", json={"text": "你好"})
    assert resp.status_code == 502
    body = resp.json()
    assert body["success"] is False
    assert "MiMo" in body["message"] or "Edge" in body["message"]
    assert body["data"] == {"reason": "tts_unavailable"}


# ===========================================================================
# template_manager — module-level functions
# ===========================================================================


def _mock_template_svc() -> MagicMock:
    """Build a mock TemplateApplicationService for use as get_template_app_service."""
    svc = MagicMock()
    svc.list_templates.return_value = []
    svc.list_by_type.return_value = []
    svc.resolve_template_file.return_value = None
    svc.get_default_for_type.return_value = None
    svc.save_template_file.return_value = {"success": True}
    return svc


# ---------------------------------------------------------------------------
# list_all_templates / list_templates_by_type
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# get_template_file_path / get_default_template
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# decompose_template_file / resolve_template_path
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# save_template_file
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# get_template_info
# ---------------------------------------------------------------------------


def _make_mock_row(
    *,
    analyzed_data: str | None = None,
    editable_config: str | None = None,
    zone_config: str | None = None,
    merged_cells_config: str | None = None,
    style_config: str | None = None,
    business_rules: str | None = None,
    created_at: str | None = None,
    updated_at: str | None = None,
) -> MagicMock:
    """Build a mock DB row mimicking the templates table."""
    row = MagicMock()
    row.id = 1
    row.template_key = "TPL_KEY"
    row.template_name = "默认模板"
    row.template_type = "发货单"
    row.original_file_path = "/tmp/foo.xlsx"
    row.analyzed_data = analyzed_data
    row.editable_config = editable_config
    row.zone_config = zone_config
    row.merged_cells_config = merged_cells_config
    row.style_config = style_config
    row.business_rules = business_rules
    row.created_at = created_at
    row.updated_at = updated_at
    return row


# ---------------------------------------------------------------------------
# create_template
# ---------------------------------------------------------------------------


