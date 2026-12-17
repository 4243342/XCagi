"""Windows UI Automation for the foreground window of the primary display."""

from __future__ import annotations

import ctypes
import importlib
import sys
import time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from app.desktop_automation.control_grounding import normalized_text
from app.utils.operational_errors import BOUNDARY_ERRORS

_MAX_ELEMENTS = 160
_MAX_ID = 256
_SCAN_SECONDS = 2.0
_NAMED_ROLES = {"Button", "CheckBox", "RadioButton", "MenuItem", "TabItem", "Hyperlink"}
_SHELL_CLASSES = {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"}


@dataclass
class _Window:
    handle: int
    process_id: int
    root: Any
    size: tuple[int, int]
    foreground: Callable[[], tuple[int, int]]
    invoke_pattern: Callable[[Any, str], Any]

    def current(self) -> bool:
        return self.foreground() == (self.handle, self.process_id)


def foreground_identity() -> tuple[int, int]:
    """Current foreground HWND and owner PID without a UI Automation traversal."""
    win32gui = importlib.import_module("win32gui")
    win32process = importlib.import_module("win32process")
    handle = win32gui.GetForegroundWindow()
    if not handle or handle == win32gui.GetDesktopWindow():
        return 0, 0
    return handle, win32process.GetWindowThreadProcessId(handle)[1]


@contextmanager
def _window() -> Iterator[_Window]:
    """Initialize COM on this worker; never enumerate the desktop root."""
    pythoncom = importlib.import_module("pythoncom")
    initialized = False
    try:
        try:
            pythoncom.CoInitializeEx(pythoncom.COINIT_MULTITHREADED)
            initialized = True
        except pythoncom.com_error as exc:
            if exc.hresult != -2147417850:  # RPC_E_CHANGED_MODE: use existing apartment.
                raise
        win32gui = importlib.import_module("win32gui")
        win32api = importlib.import_module("win32api")
        uia = importlib.import_module("pywinauto.uia_element_info")
        patterns = importlib.import_module("pywinauto.uia_defines")

        handle, pid = foreground_identity()
        if not pid or win32gui.GetClassName(handle) in _SHELL_CLASSES:
            raise ValueError("no foreground application window")
        root = uia.UIAElementInfo(handle)
        if root.handle != handle or root.process_id != pid:
            raise ValueError("foreground window changed")
        size = (win32api.GetSystemMetrics(0), win32api.GetSystemMetrics(1))
        yield _Window(handle, pid, root, size, foreground_identity, patterns.get_elem_interface)
    finally:
        if initialized:
            pythoncom.CoUninitialize()


class _Incomplete(Exception):
    """The traversal stopped before uniqueness could be established."""


def _elements(window: _Window) -> Iterator[Any]:
    # iter_children uses a UIA tree walker, so even very wide subtrees stay lazy.
    stack = [iter((window.root,))]
    visited = 0
    deadline = time.monotonic() + _SCAN_SECONDS
    while stack:
        if time.monotonic() >= deadline:
            raise _Incomplete
        try:
            node = next(stack[-1])
        except StopIteration:
            stack.pop()
            continue
        visited += 1
        if visited > _MAX_ELEMENTS:
            raise _Incomplete
        if node.process_id != window.process_id or node.element.CurrentIsPassword != 0:
            continue
        yield node
        # Children of an edit may expose the current value as their accessible Name.
        if node.control_type != "Edit":
            stack.append(iter(node.iter_children()))


def _bounds(node: Any, size: tuple[int, int]) -> list[int] | None:
    if not node.visible:
        return None
    rect = node.rectangle
    if 0 <= rect.left < rect.right <= size[0] and 0 <= rect.top < rect.bottom <= size[1]:
        return [rect.left, rect.top, rect.right, rect.bottom]
    return None


def _usable_id(value: Any) -> bool:
    return (
        isinstance(value, str)
        and 0 < len(value) <= _MAX_ID
        and all(ord(char) >= 32 and ord(char) != 127 for char in value)
    )


def _button_id(node: Any) -> str:
    """Use the same identifier rule for observations and live invocation."""
    if node.control_type != "Button":
        return ""
    identity = node.automation_id
    return identity if _usable_id(identity) else ""


def _button_ready(window: _Window, node: Any, identity: str) -> bool:
    return (
        node.process_id == window.process_id
        and node.element.CurrentIsPassword == 0
        and _button_id(node) == identity
        and node.enabled
        and _bounds(node, window.size) is not None
    )


def inspect_window_controls() -> dict[str, Any] | None:
    """Return optional UIA control metadata; omit password subtrees and edit values."""
    if sys.platform != "win32":
        return None
    try:
        with _window() as window:
            controls = []
            button_counts: Counter[str] = Counter()
            truncated = False
            try:
                for node in _elements(window):
                    if node is window.root:
                        continue
                    button_id = _button_id(node)
                    if button_id:
                        # Count hidden, disabled and off-display duplicates too.
                        button_counts[button_id] += 1
                    bounds = _bounds(node, window.size)
                    if bounds is None:
                        continue
                    role = node.control_type
                    automation_id = node.automation_id or ""
                    controls.append(
                        {
                            "control_type": role,
                            "automation_id": automation_id if _usable_id(automation_id) else "",
                            "name": (node.name or "")[:128] if role in _NAMED_ROLES else "",
                            "enabled": bool(node.enabled),
                            "bounds": bounds,
                        }
                    )
            except _Incomplete:
                truncated = True
            for control in controls:
                if control["control_type"] == "Button" and (
                    truncated or button_counts[control["automation_id"]] != 1
                ):
                    # Preserve read-only labels and geometry, never a replayable ambiguous ID.
                    control["automation_id"] = ""
            if window.current():
                return {
                    "window_handle": window.handle,
                    "process_id": window.process_id,
                    "input_size": list(window.size),
                    "controls": controls,
                    "truncated": truncated,
                }
    except BOUNDARY_ERRORS:
        # Optional adapter boundary: an unavailable UIA provider leaves screenshot observation usable.
        return None
    return None


def invoke_observed_button(
    window_handle: int,
    process_id: int,
    automation_id: str,
    *,
    before_invoke: Callable[[], bool],
    expected_name: str | None = None,
) -> bool:
    """Issue one native Invoke on a unique live button. The host owns approval and readback."""
    if sys.platform != "win32" or not _usable_id(automation_id):
        return False
    attempted = False
    try:
        with _window() as window:
            if (window_handle, process_id) != (window.handle, window.process_id):
                return False
            target = None
            for node in _elements(window):
                if node is not window.root and _button_id(node) == automation_id:
                    if target is not None:
                        return False
                    target = node
            if target is None:
                return False

            # click_text binds the visible label as well as the AutomationId. Re-read
            # it on the actual element at the Invoke boundary (names may change).
            def name_matches() -> bool:
                return expected_name is None or normalized_text(target.name or "") == normalized_text(expected_name)

            pattern = window.invoke_pattern(target.element, "Invoke")
            if (
                not _button_ready(window, target, automation_id)
                or not before_invoke()
                or not _button_ready(window, target, automation_id)
                or not name_matches()
                or not window.current()
            ):
                return False
            attempted = True
            pattern.Invoke()
        return True
    except BOUNDARY_ERRORS as exc:
        if attempted:
            raise RuntimeError("native invocation outcome is unknown") from exc
        # Includes incomplete traversal, stale controls and unsupported patterns.
        return False


def clipboard_formats() -> set[int | str]:
    win_ctypes: Any = ctypes  # Windows-only symbols are absent from Linux type stubs.
    api = win_ctypes.WinDLL("user32", use_last_error=True)
    api.OpenClipboard.argtypes, api.OpenClipboard.restype = [ctypes.c_void_p], ctypes.c_int
    api.CloseClipboard.argtypes, api.CloseClipboard.restype = [], ctypes.c_int
    api.EnumClipboardFormats.argtypes = [ctypes.c_uint]
    api.EnumClipboardFormats.restype = ctypes.c_uint
    if not api.OpenClipboard(None):
        raise OSError("clipboard format access unavailable")
    formats: set[int | str] = set()
    try:
        current = 0
        for _ in range(64):
            win_ctypes.set_last_error(0)
            current = api.EnumClipboardFormats(current)
            if not current:
                if win_ctypes.get_last_error():
                    raise OSError("clipboard format enumeration failed")
                return formats
            if current in formats:
                break
            formats.add(current)
        raise OSError("clipboard format enumeration incomplete")
    finally:
        if not api.CloseClipboard():
            raise OSError("clipboard format access did not close")
