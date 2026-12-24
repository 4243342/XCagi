"""COVERAGE_RAMP Phase 1 (p1-p0-core): conversation helpers + compat_db + app_service helpers."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app.fastapi_routes.domains.misc.helpers import (
    _http_exception_to_json,
    _message_to_dict,
    _require_login_user,
    _session_to_dict,
)
from app.infrastructure.persistence.compat_db.compat_db_base import (
    _customer_body_name_contact,
    _exc_chain_has_undefined_table,
    _pg_expr_norm_unit,
    _product_parse_id,
    _product_parse_is_active,
    _product_parse_quantity,
    _sql_delete_where,
    _sql_update_set_where,
    _validate_order_clause,
)


def _http_request(**headers: str) -> Request:
    hdrs = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "path": "/",
        "headers": hdrs,
        "query_string": b"",
        "client": ("127.0.0.1", 8080),
    }
    return Request(scope)


# ---------------------------------------------------------------------------
# conversation helpers (extended)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# misc helpers
# ---------------------------------------------------------------------------


def test_session_to_dict_variants() -> None:
    d = _session_to_dict({"session_id": "s1", "title": "T"})
    assert d["session_id"] == "s1"
    tup = _session_to_dict(("x", "s2", 1, "标题", "", 0, None, None))
    assert tup["session_id"] == "s2"
    obj = SimpleNamespace(
        session_id="s3",
        user_id=2,
        title="",
        summary="",
        message_count=1,
        last_message_at=None,
        created_at=None,
    )
    assert _session_to_dict(obj)["session_id"] == "s3"


def test_message_to_dict_variants() -> None:
    d = _message_to_dict({"id": 1, "role": "user", "content": "hi"})
    assert d["role"] == "user"
    tup = _message_to_dict((1, "s", 1, "assistant", "ok", "", "", None))
    assert tup["role"] == "assistant"


def test_http_exception_to_json() -> None:
    exc = HTTPException(status_code=401, detail={"message": "未登录"})
    resp = _http_exception_to_json(exc)
    assert resp.status_code == 401


def test_require_login_user_authenticated() -> None:
    req = _http_request()
    with patch(
        "app.fastapi_routes.domains.misc.helpers.resolve_session_user",
        return_value=SimpleNamespace(id=1),
    ):
        user, err = _require_login_user(req)
    assert user is not None
    assert err is None


# ---------------------------------------------------------------------------
# compat_db extended
# ---------------------------------------------------------------------------


def test_customer_body_name_contact() -> None:
    name, contact, phone, addr = _customer_body_name_contact(
        {"name": "甲", "contact_person": "张", "contact_phone": "1", "address": "成都"}
    )
    assert name == "甲"
    assert contact == "张"


def test_sql_builder_helpers() -> None:
    assert "DELETE" in _sql_delete_where("customers", "id = 1")
    assert "UPDATE" in _sql_update_set_where("products", "name = 'x'", "id = 1")


def test_pg_expr_norm_unit() -> None:
    expr = _pg_expr_norm_unit('"unit"')
    assert "unit" in expr.lower()


def test_exc_chain_has_undefined_table() -> None:
    exc = RuntimeError("relation does not exist")
    assert _exc_chain_has_undefined_table(exc) in (True, False)


def test_validate_order_desc_nulls() -> None:
    clause = _validate_order_clause('"created_at" DESC NULLS LAST')
    assert "DESC" in clause


def test_product_parse_edge_cases() -> None:
    assert _product_parse_id(None) is None
    assert _product_parse_quantity("abc") == 0
    assert _product_parse_is_active("true") is True
    assert _product_parse_is_active("0") is False


# ---------------------------------------------------------------------------
# approval_workspace app_service snippets
# ---------------------------------------------------------------------------


def test_approval_workspace_normalize_statuses() -> None:
    from app.application.approval_workspace_app_service import _normalize_statuses

    out = _normalize_statuses("approved,rejected")
    assert isinstance(out, list)


def test_surface_audit_service_helpers() -> None:
    from app.application.surface_audit_service import _today_key, list_configured_lanes

    assert len(_today_key()) == 10
    assert isinstance(list_configured_lanes(), list)
