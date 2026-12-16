"""Primary display automation. Input uses PyAutoGUI points, pixel checks use screenshot pixels."""

from __future__ import annotations

import base64
import ctypes
import ctypes.util
import hashlib
import importlib
import io
import math
import os
import platform
import re
import shutil
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from PIL import ImageChops

from app.desktop_automation import (
    control_grounding,
    macos_capture,
    macos_controls,
    windows_controls,
)
from app.desktop_automation.drivers import MacDriver
from app.utils.operational_errors import BOUNDARY_ERRORS

_SPACE_FIELDS = ("width", "height", "input_width", "input_height", "coordinate_space")
_COORDINATE_ACTIONS = frozenset({"click", "move", "drag", "scroll"})
_FIELDS = {
    "click": {"action", "x", "y", "button", "clicks"},
    "invoke_button": {"action", "automation_id"},
    "click_text": {"action", "text"},
    "click_visual": {"action", "query", "x", "y"},
    "move": {"action", "x", "y", "duration"},
    "drag": {"action", "x", "y", "to_x", "to_y", "button", "duration"},
    "type": {"action", "text"},
    "press": {"action", "keys"},
    "scroll": {"action", "x", "y", "clicks"},
}


def _same_observation(left: dict, right: dict, *, pixels: bool = True) -> bool:
    """One coordinate-space contract; preconditions also require the original image."""
    fields = (*_SPACE_FIELDS, "sha256") if pixels else _SPACE_FIELDS
    return all(left[key] == right[key] for key in fields)


def _screen_change(before: Any, after: Any) -> dict[str, Any]:
    """Exact RGB pixel bounds, not a semantic window or business assertion."""
    if before.size != after.size:
        return {"status": "coordinate_space_changed", "bounds": None}
    bounds = ImageChops.difference(before, after).getbbox()
    return {
        "status": "changed" if bounds else "unchanged",
        "bounds": list(bounds) if bounds else None,
        "coordinate_space": "screenshot_pixels",
    }


class _DesktopError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _number(value: Any, low: float, high: float, *, integer: bool = True) -> float | int:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not low <= value <= high
        or not math.isfinite(value)
        or (integer and not isinstance(value, int))
    ):
        raise _DesktopError("invalid_input", "坐标、数量或持续时间不在允许范围")
    return value


def _failed(
    code: str, message: str, *, status: str = "failed", completed: int = 0, uncertain: bool = False
) -> dict:
    return {
        "success": False,
        "status": status,
        "code": code,
        "message": message,
        "executed": True if completed else None if uncertain else False,
        "may_have_executed": completed > 0 or uncertain,
        "steps_completed": completed,
        "verified": False,
    }


def _capture_allowed() -> None:
    if platform.system() != "Darwin":
        return
    path = ctypes.util.find_library("CoreGraphics")
    try:
        probe = ctypes.cdll.LoadLibrary(path).CGPreflightScreenCaptureAccess if path else None
        if probe is not None:
            probe.restype = ctypes.c_bool
            probe.argtypes = []
        allowed = probe is not None and probe()
    except (OSError, AttributeError):
        allowed = False
    if not allowed:
        raise _DesktopError("screen_permission_required", "需要为桌面后端授予屏幕录制权限")


def _uses_clipboard(step: dict) -> bool:
    return step["action"] == "type" and not step["text"].isascii()


def _clipboard_formats() -> set[int | str]:
    """Read advertised formats only; never convert, empty or claim the clipboard."""
    system = platform.system()
    if system == "Windows":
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
    if system == "Darwin":
        board = importlib.import_module("AppKit").NSPasteboard.generalPasteboard()
        revision = board.changeCount()
        items = board.pasteboardItems()
        formats = set(board.types())
        if items is None or len(items) != 1 or board.changeCount() != revision:
            # pyperclip cannot preserve multiple text items as separate items.
            raise OSError("clipboard items cannot be preserved")
        return formats
    if system == "Linux":
        command = shutil.which("xclip")
        if command is None:
            raise OSError("clipboard target inspection unavailable")
        result = subprocess.run(
            [command, "-selection", "clipboard", "-out", "-target", "TARGETS"],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=1,
        )
        if len(result.stdout) > 8192:
            raise OSError("clipboard target inspection incomplete")
        return set(result.stdout.splitlines())
    raise OSError("clipboard format inspection unsupported")


