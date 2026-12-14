"""Browser worker startup reserves one scope without blocking unrelated sessions."""

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.application.agent_orchestrator import browser_tool_process as workers
from app.application.tools.mcp import registry


@pytest.fixture
def startup(monkeypatch):
    worker_type = workers._BrowserWorker
    config = SimpleNamespace(
        name="browser", session_start_tools={"open"}, max_sessions=5, timeout_seconds=2
    )
    entered = threading.Event()
    release = threading.Event()
    created = []
    executor = SimpleNamespace()

    class Worker:
        def __init__(self, fingerprint):
            self.fingerprint = fingerprint
            self.lost = False
            self.clean = None

        def call(self, *args, **kwargs):
            if self.lost:
                self.close()
                return workers._failure("mcp_session_lost")
            return {"success": True}

        def close(self):
            self.lost = self.clean = True
            return True

    entries = {(config.name, str(n)): Worker("original") for n in range(4)}

    def start(executor, config, scope, tool, fingerprint):
        created.append(scope)
        entered.set()
        assert release.wait(4)
        if getattr(executor, "reject_start", False):
            raise OSError("injected worker start failure")
        return Worker(fingerprint)

    monkeypatch.setattr(workers, "_WORKERS", entries)
    monkeypatch.setattr(workers, "_BrowserWorker", start)
    monkeypatch.setattr(workers.boundary, "_process_namespace_matches", lambda: True)
    monkeypatch.setattr(registry, "mcp_session_scope", lambda context: context["scope"])
    monkeypatch.setattr(registry, "browser_session_outputs", lambda *_: [])
    monkeypatch.setattr(
        workers, "_connection_identity", lambda _, ctx: (ctx["fingerprint"], "sqlite://")
    )

    def invoke(scope, fingerprint="original", budget=2):
        step = SimpleNamespace(tool_id="browser", action="open")
        return workers.execute_browser_isolated(
            executor,
            step,
            {"scope": scope, "fingerprint": fingerprint},
            time.monotonic() + budget,
            config,
        )

    return SimpleNamespace(
        config=config,
        entered=entered,
        release=release,
        created=created,
        executor=executor,
        worker_type=worker_type,
        entries=entries,
        invoke=invoke,
    )


def test_start_reserves_capacity_without_blocking_ready_sessions(startup):
    with ThreadPoolExecutor(6) as pool:
        starting = pool.submit(startup.invoke, "new")
        try:
            assert startup.entered.wait(2)
            assert startup.invoke("extra")["error_code"] == "mcp_session_limit"
            assert startup.invoke("new", budget=0.01)["error_code"] == "mcp_session_busy"
            same = pool.submit(startup.invoke, "new")
            ready = [pool.submit(startup.invoke, str(n)) for n in range(4)]
            assert [read.result(timeout=1) for read in ready] == [{"success": True}] * 4
            assert not starting.done() and startup.created == ["new"]
        finally:
            startup.release.set()
        assert same.result() == starting.result() == {"success": True}
        assert startup.created == ["new"]


def test_start_failure_releases_only_confirmed_capacity(startup):
    startup.executor.reject_start = True
    startup.release.set()
    assert startup.invoke("new")["error_code"] == "tool_worker_not_started"
    assert ("browser", "new") not in startup.entries
    # Simulate the existing process owner's explicit failed-cleanup receipt.
    startup.executor._tool_cleanup_failed = False
    original = workers._BrowserWorker

    def failed_cleanup(executor, *args):
        executor._tool_cleanup_failed = True
        return original(executor, *args)

    with patch.object(workers, "_BrowserWorker", failed_cleanup):
        assert startup.invoke("new")["error_code"] == "tool_cleanup_unresolved"
    assert startup.entries[("browser", "new")].clean is False
    assert workers.close_browser_worker_scope("new") == 0


