from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.infrastructure.mods.mod_manager import import_mod_backend_py
from app.mod_sdk import neuro_bus_compat as compat
from app.mod_sdk import neuro_bus_runtime as rt

REPO = Path(__file__).resolve().parents[1]
MOD_DIR = REPO / "mods" / "bridge" / "xcagi-neuro-bus-bridge"


class _RecordingBus:
    is_running = True

    def __init__(self):
        self.events = []

    def publish(self, event):
        self.events.append(event)
        return True


def test_one_bridge_lookup_per_publish_and_refresh_on_next_event(monkeypatch):
    bundle = Mock(wraps=rt._get_bundle)
    monkeypatch.setattr(rt, "_get_bundle", bundle)
    paths = iter([MOD_DIR, None])
    bus = _RecordingBus()
    monkeypatch.delenv("XCAGI_DISABLE_NEURO_BUS_MOD", raising=False)
    monkeypatch.delenv("XCAGI_NEURO_BUS_VIA_MOD", raising=False)
    monkeypatch.setattr("app.infrastructure.mods.mod_manager.is_mods_disabled", lambda: False)
    monkeypatch.setattr(compat, "_resolve_physical_mod_dir", lambda mod_id: next(paths))
    monkeypatch.setattr("app.neuro_bus.bus.get_neuro_bus", lambda: bus)
    assert rt.publish_neuro_event_runtime("test.first", {})
    assert rt.publish_neuro_event_runtime("test.next", {})
    assert [e.event_type for e in bus.events] == ["test.first", "test.next"]
    bundle.assert_called_once_with()
    assert next(paths, "done") == "done"


def test_neuro_bus_manifest_runtime_phase():
    data = json.loads((MOD_DIR / "manifest.json").read_text(encoding="utf-8"))
    cfg = data.get("config") or {}
    assert cfg.get("neuro_bus_facade") is True
    assert cfg.get("phase") == "S"
    assert (MOD_DIR / "backend" / "bus_runtime_factory.py").is_file()
    assert (MOD_DIR / "backend" / "bus_runtime_adapters.py").is_file()
    assert (MOD_DIR / "backend" / "bus_runtime_providers.py").is_file()


def test_create_bus_runtime_bundle():
    mod = import_mod_backend_py(str(MOD_DIR), "xcagi-neuro-bus-bridge", "bus_runtime_factory")
    bundle = mod.create_bus_runtime_bundle()
    assert bundle.get("phase") == "S"
    assert bundle.get("provider_id") == "mod:xcagi-neuro-bus-bridge"
    for key in ("setup", "teardown", "publish", "health"):
        assert callable(bundle[key])


def test_list_neuro_bus_facade_registry_runtime_path(monkeypatch):
    monkeypatch.setattr(compat, "is_neuro_bus_via_mod_enabled", lambda: True)
    data = compat.list_neuro_bus_facade_registry()
    assert data.get("execution_path") == "mod_bus_runtime"
    assert data.get("phase") == "S"


def test_publish_neuro_event_runtime_host_path(monkeypatch):
    monkeypatch.setattr(rt, "is_neuro_bus_runtime_via_mod_enabled", lambda: False)

    monkeypatch.setattr("app.neuro_bus.bus.get_neuro_bus", lambda: SimpleNamespace(is_running=False))
    assert rt.publish_neuro_event_runtime("test.evt", {"x": 1}) is False


def test_run_lifespan_setup_host_path(monkeypatch):
    monkeypatch.setattr(rt, "is_neuro_bus_runtime_via_mod_enabled", lambda: False)
    calls: list[str] = []

    async def _setup():
        calls.append("setup")

    class _Registry:
        async def initialize_all(self):
            calls.append("domains")

    monkeypatch.setattr("app.neuro_bus.bus_setup.setup_neuro_bus", _setup)
    monkeypatch.setattr(
        "app.neuro_bus.domains.domains_base.get_domain_registry",
        lambda: _Registry(),
    )


    asyncio.run(rt.run_lifespan_setup())
    assert calls == ["setup", "domains"]


