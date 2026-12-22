"""里程碑 M：NeuroBus 诊断 API 经 ``xcagi-neuro-bus-bridge`` 门面。"""

from __future__ import annotations

from collections.abc import Callable
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from app.utils.deployment import env_flag
from app.utils.operational_errors import RECOVERABLE_ERRORS

from .mod_source_paths import read_bridge_manifest
from .mod_views_compat import _resolve_mod_dir as _resolve_physical_mod_dir

NEURO_BUS_BRIDGE_MOD_ID = "xcagi-neuro-bus-bridge"

_bridge_lookup: ContextVar[Callable[[str], Path | None] | None] = ContextVar(
    "neuro_bridge_lookup", default=None
)

HOST_PREFIXES = ["/api/neurobus", "/api/neuro"]
FACADE_PREFIX = f"/api/mod/{NEURO_BUS_BRIDGE_MOD_ID}"


def _resolve_mod_dir() -> Path | None:
    return (_bridge_lookup.get() or _resolve_physical_mod_dir)(NEURO_BUS_BRIDGE_MOD_ID)


def _read_manifest() -> dict[str, Any]:
    return read_bridge_manifest(_resolve_mod_dir())


def is_neuro_bus_mod_installed() -> bool:
    # Runs on every traced service call (including session resolution), so it must
    # not rebuild the full Mod catalog; a registry lookup plus one stat is enough.
    try:
        from app.infrastructure.mods.mod_manager import is_mods_disabled

        if is_mods_disabled():
            return False
    except RECOVERABLE_ERRORS:
        pass
    return _resolve_mod_dir() is not None


def is_neuro_bus_via_mod_enabled() -> bool:
    if env_flag("XCAGI_DISABLE_NEURO_BUS_MOD"):
        return False
    if env_flag("XCAGI_NEURO_BUS_VIA_MOD"):
        return True
    if not is_neuro_bus_mod_installed():
        return False
    cfg = _read_manifest().get("config") or {}
    return isinstance(cfg, dict) and cfg.get("neuro_bus_facade") is True


def list_neuro_bus_facade_registry() -> dict[str, Any]:
    via = is_neuro_bus_via_mod_enabled()
    cfg = _read_manifest().get("config")
    raw = cfg.get("domains") if isinstance(cfg, dict) else None
    domains = [str(x) for x in raw if str(x).strip()] if isinstance(raw, list) else []
    endpoints = [
        "GET /neurobus/health",
        "GET /neurobus/stats",
        "GET /registry",
        "GET /handlers/registry",
        "GET /handlers/catalog",
        "POST /events/publish",
    ]
    handlers_via_mod = False
    handler_registry: dict[str, Any] = {}
    try:
        from app.mod_sdk.neuro_bus_handler_registry import (
            is_neuro_bus_handlers_via_mod_enabled,
            list_neuro_bus_handler_registry,
        )

        handlers_via_mod = is_neuro_bus_handlers_via_mod_enabled()
        handler_registry = list_neuro_bus_handler_registry()
    except RECOVERABLE_ERRORS:
        pass
    return {
        "success": True,
        "mod_id": NEURO_BUS_BRIDGE_MOD_ID,
        "host_prefixes": list(HOST_PREFIXES),
        "facade_prefix": FACADE_PREFIX,
        "endpoint_count": len(endpoints),
        "endpoints": endpoints,
        "domains": domains,
        "execution_via_mod_facade": via,
        "execution_path": "mod_bus_runtime" if via else "host.neuro_bus",
        "runtime_via_mod": via,
        "handlers_via_mod": handlers_via_mod,
        "handler_registry": handler_registry,
        "delegate": "mod.bus_runtime_factory (S)",
        "handler_delegate": "host.neuro_bus.domains.*_domain_handlers",
        "phase": "S" if via else ("N" if handlers_via_mod else "M+"),
        "note": "S：lifespan/publish 经 Mod 运行时 bundle；实现仍委托宿主 neuro_bus。",
    }


__all__ = [
    "FACADE_PREFIX",
    "HOST_PREFIXES",
    "NEURO_BUS_BRIDGE_MOD_ID",
    "is_neuro_bus_mod_installed",
    "is_neuro_bus_via_mod_enabled",
    "list_neuro_bus_facade_registry",
]