def _require_plain_text_clipboard() -> None:
    try:
        formats = _clipboard_formats()
        text: set[int | str]
        metadata: set[int | str]
        if platform.system() == "Windows":
            # CF_TEXT, CF_OEMTEXT, CF_UNICODETEXT; CF_LOCALE is encoding metadata.
            text, metadata = {1, 7, 13}, {16}
        elif platform.system() == "Darwin":
            text, metadata = {"public.utf8-plain-text", "NSStringPboardType"}, set()
        else:
            text = {
                "UTF8_STRING",
                "STRING",
                "TEXT",
                "COMPOUND_TEXT",
                "text/plain",
                "text/plain;charset=utf-8",
                "text/plain;charset=UTF-8",
            }
            metadata = {"TARGETS", "TIMESTAMP", "MULTIPLE", "SAVE_TARGETS"}
        if not formats.intersection(text) or formats - text - metadata:
            raise ValueError("clipboard is not exclusively plain text")
    except BOUNDARY_ERRORS as exc:
        raise _DesktopError(
            "clipboard_format_unsupported",
            "Unicode 输入需要可确认的纯文本剪贴板；非文本、多项目或未知格式已保留且未改写",
        ) from exc


class PyAutoGuiComputer:
    """Thin synchronous adapter; the caller owns locks, stop state and replay prevention."""

    browser_sites = ()

    def __init__(self, *, gui: Any = None, clipboard: Any = None) -> None:
        self._gui = gui
        self._use_native_capture = gui is None
        self._clipboard = clipboard

    def _load(self) -> Any:
        system = platform.system()
        if system not in {"Windows", "Darwin", "Linux"}:
            raise _DesktopError("platform_unsupported", "当前平台不支持桌面输入")
        if system == "Linux" and (
            os.environ.get("WAYLAND_DISPLAY") or not os.environ.get("DISPLAY")
        ):
            raise _DesktopError(
                "desktop_session_unavailable", "Linux 桌面输入需要可访问的 X11 会话"
            )
        if self._gui is None:
            try:
                self._gui = importlib.import_module("pyautogui")
            except BOUNDARY_ERRORS as exc:
                raise _DesktopError(
                    "desktop_backend_unavailable", "PyAutoGUI 或图形会话不可用"
                ) from exc
        if self._gui.FAILSAFE is not True:
            raise _DesktopError("failsafe_disabled", "PyAutoGUI 急停保护必须保持开启")
        return self._gui

    def _capture(self, gui: Any) -> tuple[dict, Any]:
        _capture_allowed()
        size = tuple(gui.size())
        for value in size:
            _number(value, 1, 32768)
        try:
            image = None
            capture_method = "pyautogui"
            if self._use_native_capture and platform.system() == "Darwin":
                image = macos_capture.primary_image()
                if image is not None:
                    capture_method = "screencapturekit"
            if image is None:
                image = gui.screenshot()
            width, height = image.size
            if not (1 <= width <= 32768 and 1 <= height <= 32768) or width * height > 40_000_000:
                raise _DesktopError("capture_invalid", "截图尺寸超出限制")
            image = image.convert("RGB")
            output = io.BytesIO()
            image.save(output, format="PNG")
            png = output.getvalue()
            if len(png) > 16_000_000:
                raise _DesktopError("capture_too_large", "截图内容超出限制")
        except _DesktopError:
            raise
        except BOUNDARY_ERRORS as exc:
            raise _DesktopError(
                "capture_failed", "无法读取桌面截图，请检查屏幕权限和桌面会话"
            ) from exc
        if tuple(gui.size()) != size:
            raise _DesktopError("stale_observation", "截图期间屏幕坐标空间发生变化")
        return {
            "success": True,
            "status": "observed",
            "backend": "pyautogui",
            "display": "primary",
            "capture_method": capture_method,
            "coordinate_space": "input",
            "width": width,
            "height": height,
            "input_width": size[0],
            "input_height": size[1],
            "sha256": hashlib.sha256(png).hexdigest(),
            "data_url": "data:image/png;base64," + base64.b64encode(png).decode("ascii"),
        }, image

    def observe(
        self,
        *,
        include_controls: bool = False,
        grounding_query: str | None = None,
        grounding_mode: str = "text",
    ) -> dict[str, Any]:
        return self._observe_once(include_controls, grounding_query, grounding_mode, retry=True)

    def _observe_once(
        self, include_controls: bool, grounding_query: str | None, grounding_mode: str, *, retry: bool
    ) -> dict[str, Any]:
        try:
            if grounding_mode not in ("text", "visual") or (
                grounding_mode == "visual" and grounding_query is None
            ):
                return _failed("invalid_input", "视觉定位需要有效的目标描述和模式")
            query = (
                control_grounding.validate_query(grounding_query)
                if grounding_query is not None
                else None
            )
            gui = self._load()
            observation, image = self._capture(gui)
            controls = None
            system = platform.system()
            if include_controls or (query is not None and system in {"Windows", "Darwin"}):
                provider = macos_controls if system == "Darwin" else windows_controls
                controls = provider.inspect_window_controls()
                if controls is None and include_controls:
                    return _failed("controls_unavailable", "无法读取前台窗口的原生控件")
                if controls is not None:
                    observation["native_controls"] = controls
                    native = query is None and observation.get("capture_method") == "screencapturekit"
                    if system == "Darwin":
                        digest = None
                        if native and "https://www.douyin.com" in self.browser_sites:
                            digest = macos_controls.web_editor_digest(controls)
                        digest = digest or macos_controls.window_digest(controls, image, native=native)
                        if digest:
                            observation["window_digest"] = digest
            if query is not None:
                observation["grounding"] = control_grounding.locate(
                    controls, image, query, grounding_mode, (observation["input_width"], observation["input_height"])
                )
            if controls is not None or query is not None:
                latest, frame = self._capture(gui)
                if not _same_observation(latest, observation):
                    focus = macos_controls.identity(controls) if system == "Darwin" else None
                    reason = "定位期间屏幕发生变化，请重新观察"
                    if not _same_observation(latest, observation, pixels=False):
                        reason = "定位期间显示分辨率或坐标系变化，请重新观察"
                    elif system == "Darwin" and controls is not None:
                        reason = macos_controls.observation_change(observation, image, frame)
                        if not reason:
                            return {**observation, **latest}
                        if retry and focus and macos_controls.foreground_identity() == focus:
                            fresh = self._observe_once(include_controls, query, grounding_mode, retry=False)
                            if not fresh.get("success") or (
                                macos_controls.identity(fresh.get("native_controls")) == focus == macos_controls.foreground_identity()
                            ):
                                return fresh
                            reason = "重新观察时前台窗口发生切换"
                    return {**_failed("stale_observation", reason), "screen_change": _screen_change(image, frame)}
            return observation
        except _DesktopError as exc:
            return _failed(exc.code, str(exc))
        except ValueError:
            return _failed("invalid_input", "桌面定位查询无效")
        except BOUNDARY_ERRORS:
            return _failed("observation_unavailable", "桌面观察失败")

    @staticmethod
    def _key_name(key: str) -> str:
        if platform.system() == "Darwin" and key.casefold() in {"cmd", "command", "⌘"}:
            return "command"
        return key

    def _validate(self, gui: Any, steps: Any, verification: Any, expected: Any) -> list[dict]:
        if not isinstance(expected, dict) or expected.get("coordinate_space") != "input":
            raise _DesktopError("invalid_input", "需要有效的桌面观察坐标空间")
        for key in _SPACE_FIELDS[:4]:
            _number(expected.get(key), 1, 32768)
        if not isinstance(expected.get("sha256"), str) or not re.fullmatch(
            r"[0-9a-f]{64}", expected["sha256"]
        ):
            raise _DesktopError("invalid_input", "需要最近桌面观察的 sha256")
        if not isinstance(steps, list) or not 1 <= len(steps) <= 20:
            raise _DesktopError("invalid_input", "每次需要 1–20 个桌面动作")
        for step in steps:
            if (
                not isinstance(step, dict)
                or not isinstance(step.get("action"), str)
                or step["action"] not in _FIELDS
            ):
                raise _DesktopError("invalid_input", "不支持的桌面动作")
            action = step["action"]
            if set(step) - _FIELDS[action]:
                raise _DesktopError("invalid_input", "桌面动作包含未知参数")
            if action == "click_visual":
                binding = expected.get("visual_target") or {}
                try:
                    digest = control_grounding.query_digest(step.get("query"))
                except ValueError as exc:
                    raise _DesktopError("invalid_input", "视觉目标描述无效") from exc
                if (
                    len(steps) != 1 or binding.get("query_sha256") != digest
                    or _number(step.get("x"), 0, expected["input_width"] - 1) != binding.get("x")
                    or _number(step.get("y"), 0, expected["input_height"] - 1) != binding.get("y")
                ):
                    raise _DesktopError("invalid_control", "视觉点击必须绑定已观察并获批的目标和坐标")
            if action == "click_text":
                binding = expected.get("text_target") or {}
                try:
                    digest = control_grounding.query_digest(step.get("text"))
                except ValueError as exc:
                    raise _DesktopError("invalid_input", "文字目标无效") from exc
                if len(steps) != 1 or binding.get("query_sha256") != digest:
                    raise _DesktopError("invalid_control", "需要与本次观察一致的唯一文字目标")
            if action == "invoke_button":
                button_id = step.get("automation_id")
                if (
                    len(steps) != 1
                    or not isinstance(button_id, str)
                    or not 1 <= len(button_id) <= 256
                    or any(ord(c) < 32 or ord(c) == 127 for c in button_id)
                    or expected.get("button_ids", []).count(button_id) != 1
                ):
                    raise _DesktopError("invalid_control", "需要本次完整观察中唯一的已启用按钮")
            if action in {"click", "move", "drag", "scroll"}:
                _number(step.get("x"), 0, expected["input_width"] - 1)
                _number(step.get("y"), 0, expected["input_height"] - 1)
            if action == "drag":
                _number(step.get("to_x"), 0, expected["input_width"] - 1)
                _number(step.get("to_y"), 0, expected["input_height"] - 1)
            if action in {"click", "drag"} and step.get("button", "left") not in (
                "left",
                "right",
                "middle",
            ):
                raise _DesktopError("invalid_input", "鼠标按钮无效")
            if action == "click":
                _number(step.get("clicks", 1), 1, 2)
            if action in {"move", "drag"}:
                _number(step.get("duration", 0.2), 0.1, 1.0, integer=False)
            if action == "scroll":
                if _number(step.get("clicks"), -100, 100) == 0:
                    raise _DesktopError("invalid_input", "滚动量不能为零")
            if action == "type":
                text = step.get("text")
                if (
                    not isinstance(text, str)
                    or not 1 <= len(text) <= 2000
                    or any(ord(c) < 32 or ord(c) == 127 for c in text)
                ):
                    raise _DesktopError(
                        "invalid_input", "输入文本需要 1–2000 字符且不得包含控制字符"
                    )
            if action == "press":
                keys = step.get("keys")
                if (
                    not isinstance(keys, list)
                    or not 1 <= len(keys) <= 4
                    or any(not isinstance(k, str) or self._key_name(k) not in gui.KEYBOARD_KEYS for k in keys)
                ):
                    raise _DesktopError("invalid_input", "按键组合需要 1–4 个有效键名")
        if verification is None:
            return []
        if not isinstance(verification, dict) or set(verification) != {"pixels"}:
            raise _DesktopError("invalid_input", "桌面后置条件仅支持 pixels")
        pixels = verification["pixels"]
        if not isinstance(pixels, list) or not 1 <= len(pixels) <= 16:
            raise _DesktopError("invalid_input", "像素核验需要 1–16 个物理像素")
        for pixel in pixels:
            if not isinstance(pixel, dict) or set(pixel) - {"x", "y", "rgb", "tolerance"}:
                raise _DesktopError("invalid_input", "像素核验参数无效")
            _number(pixel.get("x"), 0, expected["width"] - 1)
            _number(pixel.get("y"), 0, expected["height"] - 1)
            _number(pixel.get("tolerance", 0), 0, 32)
            rgb = pixel.get("rgb")
            if not isinstance(rgb, list) or len(rgb) != 3:
                raise _DesktopError("invalid_input", "像素颜色需要三个 RGB 通道")
            for value in rgb:
                _number(value, 0, 255)
        return pixels

    @staticmethod
    def _release(gui: Any, *, keys: tuple | list = (), button: str | None = None) -> None:
        # Release only inputs this adapter pressed, even when the pointer hit a
        # fail-safe corner. Never disable the fail-safe for an input action.
        previous = gui.FAILSAFE
        failed = False
        try:
            gui.FAILSAFE = False
            for key in reversed(keys):
                try:
                    gui.keyUp(key, _pause=False)
                except BOUNDARY_ERRORS:
                    failed = True
            if button is not None:
                try:
                    gui.mouseUp(button=button, _pause=False)
                except BOUNDARY_ERRORS:
                    failed = True
        finally:
            gui.FAILSAFE = previous
        if failed:
            raise _DesktopError("input_release_failed", "输入释放未确认，请人工检查按键或鼠标状态")

    def _press(self, gui: Any, keys: list[str]) -> None:
        if self._use_native_capture and platform.system() == "Darwin" and keys[:-1] in ([], ["command"]):
            macos_controls.post_key(gui, keys[-1], command=len(keys) == 2)
            return
        try:
            gui.press(keys[0]) if len(keys) == 1 else gui.hotkey(*keys)
        finally:
            self._release(gui, keys=keys)

    def _clipboard_text(self) -> str:
        _require_plain_text_clipboard()
        try:
            self._clipboard = self._clipboard or importlib.import_module("pyperclip")
            previous = self._clipboard.paste()
            if not isinstance(previous, str):
                raise ValueError("text clipboard unavailable")
        except BOUNDARY_ERRORS as exc:
            raise _DesktopError(
                "clipboard_unavailable", "Unicode 输入需要可用的纯文本剪贴板"
            ) from exc
        _require_plain_text_clipboard()
        return previous

    @staticmethod
    def _require_keyboard_target(expected: dict) -> None:
        # Unbound/X11 plans retain the initial screen and per-coordinate guards.
        if "window_handle" not in expected and "process_id" not in expected:
            return
        target = expected.get("window_handle"), expected.get("process_id")
        provider = {"Windows": windows_controls, "Darwin": macos_controls}.get(platform.system())
        try:
            if provider and all(type(value) is int and value > 0 for value in target):
                if provider.foreground_identity() == target:
                    return
        except BOUNDARY_ERRORS:
            pass
        raise _DesktopError("foreground_changed", "无法确认原审批窗口仍在前台，已停止键盘输入")

    def _step(
        self, gui: Any, step: dict, previous: str | None, expected: dict, *, cancelled: Callable[[], bool]
    ) -> tuple[bool | None, bool]:
        action = step["action"]
        if action == "click":
            gui.click(
                step["x"],
                step["y"],
                clicks=step.get("clicks", 1),
                button=step.get("button", "left"),
            )
        elif action == "move":
            gui.moveTo(step["x"], step["y"], duration=step.get("duration", 0.2))
        elif action == "scroll":
            gui.scroll(step["clicks"], x=step["x"], y=step["y"])
        elif action == "drag":
            gui.moveTo(step["x"], step["y"])
            if cancelled():
                return None, True
            button = step.get("button", "left")
            try:
                gui.dragTo(
                    step["to_x"], step["to_y"], duration=step.get("duration", 0.2), button=button
                )
            finally:
                self._release(gui, button=button)
        elif action == "press":
            self._press(gui, [self._key_name(key) for key in step["keys"]])
        elif not _uses_clipboard(step):
            if self._use_native_capture and platform.system() == "Darwin":
                return None, macos_controls.write_ascii(gui, step["text"], cancelled)
            gui.write(step["text"], interval=0)
        else:
            clip = self._clipboard
            restored = False
            stopped = False
            try:
                clip.copy(step["text"])
                keys = ["command" if platform.system() == "Darwin" else "ctrl", "v"]
                # Recheck cancellation after clipboard I/O and before paste.
                stopped = cancelled()
                if not stopped:
                    if self._clipboard_text() != step["text"]:
                        raise _DesktopError("clipboard_changed", "剪贴板已更改，已停止粘贴")
                    stopped = cancelled()
                if not stopped:
                    self._require_keyboard_target(expected)
                    self._press(gui, keys)
                    time.sleep(0.15)
            finally:
                try:
                    if self._clipboard_text() == step["text"]:
                        clip.copy(previous)
                        restored = True
                except BOUNDARY_ERRORS:
                    pass
            return restored, stopped
        return None, False

    def execute_mac_save_panel(
        self, path: Path, expected: dict, cancelled: Callable[[], bool]
    ) -> dict:
        from app.desktop_automation.macos_save_panel import SavePanelError, save_to_slot

        started = False

        def mark_started():
            nonlocal started
            started = True

        try:
            gui = self._load()
            if not MacDriver().accessibility_trusted():
                return _failed("accessibility_required", "需要本机辅助功能权限")

            def before_action():
                if cancelled():
                    raise _DesktopError("cancelled", "桌面操作已停止")
                if tuple(gui.size()) != (expected["input_width"], expected["input_height"]):
                    raise _DesktopError("stale_observation", "显示坐标发生变化")
                gui.failSafeCheck()
                if not started:
                    fresh, _ = self._capture(gui)
                    if not _same_observation(fresh, expected):
                        raise _DesktopError("stale_observation", "已批准的保存面板发生变化")

            save_to_slot(path, expected, cancelled, before_action, mark_started)
            return {
                "status": "needs_verification",
                "success": False,
                "verified": False,
                "executed": True,
                "steps_completed": 2,
            }
        except BOUNDARY_ERRORS as exc:
            if isinstance(exc, _DesktopError):
                code = exc.code
            elif isinstance(exc, SavePanelError):
                code = str(exc)
            else:
                code = "save_panel_interrupted" if started else "save_panel_unavailable"
            status = "outcome_unknown" if started else "failed"
            if not started and code in {"cancelled", "stale_observation"}:
                status = code
            return _failed(
                code, "原生保存面板、控件身份或目标目录无法确认", status=status, uncertain=started
            )

    def execute(
        self,
        steps: list[dict],
        verification: dict | None,
        expected: dict,
        cancelled: Callable[[], bool],
    ) -> dict:
        completed, started = 0, False
        clipboard_restored = None
        try:
            if cancelled():
                return _failed("cancelled", "桌面操作已停止", status="cancelled")
            gui = self._load()
            pixels = self._validate(gui, steps, verification, expected)
            if any(_uses_clipboard(step) for step in steps):
                self._clipboard_text()
            text_query = None
            step = steps[0]
            action = step["action"]
            if action in {"click_text", "click_visual"}:
                visual = action == "click_visual"
                observed = self.observe(
                    grounding_query=step["query" if visual else "text"],
                    grounding_mode="visual" if visual else "text",
                )
                if observed.get("code") == "stale_observation":
                    return _failed(
                        "stale_observation", "复核目标期间画面发生变化，请重新观察并审批",
                        status="stale_observation",
                    )
            if action == "click_visual":
                current = control_grounding.bind_visual_target(step["query"], observed)
                original = expected["visual_target"]
                if current is None or any(
                    current.get(key) != original.get(key) for key in ("window_handle", "process_id")
                ):
                    return _failed("control_unavailable", "未能在原窗口重新定位视觉目标")
                if not _same_observation(observed, expected):
                    stale = _failed(
                        "stale_observation", "画面已变化，请重新确认目标并审批新坐标",
                        status="stale_observation",
                    )
                    # A replacement proposal needs positive evidence of the original window.
                    if current.get("window_handle") and _same_observation(observed, expected, pixels=False):
                        stale["fresh_observation"] = observed
                    return stale
                if current != original:
                    return _failed("control_unavailable", "同一画面的两次预测不一致，请重新观察")
                if "created_at" in expected and not 0 <= time.time() - expected["created_at"] <= 120:
                    return _failed("stale_observation", "视觉复核期间快照已过期", status="stale_observation")
                steps = [{"action": "click", "x": step["x"], "y": step["y"]}]
            if action == "click_text":
                text_query = step["text"]
                current = control_grounding.bind_text_target(text_query, observed)
                if current is None:
                    return _failed("control_unavailable", "无法重新确认唯一文字目标")
                original = expected["text_target"]
                if current["source"] != original["source"] or (
                    current["source"] in {"uia", "ax"} and current != original
                ):
                    return _failed("control_unavailable", "定位来源、窗口或原生按钮身份已变化")
                if not _same_observation(observed, expected) or current != original:
                    return {
                        **_failed(
                            "stale_observation",
                            "文字目标已变化，请查看新快照并重新审批",
                            status="stale_observation",
                        ),
                        "fresh_observation": observed,
                    }
                if current["source"] in {"uia", "ax"}:
                    steps = [{"action": "invoke_button", "automation_id": current["automation_id"]}]
                else:
                    steps = [{"action": "click", "x": current["x"], "y": current["y"]}]
            before, before_image = self._capture(gui)
            editor = expected.get("window_digest", "").startswith("editor:")
            if editor:
                if (platform.system() != "Darwin" or not macos_controls.reply_batch(steps)
                        or not _same_observation(before, expected, pixels=False)):
                    return _failed("stale_observation", "当前回复框只支持单次输入与确认", status="stale_observation")
            elif not _same_observation(before, expected):
                change = "屏幕已经变化，请重新观察后规划"
                if platform.system() == "Darwin" and _same_observation(before, expected, pixels=False):
                    change = macos_controls.keyboard_change(steps, expected, before_image)
                if change:
                    return _failed("stale_observation", change, status="stale_observation")
            if platform.system() == "Darwin" and not MacDriver().accessibility_trusted():
                return _failed("accessibility_required", "需要为桌面后端授予辅助功能权限")
            for step in steps:
                if cancelled():
                    return _failed(
                        "cancelled", "桌面操作已停止", status="cancelled", completed=completed
                    )
                if tuple(gui.size()) != (expected["input_width"], expected["input_height"]):
                    return _failed(
                        "coordinate_space_changed",
                        "屏幕坐标空间发生变化",
                        status="outcome_unknown" if completed else "stale_observation",
                        completed=completed,
                    )
                if step["action"] == "invoke_button":

                    def before_invoke() -> bool:
                        nonlocal started
                        if cancelled():
                            return False
                        gui.failSafeCheck()
                        latest, _ = self._capture(gui)
                        if not _same_observation(latest, expected):
                            return False
                        if cancelled():
                            return False
                        gui.failSafeCheck()
                        started = True
                        return True

                    provider = macos_controls if platform.system() == "Darwin" else windows_controls
                    invoked = provider.invoke_observed_button(
                        expected["window_handle"],
                        expected["process_id"],
                        step["automation_id"],
                        before_invoke=before_invoke,
                        **({"expected_name": text_query} if text_query is not None else {}),
                    )
                    if not invoked:
                        return _failed("control_unavailable", "原按钮不可用或任务已停止")
                    completed += 1
                    continue
                previous = self._clipboard_text() if _uses_clipboard(step) else None
                # New pixels require new approval. Never replay a partial effect.
                if step["action"] in _COORDINATE_ACTIONS:
                    latest, latest_image = self._capture(gui)
                    if not _same_observation(latest, expected):
                        same_space = _same_observation(latest, expected, pixels=False)
                        return {
                            **_failed(
                                "stale_observation" if same_space else "coordinate_space_changed",
                                "坐标动作前屏幕已变化，请重新观察后规划",
                                status="outcome_unknown" if completed else "stale_observation",
                                completed=completed,
                            ),
                            "screen_change": _screen_change(before_image, latest_image),
                        }
                # All prechecks may take time, including clipboard and input-space reads.
                if cancelled():
                    return _failed(
                        "cancelled", "桌面操作已停止", status="cancelled", completed=completed
                    )
                if step["action"] in {"type", "press"}:
                    self._require_keyboard_target(expected)
                    if editor and expected["window_digest"] != macos_controls.web_editor_digest(
                        expected, steps[0]["text"] if completed else ""
                    ):
                        return _failed("stale_observation", "会话或草稿已变化，已停止输入",
                                       status="outcome_unknown" if completed else "stale_observation",
                                       uncertain=bool(completed), completed=completed)
                if editor and cancelled():
                    return _failed("cancelled", "输入已取消", status="cancelled", completed=completed)
                started = True
                restored, stopped = self._step(gui, step, previous, expected, cancelled=cancelled)
                if restored is not None:
                    clipboard_restored = (
                        restored if clipboard_restored is None else clipboard_restored and restored
                    )
                if stopped:
                    # Positioning or copying already happened. Do not count the
                    # cancelled drag or paste as a completed step.
                    return {
                        **_failed(
                            "cancelled",
                            "桌面操作已停止",
                            status="cancelled",
                            completed=completed,
                            uncertain=True,
                        ),
                        "clipboard_text_restored": clipboard_restored,
                    }
                completed += 1
            if cancelled():
                return _failed(
                    "cancelled", "桌面操作已停止", status="cancelled", completed=completed
                )
            after, image = self._capture(gui)
            if not _same_observation(after, expected, pixels=False):
                return _failed(
                    "coordinate_space_changed",
                    "执行后屏幕坐标空间发生变化",
                    status="outcome_unknown",
                    completed=completed,
                )
            actual_pixels = [list(image.getpixel((pixel["x"], pixel["y"]))) for pixel in pixels]
            checks = [
                all(
                    abs(actual - wanted) <= pixel.get("tolerance", 0)
                    for actual, wanted in zip(observed, pixel["rgb"])
                )
                for pixel, observed in zip(pixels, actual_pixels)
            ]
            verified = bool(checks) and all(checks)
            return {
                "success": verified,
                "status": "verified"
                if verified
                else "verification_failed"
                if checks
                else "needs_verification",
                "executed": True,
                "steps_completed": completed,
                "verified": verified,
                "observation": after,
                "screen_change": _screen_change(before_image, image),
                "verification": {
                    "scope": "visual_pixels",
                    "checks": checks,
                    "actual_pixels": actual_pixels,
                    "observed_at": time.time(),
                    "business_verified": False,
                },
                "clipboard_text_restored": clipboard_restored,
            }
        except _DesktopError as exc:
            return _failed(
                exc.code,
                str(exc),
                status=(
                    "outcome_unknown" if started else "stale_observation"
                    if exc.code == "foreground_changed" else "failed"
                ),
                completed=completed,
                uncertain=started,
            )
        except BOUNDARY_ERRORS as exc:
            failsafe = self._gui is not None and isinstance(exc, self._gui.FailSafeException)
            return _failed(
                "failsafe" if failsafe else "desktop_execution_interrupted",
                "急停保护已触发" if failsafe else "桌面执行中断，必须观察后确认结果",
                status="cancelled" if failsafe else "outcome_unknown" if started else "failed",
                completed=completed,
                uncertain=started,
            )
