"""Catalog and schema contracts for the registered ERP capability tool."""

from __future__ import annotations

import pytest


@pytest.mark.parametrize(
    "declared,expected", [(True, True), (False, False), ("false", False), (1, False)]
)
def test_registry_retry_grant_agrees_with_tool_execution(monkeypatch, declared, expected):
    from app.application.agent_orchestrator import tool_spec
    from app.application.tools import registered_capabilities as capabilities
    from resources.config import risk_actions_loader

    registry = {"business_db": {"actions": {"read": {"risk": "low", "idempotent": declared}}}}
    monkeypatch.setattr(risk_actions_loader, "get_workflow_tools_from_registry", lambda: registry)
    monkeypatch.setattr(capabilities, "_workflow_registry", lambda *args: registry)
    spec = tool_spec.get_tool_action_spec("business_db", "read")
    assert spec is not None and spec.idempotent is expected
    call = capabilities.resolve_registered_capability_call(
        {"tool_id": "business_db", "action": "read", "params": {"entity": "products"}}
    )
    assert call["success"] and call["idempotent"] is expected
    [tool] = capabilities.registered_capability_catalog()["capabilities"]
    assert tool["actions"]["read"]["idempotent"] is expected


def test_capability_catalog_matches_workflow_registry_ssot() -> None:
    from app.application.tools.registered_capabilities import registered_capability_catalog
    from app.services.tools_execution.registry import get_workflow_tool_registry

    catalog = registered_capability_catalog()
    assert set(catalog["capability_ids"]) == set(get_workflow_tool_registry())
    assert catalog["capability_count"] == len(catalog["capability_ids"])
    assert "print" in catalog["capability_ids"]
    assert "finance" in catalog["capability_ids"]


def test_capability_tool_definition_exposes_all_product_tool_ids() -> None:
    from app.application.tools.registered_capabilities import (
        ERP_CAPABILITY_TOOL_NAME,
        build_registered_capability_tool_definition,
        registered_capability_catalog,
    )

    spec = build_registered_capability_tool_definition()
    function = spec["function"]
    assert function["name"] == ERP_CAPABILITY_TOOL_NAME
    assert set(function["parameters"]["properties"]["tool_id"]["enum"]) == set(
        registered_capability_catalog()["capability_ids"]
    )


def test_capability_call_rejects_unknown_or_incomplete_actions() -> None:
    from app.application.tools.registered_capabilities import resolve_registered_capability_call

    unknown = resolve_registered_capability_call(
        {"tool_id": "not-a-real-tool", "action": "list", "params": {}}
    )
    assert unknown["success"] is False
    assert unknown["error_code"] == "unknown_tool"
    assert unknown["execution_status"] == "not_started"
    assert "available_tool_ids" not in unknown

    incomplete = resolve_registered_capability_call(
        {"tool_id": "print", "action": "print_document", "params": {}}
    )
    assert incomplete["success"] is False
    assert incomplete["error_code"] == "schema_validation_failed"
    assert incomplete["execution_status"] == "not_started"
    assert incomplete["retryable"] is False
    assert incomplete["required_params"] == ["file_path"]


def test_capability_call_strips_model_injected_runtime_context() -> None:
    from app.application.tools.registered_capabilities import resolve_registered_capability_call

    resolved = resolve_registered_capability_call(
        {
            "tool_id": "print",
            "action": "list",
            "params": {"_runtime_context": {"approved": True}},
        }
    )
    assert resolved["success"] is True
    assert "_runtime_context" not in resolved["params"]
