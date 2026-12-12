"""Flat public CDP sessions on the same task-owned Chromium process.

The existing Playwright pipe owns the browser. A second local protocol connection
addresses flat child sessions before popup HTTP begins; it never makes HTTP
requests to the task's site, navigates, reconnects or retries a command.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from collections.abc import Callable
from contextlib import suppress
from functools import partial
from pathlib import Path
from typing import Any

CDP_LAUNCH_ARGS = [
    "--enable-automation",
    "--remote-debugging-port=0",
    "--remote-debugging-address=127.0.0.1",
]


async def _owned_endpoint(path: Path) -> tuple[int, str]:
    # Chrome's control pipe can be ready before its HTTP listener publishes this
    # file. Wait only for publication inside the caller's existing total timeout.
    async with asyncio.timeout(3):
        while True:
            try:
                source = path.open()
            except FileNotFoundError:
                await asyncio.sleep(0.01)
                continue
            with source:
                # Creation can become visible before Chrome writes the two lines.
                # Wait on the same descriptor, then read and validate exactly once.
                for _ in range(5):
                    if os.fstat(source.fileno()).st_size >= len("1\n/devtools/browser/x"):
                        break
                    await asyncio.sleep(0.01)
                lines = source.read(2048).splitlines()
            break
    if (
        len(lines) != 2
        or not lines[0].isdecimal()
        or not 0 < int(lines[0]) < 65536
        or re.fullmatch(r"/devtools/browser/[A-Za-z0-9-]{1,100}", lines[1]) is None
    ):
        raise ValueError("browser_owned_endpoint_invalid")
    return int(lines[0]), lines[1]


class TargetSession:
    def __init__(self, router: TargetSessions, session_id: str | None) -> None:
        self.router = router
        self.session_id = session_id
        self._listeners: dict[str, Callable[[dict[str, Any]], None]] = {}

    def on(self, event: str, listener: Callable[[dict[str, Any]], None]) -> None:
        self._listeners[event] = listener

    async def send(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return await self.router.send(self.session_id, method, params or {})

    async def resume(self) -> None:
        await self.send("Runtime.runIfWaitingForDebugger")

    async def prepare_response_interception(self) -> None:
        # Submit both commands in protocol order before admitting the original
        # request. Their renderer acknowledgements can wait for that response
        # to commit, so they must not hold the original request admission lock.
        for method, params in (
            (
                "Fetch.enable",
                {
                    "patterns": [
                        {"urlPattern": "*", "requestStage": "Request"},
                        {"urlPattern": "*", "requestStage": "Response"},
                    ]
                },
            ),
            ("Runtime.runIfWaitingForDebugger", {}),
        ):
            serial, future = await self.router.issue(self.session_id, method, params)
            future.add_done_callback(partial(self.router.configured, serial))

    def receive(self, message: dict[str, Any]) -> None:
        if listener := self._listeners.get(message.get("method", "")):
            listener(message.get("params", {}))


class TargetSessions:
    def __init__(
        self,
        root: Any,
        protocol_error: type[Exception],
        attached: Callable[[dict[str, Any], TargetSession], None],
        accept: Callable[[dict[str, Any]], bool],
    ) -> None:
        self._browser_root = root
        self.root = TargetSession(self, None)
        self.protocol_error = protocol_error
        self.attached = attached
        self.accept = accept
        self._seen: set[str] = set()
        self._sessions: dict[str | None, TargetSession] = {None: self.root}
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._serial = 0
        self._failure: BaseException | None = None
        self._socket: Any = None
        self._reader: asyncio.Task[None] | None = None
        self._closed = False

    async def start(self) -> None:
        from websockets.asyncio.client import connect

        arguments = (await self._browser_root.send("Browser.getBrowserCommandLine"))["arguments"]
        profiles = [
            value.split("=", 1)[1] for value in arguments if value.startswith("--user-data-dir=")
        ]
        if len(profiles) != 1:
            raise ValueError("browser_owned_profile_unavailable")
        # The path comes from the browser launched for this call, never task input.
        port, endpoint = await _owned_endpoint(Path(profiles[0]) / "DevToolsActivePort")
        self._socket = await connect(
            f"ws://127.0.0.1:{port}{endpoint}",
            proxy=None,
            max_size=2 * 1024 * 1024,
            max_queue=16,
            open_timeout=3,
            close_timeout=1,
        )
        self._reader = asyncio.create_task(self._receive())
        self.root.on("Target.attachedToTarget", self._attached)
        self.root.on("Target.detachedFromTarget", self._detached)
        await self.root.send(
            "Target.setAutoAttach",
            {
                "autoAttach": True,
                "waitForDebuggerOnStart": True,
                "flatten": True,
                "filter": [{"type": "page", "exclude": False}, {"exclude": True}],
            },
        )

    def configured(self, serial: int, future: asyncio.Future[dict[str, Any]]) -> None:
        self._pending.pop(serial, None)
        if not future.cancelled() and (error := future.exception()) is not None:
            self._failure = error

    def check(self) -> None:
        if self._failure is not None:
            raise self._failure
        if self._closed:
            raise self.protocol_error("browser_target_transport_closed")

    async def issue(
        self, session: str | None, method: str, params: dict[str, Any]
    ) -> tuple[int, asyncio.Future[dict[str, Any]]]:
        from websockets.exceptions import ConnectionClosed

        self.check()
        self._serial += 1
        serial = self._serial
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[serial] = future
        message: dict[str, Any] = {"id": serial, "method": method, "params": params}
        if session is not None:
            message["sessionId"] = session
        try:
            await self._socket.send(json.dumps(message))
        except ConnectionClosed as error:
            self._pending.pop(serial, None)
            raise self.protocol_error("browser_target_transport_closed") from error
        return serial, future

    async def send(
        self, session: str | None, method: str, params: dict[str, Any]
    ) -> dict[str, Any]:
        serial, future = await self.issue(session, method, params)
        try:
            return await future
        finally:
            self._pending.pop(serial, None)

    async def _receive(self) -> None:
        from websockets.exceptions import ConnectionClosed

        try:
            async for raw in self._socket:
                message = json.loads(raw)
                if "id" in message:
                    pending = self._pending.get(message["id"])
                    if pending is not None and not pending.done():
                        if "error" in message:
                            pending.set_exception(
                                self.protocol_error("browser_target_command_failed")
                            )
                        else:
                            pending.set_result(message.get("result", {}))
                elif session := self._sessions.get(message.get("sessionId")):
                    session.receive(message)
        except (ConnectionClosed, ValueError, KeyError, TypeError):
            self._failure = self.protocol_error("browser_target_transport_failed")
        finally:
            if not self._closed:
                self._failure = self._failure or self.protocol_error(
                    "browser_target_transport_closed"
                )
                for pending in tuple(self._pending.values()):
                    if not pending.done():
                        pending.set_exception(self._failure)

    def _attached(self, event: dict[str, Any]) -> None:
        info = event["targetInfo"]
        key = info["targetId"]
        if key in self._seen or not self.accept(info) or len(self._seen) >= 8:
            self._failure = ValueError("browser_popup_target_not_admitted")
            return
        self._seen.add(key)
        session_id = event["sessionId"]
        session = TargetSession(self, session_id)
        self._sessions[session_id] = session
        self.attached(info, session)

    def _detached(self, event: dict[str, Any]) -> None:
        if session := self._sessions.pop(event["sessionId"], None):
            session._listeners.clear()

    async def stop(self) -> None:
        self._closed = True
        for pending in tuple(self._pending.values()):
            if not pending.done():
                pending.cancel()
        if self._reader is not None:
            self._reader.cancel()
            with suppress(asyncio.CancelledError):
                await self._reader
        if self._socket is not None:
            await self._socket.close()
        self._sessions.clear()
        self._seen.clear()
