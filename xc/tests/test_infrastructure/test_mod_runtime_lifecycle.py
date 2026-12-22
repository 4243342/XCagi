"""Observe dependency ordering and callback ownership through the public ModManager."""

from __future__ import annotations

import json
import sys
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from threading import Event

import pytest

from app.infrastructure.mods import mod_manager
from app.infrastructure.mods.hooks import HookManager, get_hook_manager
from app.infrastructure.mods.registry import ModRegistry


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    root = tmp_path / "mods"
    manager = mod_manager.ModManager(str(root))
    registry = ModRegistry()
    monkeypatch.setattr(mod_manager, "get_mod_registry", lambda: registry)
    monkeypatch.setattr(manager, "all_mods_roots", lambda: [str(root)])
    monkeypatch.setattr(HookManager, "_instance", HookManager())
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(
        "app.enterprise.mod_entitlements.is_mod_visible_for_enterprise", lambda mid: mid != "hidden"
    )
    return root, manager


def _package(root: Path, mod_id: str, **manifest) -> Path:
    directory = root / mod_id
    directory.mkdir()
    (directory / "manifest.json").write_text(
        json.dumps({"id": mod_id, "name": mod_id, "version": "1", **manifest}),
        encoding="utf-8",
    )
    return directory


def test_load_all_resolves_transitive_dependencies_and_legacy_lists(runtime):
    root, manager = runtime
    _package(root, "consumer", primary=True, dependencies=["middle"])
    _package(root, "middle", dependencies={"provider": "*"})
    _package(root, "provider")

    assert manager.load_all_mods() == ["provider", "middle", "consumer"]
    assert manager.get_recent_load_failures() == []
    assert manager.load_all_mods() == ["provider", "middle", "consumer"]


def test_unresolved_dependencies_are_reported_once_and_independent_package_loads(runtime):
    root, manager = runtime
    _package(root, "cycle-a", dependencies=["cycle-b"])
    _package(root, "cycle-b", dependencies=["cycle-a"])
    _package(root, "denied-dependent", dependencies=["hidden"])
    _package(root, "hidden")
    _package(root, "missing-dependent", dependencies=["missing"])
    _package(root, "standalone")

    assert manager.load_all_mods() == ["standalone"]
    failures = manager.get_recent_load_failures()
    assert sorted((failure["mod_id"], failure["stage"]) for failure in failures) == [
        ("cycle-a", "dependencies"),
        ("cycle-b", "dependencies"),
        ("denied-dependent", "dependencies"),
        ("missing-dependent", "dependencies"),
    ]


def test_unload_and_reload_deliver_manifest_hook_once_per_active_owner(runtime):
    root, manager = runtime
    hooks = get_hook_manager()
    calls = []
    hooks.subscribe("change", lambda seen: seen.append("host"))
    for mod_id in ("audit", "report"):
        directory = _package(root, mod_id, hooks={"change": "events.on_change"})
        backend = directory / "backend"
        backend.mkdir()
        (backend / "events.py").write_text(
            f"def on_change(seen):\n    seen.append({mod_id!r})\n", encoding="utf-8"
        )
    assert manager.load_all_mods() == ["audit", "report"]
    hooks.trigger("change", calls)
    assert calls == ["host", "audit", "report"]
    calls.clear()

    assert manager.unload_mod("audit")
    assert manager.unload_mod("audit")
    hooks.trigger("change", calls)
    assert calls == ["host", "report"]
    calls.clear()

    assert manager.load_mod("audit")
    assert manager.load_mod("audit")
    hooks.trigger("change", calls)
    assert calls == ["host", "report", "audit"]


def test_mod_unloaded_by_an_earlier_hook_is_skipped_in_the_same_delivery(runtime):
    root, manager = runtime
    hooks = get_hook_manager()
    seen = []
    hooks.subscribe("change", lambda: manager.unload_mod("listener"))
    directory = _package(root, "listener", hooks={"change": "events.receive"})
    backend = directory / "backend"
    backend.mkdir()
    (backend / "events.py").write_text(
        "def receive(): raise AssertionError('unloaded hook ran')\n", encoding="utf-8"
    )
    assert manager.load_mod("listener")
    hooks.subscribe("change", lambda: seen.append("active"))

    hooks.trigger("change")
    assert seen == ["active"]


def test_unsubscribe_then_register_same_callable_does_not_revive_old_delivery():
    hooks = HookManager()
    seen = []
    started, finish = Event(), Event()

    def in_flight():
        started.set()
        assert finish.wait(5)
        seen.append("finished")

    def receiver():
        seen.append("receiver")

    hooks.subscribe("change", in_flight, mod_id="first")
    hooks.subscribe("change", receiver, mod_id="second")

    def replace():
        hooks.unsubscribe_mod("first")
        hooks.unsubscribe("change", receiver)
        hooks.subscribe("change", receiver, mod_id="second")

    with ThreadPoolExecutor(max_workers=2) as pool:
        delivery = pool.submit(hooks.trigger, "change")
        try:
            assert started.wait(5)
            pool.submit(replace).result(timeout=5)
        finally:
            finish.set()
        delivery.result(timeout=5)
    assert seen == ["finished"]
    hooks.trigger("change")
    assert seen == ["finished", "receiver"]