@pytest.mark.parametrize("retire", ["close", "fingerprint"])
def test_retirement_during_start_never_dispatches_revoked_generation(startup, retire):
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(startup.invoke, "new")
        try:
            assert startup.entered.wait(2)
            reservation = startup.entries[("browser", "new")]
            called = threading.Event()
            real_close = reservation.close

            def acknowledged_retirement():
                called.set()
                return real_close()

            reservation.close = acknowledged_retirement
            retiring = (
                pool.submit(workers.close_browser_worker_scope, "new")
                if retire == "close"
                else pool.submit(startup.invoke, "new", "changed")
            )
            assert called.wait(1) and reservation.lost
            assert startup.invoke("extra")["error_code"] == "mcp_session_limit"
        finally:
            startup.release.set()
        assert first.result()["error_code"] == "mcp_session_lost"
        if retire == "close":
            assert retiring.result() == 1 and ("browser", "new") not in startup.entries
        else:
            assert retiring.result()["error_code"] == "mcp_session_lost"
            assert startup.entries[("browser", "new")].clean is True


@pytest.mark.parametrize("fail_at", [1, 2, 3, 4])
@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_partial_pipe_allocation_closes_handles_and_accounts_for_folder(
    startup, monkeypatch, tmp_path, fail_at, cleanup_fails
):
    # Allocate real OS pipe handles until the specified allocation fails.
    ctx = workers.multiprocessing.get_context("spawn")
    real_pipe = ctx.Pipe
    handles = []

    def limited_pipe(*args, **kwargs):
        if len(handles) // 2 + 1 == fail_at:
            raise OSError("synthetic descriptor limit")
        pair = real_pipe(*args, **kwargs)
        handles.extend(pair)
        return pair

    def deny_cleanup(*args, **kwargs):
        raise PermissionError("synthetic directory lock")

    monkeypatch.setattr(workers, "_BrowserWorker", startup.worker_type)
    monkeypatch.setattr(workers.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(ctx, "Event", threading.Event)
    monkeypatch.setattr(ctx, "Pipe", limited_pipe)
    startup.config.session_idle_seconds = 20
    if cleanup_fails:
        monkeypatch.setattr(workers.shutil, "rmtree", deny_cleanup)
    result = startup.invoke("new")
    assert all(handle.closed for handle in handles)
    assert len(list(tmp_path.glob("xcagi-browser-tool-*"))) == int(cleanup_fails)
    if cleanup_fails:
        assert result["error_code"] == "tool_cleanup_unresolved"
        assert startup.entries[("browser", "new")].clean is False
        startup.executor._tool_cleanup_failed = False  # an independent caller still hits the cap
        assert startup.invoke("extra")["error_code"] == "mcp_session_limit"
    else:
        assert result["error_code"] == "tool_worker_not_started"
        assert ("browser", "new") not in startup.entries


@pytest.mark.parametrize("clean", [True, False])
def test_scope_retirement_fences_all_ready_workers_before_cleanup(monkeypatch, clean):
    entered, release = threading.Event(), threading.Event()

    class Worker:
        def __init__(self, *, slow=False, clean=True):
            self.lost = False
            self.slow = slow
            self.clean = clean

        def close(self):
            self.lost = True
            if self.slow:
                entered.set()
                assert release.wait(5)
            return self.clean

    first = Worker(slow=True)
    second = Worker(clean=clean)
    other = Worker()
    entries = {("a", "run"): first, ("b", "run"): second, ("b", "other"): other}
    monkeypatch.setattr(workers, "_WORKERS", entries)

    with ThreadPoolExecutor(1) as pool:
        retiring = pool.submit(workers.close_browser_worker_scope, "run")
        try:
            assert entered.wait(2)
            assert first.lost and second.lost
            assert not other.lost
        finally:
            release.set()
        assert retiring.result(timeout=5) == 1 + int(clean)

    expected = {("b", "other"): other}
    if not clean:
        expected[("b", "run")] = second
    assert entries == expected