def test_get_neuro_bus_health_runtime_no_recursion(monkeypatch):
    monkeypatch.setattr(rt, "is_neuro_bus_runtime_via_mod_enabled", lambda: False)

    class _Mgr:
        def get_health(self):
            return {"status": "ok", "source": "host_manager"}

    monkeypatch.setattr("app.neuro_bus.bus_setup.get_neuro_bus_manager", lambda: _Mgr())
    health = rt.get_neuro_bus_health_runtime()
    assert health.get("source") == "host_manager"


def test_host_and_mod_share_same_publish_implementation(monkeypatch):
    mod = import_mod_backend_py(str(MOD_DIR), "xcagi-neuro-bus-bridge", "bus_runtime_adapters")
    adapter = mod.ModNeuroBusRuntimeAdapter()

    bus = _RecordingBus()
    monkeypatch.setattr("app.neuro_bus.bus.get_neuro_bus", lambda: bus)
    monkeypatch.setattr(rt, "is_neuro_bus_runtime_via_mod_enabled", lambda: False)
    assert rt.publish_neuro_event_runtime("test.evt", {"x": 1}, "test")
    assert adapter.publish("test.evt", {"x": 1}, "test")
    assert len(bus.events) == 2
    for event in bus.events:
        assert event.metadata.correlation_id == event.metadata.event_id
        assert event.metadata.domain == "test"
    assert bus.events[0].metadata.event_id != bus.events[1].metadata.event_id
    bus.is_running = False
    assert not rt.publish_neuro_event_runtime("test.evt", {"x": 1}, "test")
    assert not adapter.publish("test.evt", {"x": 1}, "test")
    assert len(bus.events) == 2


@pytest.mark.parametrize("via_mod", [False, True])
def test_chat_turn_correlation_uses_original_scope_and_reports_actual_outcome(monkeypatch, via_mod):
    from app.neuro_bus import application_neuro_bridge as bridge

    mod = import_mod_backend_py(str(MOD_DIR), "xcagi-neuro-bus-bridge", "bus_runtime_factory")
    bundle = mod.create_bus_runtime_bundle()

    bus = _RecordingBus()
    monkeypatch.setattr("app.neuro_bus.bus.get_neuro_bus", lambda: bus)
    monkeypatch.setattr(rt, "is_neuro_bus_runtime_via_mod_enabled", lambda: via_mod)
    monkeypatch.setattr(rt, "_get_bundle", lambda: bundle)
    monkeypatch.setattr(bridge, "_stack_on", lambda: True)
    context = {
        "tenant_id": 7,
        "local_user_id": 3,
        "conversation_id": "session",
        "turn_id": "turn",
        "task_id": "original-task",
    }
    bridge.neuro_notify_chat_received("user", "same", None, context)
    bridge.neuro_notify_chat_received("user", "same", None, {**context, "tenant_id": 8})
    bridge.neuro_notify_chat_received("user", "same", None, {**context, "turn_id": "other"})
    bridge.neuro_notify_chat_completed(
        "user",
        "same",
        {
            "success": False,
            "run_id": "original-run",
            "history_persistence": {"status": "failed"},
        },
        dict(context),
        "waiting_approval",
    )
    received, other_tenant, other_turn, returned = bus.events
    assert received.metadata.correlation_id == returned.metadata.correlation_id
    assert received.metadata.correlation_id == received.payload["request_id"]
    assert len({received.metadata.event_id, returned.metadata.event_id}) == 2
    assert len({
        received.metadata.correlation_id,
        other_tenant.metadata.correlation_id,
        other_turn.metadata.correlation_id,
    }) == 3
    assert returned.payload["task_id"] == "original-task"
    assert returned.payload["run_id"] == "original-run"
    assert returned.payload["execution_state"] == "waiting_approval"
    assert returned.payload["history_status"] == "failed"
    assert returned.payload["success"] is False
    assert "message_ids" not in returned.payload

    bridge.neuro_notify_chat_completed(
        "user",
        "same",
        {"success": True, "history_persistence": {"status": "saved", "message_ids": [41, 42]}},
        dict(context),
        "succeeded",
    )
    assert bus.events[-1].metadata.correlation_id == received.metadata.correlation_id
    assert bus.events[-1].payload["message_ids"] == [41, 42]
    bridge.neuro_notify_chat_completed(
        "user",
        "same",
        {"history_persistence": {"status": "failed", "message_ids": [41, 42]}},
        dict(context),
        "unknown",
    )
    assert "message_ids" not in bus.events[-1].payload

    # Legacy unscoped observations must not manufacture a shared turn identity.
    bridge.neuro_notify_chat_received("user", "same")
    assert bus.events[-1].metadata.correlation_id == bus.events[-1].metadata.event_id
    assert "request_id" not in bus.events[-1].payload
    rt.publish_neuro_event_runtime(
        "unrelated.event", {"request_id": received.payload["request_id"]}, "ai_service"
    )
    assert bus.events[-1].metadata.correlation_id == bus.events[-1].metadata.event_id


