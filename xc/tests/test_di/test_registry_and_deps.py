"""app/di/registry 与 fastapi_deps 单测（Phase 4 长尾）。"""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from app.di.registry import (
    ServiceContainer,
    get_service_registry,
    reset_service_registry,
    set_service_registry,
)


@pytest.fixture(autouse=True)
def _isolate_registry():
    reset_service_registry()
    yield
    reset_service_registry()


class TestServiceRegistry:
    def test_get_creates_singleton(self):
        a = get_service_registry()
        b = get_service_registry()
        assert a is b
        assert isinstance(a, ServiceContainer)

    def test_set_replaces_registry(self):
        custom = ServiceContainer()
        set_service_registry(custom)
        assert get_service_registry() is custom

    def test_reset_drops_then_rebuilds(self):
        first = get_service_registry()
        reset_service_registry()
        second = get_service_registry()
        assert first is not second

    def test_invalidate_shipment_wiring_clears_lazy_attrs(self):
        container = get_service_registry()
        container._shipment_application_service_core = object()
        container._shipment_event_primary_facade = object()
        container.invalidate_shipment_wiring()
        assert container._shipment_application_service_core is None
        assert container._shipment_event_primary_facade is None