def test_unnamed_callable_failures_keep_later_duplicate_host_subscriptions(caplog):
    hooks = HookManager()
    seen = []

    class FailingHandler:
        def __call__(self):
            raise OSError("temporary hook failure")

    failing = FailingHandler()
    hooks.subscribe("change", partial(failing))
    hooks.subscribe("change", failing)

    def healthy():
        seen.append("ok")

    hooks.subscribe("change", healthy)
    hooks.subscribe("change", healthy)
    hooks.trigger("change")
    assert seen == ["ok", "ok"]
    assert hooks.list_subscribers("change") == ["partial", "FailingHandler", "healthy", "healthy"]
    assert "partial" in caplog.text and "FailingHandler" in caplog.text
    hooks.unsubscribe("change", healthy)
    assert hooks.list_subscribers("change")[-1:] == ["healthy"]
    hooks.trigger("change")
    assert seen == ["ok", "ok", "ok"]


@pytest.mark.parametrize("fail", [True, False])
def test_dynamic_init_subscription_follows_its_mod(runtime, fail, request):
    root, manager = runtime
    directory = _package(root, "listener", backend={"entry": "entry", "init": "register"})
    backend = directory / "backend"
    backend.mkdir()
    (backend / "entry.py").write_text(
        "from app.infrastructure.mods.hooks import subscribe\n"
        "def receive(seen): seen.append('dynamic')\n"
        "def register():\n"
        "    subscribe('change', receive)\n"
        + ("    raise OSError('initialization interrupted')\n" if fail else ""),
        encoding="utf-8",
    )
    from app.infrastructure.mods import missing_local_state
    from app.runtime_integrity import runtime_integrity_snapshot

    missing_local_state.mark_mod_missing_locally("listener")
    request.addfinalizer(lambda: missing_local_state.clear_mod_missing_locally("listener"))
    assert manager.load_mod("listener") is (not fail)
    issues = {item["component"] for item in runtime_integrity_snapshot()["failures"]}
    assert ("industry_mod:listener" in issues) is fail
    calls = []
    get_hook_manager().trigger("change", calls)
    assert calls == ([] if fail else ["dynamic"])
    if not fail:
        assert manager.unload_mod("listener")
        calls.clear()
        get_hook_manager().trigger("change", calls)
        assert calls == []


def test_plugin_type_error_during_init_never_registers_a_working_plugin(runtime):
    root, manager = runtime
    directory = _package(root, "broken-init", backend={"entry": "entry", "init": "initialize"})
    backend = directory / "backend"
    backend.mkdir()
    (backend / "entry.py").write_text(
        "from app.infrastructure.mods.hooks import subscribe\n"
        "def initialize(app, mod_id):\n"
        "    subscribe('change', lambda seen: seen.append(mod_id))\n"
        "    raise TypeError('unusable plugin configuration')\n",
        encoding="utf-8",
    )
    assert manager.load_mod("broken-init") is False
    assert manager.get_mod("broken-init") is None
    assert manager.get_recent_load_failures()[0]["stage"] == "backend"
    assert "unusable plugin configuration" in manager.get_recent_load_failures()[0]["message"]
    calls = []
    get_hook_manager().trigger("change", calls)
    assert calls == []


def test_http_mount_follows_entitlement_and_dependency_admission(runtime, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    root, manager = runtime
    allowed = set()
    monkeypatch.setattr(
        "app.enterprise.mod_entitlements.is_mod_visible_for_enterprise", allowed.__contains__
    )
    directory = _package(root, "report", dependencies=["provider"], backend={"entry": "entry"})
    backend = directory / "backend"
    backend.mkdir()
    (backend / "entry.py").write_text(
        'def register_fastapi_routes(app, mod_id):\n'
        '    app.add_api_route("/reports/ready", lambda: {"provider": mod_id})\n'
    )
    _package(root, "provider")
    app = FastAPI()
    client = TestClient(app)

    def mount():
        return mod_manager._register_single_mod_http_routes(app, manager, "report")

    assert not manager.load_mod("report")
    allowed.add("report")
    assert not mount()
    assert manager.get_mod("report") is None
    assert client.get("/reports/ready").status_code == 404
    allowed.add("provider")
    assert manager.load_mod("provider")
    assert mount()
    assert client.get("/reports/ready").json() == {"provider": "report"}
    allowed.remove("report")
    assert not mount()
    assert not manager.load_mod("report")
    assert manager.unload_mod("report")
    assert not mount()
    assert manager.get_mod("report") is None
    assert client.get("/reports/ready").status_code == 404
