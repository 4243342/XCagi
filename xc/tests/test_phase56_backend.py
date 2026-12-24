"""COVERAGE_RAMP Phase 56: persistence compat_db, extract_log, ai_chat helpers,
workflow types, conversation/misc helpers (mocked I/O)."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy.exc import OperationalError
from starlette.requests import Request

from app.application.ai_chat_app_service import (
    AIChatApplicationService,
)
from app.application.workflow.workflow_types import PlanGraph, WorkflowNode, validate_plan_graph
from app.fastapi_routes.domains.misc.helpers import (
    _http_exception_to_json,
    _message_to_dict,
    _session_to_dict,
)
from app.infrastructure.persistence.compat_db.compat_db_base import (
    _customer_body_name_contact,
    _exc_chain_has_undefined_table,
    _product_parse_id,
    _product_parse_is_active,
    _product_parse_quantity,
    _sql_ident,
    _sql_insert_returning,
    _sql_select_from_where,
    _sql_statement_timeout_ms,
    _validate_order_clause,
)
from app.infrastructure.persistence.extract_log_store_impl import SQLAlchemyExtractLogStore
from app.services.tools_execution.registry import get_workflow_tool_registry
from tests.pure_builders import extract_row as _fake_row


def _http_request(**headers: str) -> Request:
    hdrs = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "path": "/",
        "headers": hdrs,
        "query_string": b"",
        "client": ("10.0.0.1", 8080),
    }
    return Request(scope)


# ---------------------------------------------------------------------------
# compat_db/base helpers
# ---------------------------------------------------------------------------


def test_sql_ident_and_order_validation() -> None:
    assert _sql_ident("products") == '"products"'
    assert _validate_order_clause("name ASC") == '"name" ASC'
    with pytest.raises(ValueError, match="invalid ORDER BY"):
        _validate_order_clause("DROP TABLE users")


def test_product_parse_helpers() -> None:
    assert _product_parse_id("42") == 42
    assert _product_parse_id("0") is None
    assert _product_parse_quantity("3.5") == 3
    assert _product_parse_is_active("yes") is True
    assert _product_parse_is_active("off") is False


def test_customer_body_name_contact() -> None:
    name, cp, ph, addr = _customer_body_name_contact(
        {"unit_name": " 七彩 ", "contact_person": "张三", "address": "成都"}
    )
    assert name == "七彩"
    assert cp == "张三"
    assert addr == "成都"


def test_sql_builder_helpers() -> None:
    assert "SELECT id FROM products" in _sql_select_from_where("id", "products", "id=1")
    assert "INSERT INTO products" in _sql_insert_returning("products", "name", ":name")
    assert _sql_statement_timeout_ms(5000) == "SET statement_timeout TO 5000"


def test_exc_chain_has_undefined_table() -> None:
    class UndefinedTable(Exception):
        pass

    inner = UndefinedTable("missing")
    outer = RuntimeError("wrap")
    outer.__cause__ = inner
    assert _exc_chain_has_undefined_table(outer) is True
    assert _exc_chain_has_undefined_table(RuntimeError("x")) is False


# ---------------------------------------------------------------------------
# extract_log_store_impl (mocked DB)
# ---------------------------------------------------------------------------


@contextmanager
def _mock_db(*, fetchall=None, fetchone=None, lastrowid=99, rowcount=3):
    db = MagicMock()
    result = MagicMock()
    result.fetchall.return_value = fetchall or []
    result.fetchone.return_value = fetchone
    result.lastrowid = lastrowid
    result.rowcount = rowcount
    db.execute.return_value = result

    @contextmanager
    def fake_get_db():
        yield db

    with patch("app.infrastructure.persistence.extract_log_store_impl.get_db", fake_get_db):
        yield db


def test_extract_log_find_all_paginated() -> None:
    rows = [_fake_row(id=i, file_name=f"f{i}.xlsx") for i in range(1, 4)]
    with _mock_db(fetchall=rows):
        out = SQLAlchemyExtractLogStore().find_all(page=1, per_page=2)
    assert out["success"] is True
    assert out["total"] == 3
    assert len(out["data"]) == 2


def test_extract_log_find_by_id() -> None:
    with _mock_db(fetchone=_fake_row()):
        row = SQLAlchemyExtractLogStore().find_by_id(1)
    assert row is not None
    assert row["file_name"] == "demo.xlsx"


def test_extract_log_create_and_delete() -> None:
    with _mock_db():
        created = SQLAlchemyExtractLogStore().create({"file_name": "n.xlsx", "data_type": "x"})
    assert created["success"] is True
    assert created["log_id"] == 99

    with _mock_db():
        deleted = SQLAlchemyExtractLogStore().delete(1)
    assert deleted["success"] is True


def test_extract_log_clear_old() -> None:
    with _mock_db(rowcount=5):
        out = SQLAlchemyExtractLogStore().clear_old(days=7)
    assert out["success"] is True
    assert out["deleted_count"] == 5


def test_extract_log_db_error_returns_failure() -> None:
    with patch(
        "app.infrastructure.persistence.extract_log_store_impl.get_db",
        side_effect=OperationalError(None, None, sqlite3.OperationalError("db down")),
    ):
        out = SQLAlchemyExtractLogStore().find_all()
    assert out["success"] is False
    assert out["data"] == []


# ---------------------------------------------------------------------------
# ai_chat_app_service helpers
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# workflow types / planner registry
# ---------------------------------------------------------------------------


def test_validate_plan_graph_errors() -> None:
    bad = PlanGraph(plan_id="", intent="", nodes=[])
    assert validate_plan_graph(bad) == "plan_id 不能为空"

    dup = PlanGraph(
        plan_id="p1",
        intent="报价",
        nodes=[
            WorkflowNode(node_id="a", tool_id="t", action="run"),
            WorkflowNode(node_id="a", tool_id="t", action="run"),
        ],
    )
    assert "不能重复" in (validate_plan_graph(dup) or "")

    ok = PlanGraph(
        plan_id="p1",
        intent="报价",
        nodes=[WorkflowNode(node_id="n1", tool_id="price_list", action="export")],
    )
    assert validate_plan_graph(ok) is None


def test_get_tool_registry_has_core_tools() -> None:
    reg = get_workflow_tool_registry()
    assert "shipment_orders" in reg
    assert "products" in reg
    assert reg["customers"]["actions"]["query"]["risk"] == "low"


# ---------------------------------------------------------------------------
# conversation helpers
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# misc helpers
# ---------------------------------------------------------------------------


def test_session_and_message_to_dict_variants() -> None:
    sess = _session_to_dict(
        {
            "session_id": "s1",
            "user_id": 1,
            "title": "",
            "message_count": 2,
        }
    )
    assert sess["title"] == "新会话"
    msg = _message_to_dict(("mid", "s1", 1, "user", "hi", "intent", "{}", None))
    assert msg["content"] == "hi"


def test_http_exception_to_json() -> None:
    resp = _http_exception_to_json(HTTPException(status_code=403, detail={"message": "拒绝"}))
    assert resp.status_code == 403
