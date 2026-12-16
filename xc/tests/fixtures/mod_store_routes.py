"""Shared module-store test dependencies and catalog HTTP client."""

from __future__ import annotations

import importlib
import sys
import types
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import FastAPI
from starlette.testclient import TestClient


def _ensure_stub(name: str, attrs: dict | None = None) -> types.ModuleType:
    if name in sys.modules:
        return sys.modules[name]
    try:
        return importlib.import_module(name)
    except ImportError:
        pass
    mod = types.ModuleType(name)
    mod.__path__ = []  # mark as package so submodule imports don't raise "not a package"
    for k, v in (attrs or {}).items():
        setattr(mod, k, v)
    sys.modules[name] = mod
    return mod


# Parent package stubs (must come first so dotted children can be registered)
for _pkg in [
    "app",
    "app.application",
    "app.shell",
    "app.utils",
    "app.mod_sdk",
    "app.infrastructure",
    "app.infrastructure.mods",
    "app.enterprise",
]:
    _ensure_stub(_pkg)

# --- operational_errors (needed at module level) ---
_ensure_stub(
    "app.utils.operational_errors",
    {
        "RECOVERABLE_ERRORS": (
            OSError,
            ValueError,
            RuntimeError,
            ImportError,
            KeyError,
            AttributeError,
            TypeError,
            LookupError,
            ConnectionError,
            TimeoutError,
        ),
    },
)

# --- catalog app ---
_ensure_stub(
    "app.application.mod_store_catalog_app",
    {
        "catalog_base_url": lambda: "https://catalog.example.com",
        "catalog_get_json": AsyncMock(return_value={}),
        "catalog_download_to": AsyncMock(return_value=None),
        "fetch_market_catalog_page": AsyncMock(return_value={"items": [], "total": 0}),
        "iter_catalog_packages": MagicMock(),
        "normalize_package_zip_path": lambda p: p,
        "sync_modstore_library_to_local": AsyncMock(
            return_value={"success": True, "message": "ok", "data": {}}
        ),
        "is_public_catalog_row": lambda row: True,
        "market_item_to_package_row": lambda raw: raw,
    },
)

# --- shell mods catalog ---
_ensure_stub(
    "app.shell.mods_catalog",
    {"list_mod_items": MagicMock(return_value=[])},
)

# --- host_foundation ---
_ensure_stub(
    "app.mod_sdk.host_foundation",
    {
        "HOST_FOUNDATION_EMPLOYEE_PACK_ID": "xcagi-host-foundation-employee",
        "host_foundation_catalog_row": lambda installed=False: {
            "id": "xcagi-host-foundation-employee",
            "name": "Host Foundation",
            "version": "1.0.0",
            "author": "XCAGI",
            "description": "",
            "is_installed": installed,
            "source": "remote",
            "catalog_base_url": "https://catalog.example.com",
            "public_listing": False,
        },
        "is_host_foundation_pack_installed": MagicMock(return_value=False),
        "is_infrastructure_mod_hidden_from_store": MagicMock(return_value=False),
        "catalog_store_collection": MagicMock(return_value=""),
        "inject_aux_employee_pack_rows": MagicMock(),
        "is_host_foundation_employee_pack": MagicMock(return_value=False),
        "is_aux_employee_pack_mod_id": MagicMock(return_value=False),
        "install_aux_employee_pack_from_repo_seed": MagicMock(return_value=(True, "ok")),
        "materialize_host_foundation_bridges": MagicMock(
            return_value={"ready": True, "installed_count": 1, "expected_count": 1}
        ),
    },
)

# --- industry_seed ---
_ensure_stub(
    "app.mod_sdk.industry_seed",
    {
        "install_industry_seed_with_fallback": AsyncMock(
            return_value={"success": True, "message": "installed"}
        )
    },
)

# --- customer_delivery_seed ---
_ensure_stub(
    "app.mod_sdk.customer_delivery_seed",
    {
        "install_customer_delivery_seed_package": AsyncMock(
            return_value={"success": True, "message": "delivered"}
        )
    },
)

# --- employee_runtime ---
_ensure_stub(
    "app.mod_sdk.employee_runtime",
    {"refresh_employee_pack_runtime": MagicMock(return_value={"refreshed": True})},
)

# --- edition_policy ---
_ensure_stub(
    "app.mod_sdk.edition_policy",
    {"resolve_edition": MagicMock(return_value="generic")},
)

# --- edition_bootstrap ---
_ensure_stub(
    "app.mod_sdk.edition_bootstrap",
    {
        "bootstrap_edition_pack": AsyncMock(
            return_value={"ready": True, "installed_count": 1, "expected_count": 1}
        )
    },
)

# --- product_skus ---
_ensure_stub(
    "app.mod_sdk.product_skus",
    {"assert_bootstrap_edition_allowed": MagicMock(return_value=None)},
)

# --- enterprise mod_entitlements ---
_ensure_stub(
    "app.enterprise.mod_entitlements",
    {
        "enterprise_mod_filter_active": MagicMock(return_value=False),
        "sync_entitlements_from_request": AsyncMock(return_value=None),
        "get_cached_entitled_client_mod_ids": MagicMock(return_value=set()),
    },
)

# --- infrastructure mods stubs ---
_mm_mock = MagicMock(
    install_mod_package=MagicMock(return_value=(True, "installed", None)),
    uninstall_mod=MagicMock(return_value=(True, "uninstalled")),
)
_ensure_stub(
    "app.infrastructure.mods.mod_manager",
    {"get_mod_manager": MagicMock(return_value=_mm_mock)},
)
_ensure_stub(
    "app.infrastructure.mods.employee_registry",
    {
        "get_employee_registry": MagicMock(
            return_value=MagicMock(
                mods_root="/tmp/mods",
                install_from_package=MagicMock(return_value=(True, "ok")),
            )
        ),
        "employees_root": MagicMock(return_value="/tmp/employees"),
    },
)
_ensure_stub(
    "app.infrastructure.mods.artifact_constants",
    {"ARTIFACT_EMPLOYEE_PACK": "employee_pack"},
)
_ensure_stub(
    "app.infrastructure.mods.artifact_package",
    {"peek_artifact": MagicMock(return_value="mod")},
)


def load_store_routes(*, market_session):
    """Prepare the session dependencies used by the market HTTP controls."""
    if market_session:
        _ensure_stub(
            "app.application.market_account",
            {"resolve_valid_market_access_token": AsyncMock(return_value="market-tok")},
        )
        _ensure_stub("app.infrastructure.auth")
        _ensure_stub(
            "app.infrastructure.auth.dependencies",
            {"session_id_from_request": MagicMock(return_value="sid")},
        )
    return importlib.import_module("app.fastapi_routes.mod_store_routes")


def store_client():
    app = FastAPI()
    app.include_router(importlib.import_module("app.fastapi_routes.mod_store_routes").router)
    return TestClient(app, raise_server_exceptions=False)


def catalog_rows(available=None, installed=None):
    routes = importlib.import_module("app.fastapi_routes.mod_store_routes")
    return patch.object(
        routes, "_combined_rows", AsyncMock(return_value=(available or [], installed or []))
    )