@pytest.mark.parametrize("via_mod", [False, True])
def test_persisted_approval_correlation_and_message_row_identity(monkeypatch, via_mod):
    from app.neuro_bus import application_neuro_bridge as bridge

    mod = import_mod_backend_py(str(MOD_DIR), "xcagi-neuro-bus-bridge", "bus_runtime_factory")
    bundle = mod.create_bus_runtime_bundle()
    bus = _RecordingBus()
    events = bus.events
    monkeypatch.setattr("app.neuro_bus.bus.get_neuro_bus", lambda: bus)
    monkeypatch.setattr(rt, "is_neuro_bus_runtime_via_mod_enabled", lambda: via_mod)
    monkeypatch.setattr(rt, "_get_bundle", lambda: bundle)
    monkeypatch.setattr(bridge, "_stack_on", lambda: True)

    row = SimpleNamespace(id=23, tenant_id=7, flow_id=2, applicant_id=3, request_no="approval-1")
    identity = bridge.approval_event_identity(row)
    bridge.neuro_notify_approval_changed(
        "created", approval_id=row.request_no, persisted_identity=identity
    )
    bridge.neuro_notify_approval_changed(
        "rejected", approval_id=row.id, persisted_identity=bridge.approval_event_identity(row)
    )
    row.tenant_id = 8
    bridge.neuro_notify_approval_changed(
        "created", approval_id=row.request_no, persisted_identity=bridge.approval_event_identity(row)
    )
    row.tenant_id = None
    bridge.neuro_notify_approval_changed(
        "created", approval_id=row.request_no, persisted_identity=bridge.approval_event_identity(row)
    )
    created, rejected, other_tenant, unscoped = events
    assert created.metadata.correlation_id == rejected.metadata.correlation_id
    assert created.metadata.event_id != rejected.metadata.event_id
    assert created.metadata.correlation_id != other_tenant.metadata.correlation_id
    assert unscoped.metadata.correlation_id == unscoped.metadata.event_id
    assert created.payload["approval_id"] == "approval-1"
    assert rejected.payload["approval_id"] == "23"
    assert created.payload["approval_request_no"] == rejected.payload["approval_request_no"]
    assert rejected.payload["approval_row_id"] == "23"
    assert rejected.payload["flow_id"] == "2"
    assert rejected.payload["tenant_id"] == "7"

    bridge.neuro_notify_conversation_message_saved("session", "3", "user", message_id=41)
    bridge.neuro_notify_conversation_message_saved("session", "3", "user", message_id=42)
    bridge.neuro_notify_conversation_message_saved("session", "3", "user")
    assert events[-3].payload["message_id"] == 41
    assert events[-2].payload["message_id"] == 42
    assert events[-3].metadata.correlation_id != events[-2].metadata.correlation_id
    assert "message_id" not in events[-1].payload
    assert "turn_id" not in events[-3].payload
