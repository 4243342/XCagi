"""Owned browser endpoint publication is asynchronous; admission stays closed."""

import asyncio
import time
from pathlib import Path

import pytest

from app.infrastructure.browser import target_session
from app.infrastructure.browser.runtime import execute_browser_plan
from tests.fixtures.browser_runtime import browser_executable as browser_executable
from tests.fixtures.browser_runtime import playwright_runtime as playwright_runtime
from tests.fixtures.browser_runtime import website as website


@pytest.mark.parametrize("missing_reads", [0, 1, 3])
def test_native_startup_waits_for_owned_endpoint_publication(
    website, browser_executable, playwright_runtime, tmp_path, monkeypatch, missing_reads
):
    origin, state = website
    original_open = Path.open
    original_launch = playwright_runtime.BrowserType.launch
    reads = []
    launches = []

    def opened(path, *args, **kwargs):
        if path.name == "DevToolsActivePort":
            reads.append(len(state["requests"]))
            if len(reads) <= missing_reads:
                raise FileNotFoundError(2, "synthetic owned endpoint publication pending")
        return original_open(path, *args, **kwargs)

    async def launched(self, *args, **kwargs):
        launches.append(True)
        return await original_launch(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", opened)
    monkeypatch.setattr(playwright_runtime.BrowserType, "launch", launched)
    result = asyncio.run(
        execute_browser_plan(
            {
                "url": origin,
                "steps": [],
                "verify": [{"kind": "value", "locator": {"selector": "#name"}, "expected": ""}],
            },
            artifact_dir=tmp_path,
            allowed_origins=frozenset({origin}),
            executable_path=browser_executable,
            deadline_monotonic=time.monotonic() + 5,
        )
    )
    assert result["success"] and result["verified"], result.get("error_code")
    assert launches == [True]
    assert len(reads) >= missing_reads + 1 and not any(reads)
    assert state["requests"].count("/") == 1


@pytest.mark.asyncio
async def test_owned_endpoint_accepts_delayed_file_without_reconnecting(tmp_path, monkeypatch):
    path = tmp_path / "DevToolsActivePort"
    task = asyncio.create_task(target_session._owned_endpoint(path))
    await asyncio.sleep(0.02)
    assert not task.done()
    path.write_text("12345\n/devtools/browser/synthetic-owned-browser\n")
    assert await asyncio.wait_for(task, timeout=0.5) == (
        12345,
        "/devtools/browser/synthetic-owned-browser",
    )
    for prefix in ("", "12345\n"):
        with monkeypatch.context() as patch:
            await _check_initial_write(tmp_path, patch, prefix)


async def _check_initial_write(tmp_path, monkeypatch, prefix):
    path = tmp_path / "DevToolsActivePort"
    original_open = Path.open
    opened = asyncio.Event()
    reads = []

    def open_once(candidate, *args, **kwargs):
        source = original_open(candidate, *args, **kwargs)
        if candidate == path:
            reads.append(source)
            opened.set()
        return source

    with path.open("w") as writer:
        writer.write(prefix)
        writer.flush()
        monkeypatch.setattr(Path, "open", open_once)
        task = asyncio.create_task(target_session._owned_endpoint(path))
        await asyncio.wait_for(opened.wait(), timeout=1)
        await asyncio.sleep(0.01)
        writer.write("12345\n/devtools/browser/synthetic-published"[len(prefix) :])
        writer.flush()
        assert await asyncio.wait_for(task, timeout=0.5) == (
            12345,
            "/devtools/browser/synthetic-published",
        )
    assert len(reads) == 1 and reads[0].closed


@pytest.mark.asyncio
async def test_owned_endpoint_wait_preserves_caller_deadline(tmp_path):
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.03):
            await target_session._owned_endpoint(tmp_path / "DevToolsActivePort")


@pytest.mark.asyncio
async def test_owned_endpoint_wait_is_cancelled_without_pending_reader(tmp_path):
    task = asyncio.create_task(target_session._owned_endpoint(tmp_path / "DevToolsActivePort"))
    await asyncio.sleep(0.02)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert task.cancelled()


@pytest.mark.asyncio
async def test_owned_endpoint_permission_error_is_not_retried(tmp_path, monkeypatch):
    path = tmp_path / "DevToolsActivePort"
    calls = []
    original = Path.open

    def opened(candidate, *args, **kwargs):
        if candidate == path:
            calls.append(True)
            raise PermissionError(13, "synthetic owned endpoint permission denied")
        return original(candidate, *args, **kwargs)

    monkeypatch.setattr(Path, "open", opened)
    with pytest.raises(PermissionError):
        await target_session._owned_endpoint(path)
    assert calls == [True]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content",
    ["", "12345\n", "0\n/devtools/browser/synthetic\n", "12345\n/not-a-browser\n"],
    ids=["empty", "truncated", "invalid-port", "invalid-path"],
)
async def test_owned_endpoint_malformed_file_is_not_retried(tmp_path, content):
    path = tmp_path / "DevToolsActivePort"
    path.write_text(content)
    with pytest.raises(ValueError, match="browser_owned_endpoint_invalid"):
        async with asyncio.timeout(0.2):
            await target_session._owned_endpoint(path)
