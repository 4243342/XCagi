"""Computer input contracts tested with a fake display, never the shared desktop."""

from __future__ import annotations

import base64
import hashlib
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PIL import Image

from app.desktop_automation import computer_desktop as module
from app.desktop_automation.computer_desktop import PyAutoGuiComputer
from tests.fixtures.desktop_display import FakeClipboard, FakeGui


@pytest.fixture
def desktop(monkeypatch):
    monkeypatch.setattr(module.platform, "system", lambda: "Windows")
    monkeypatch.setattr(module.time, "sleep", lambda _duration: None)
    gui, clipboard = FakeGui(), FakeClipboard()
    monkeypatch.setattr(module, "_clipboard_formats", lambda: set(clipboard.formats))
    computer = PyAutoGuiComputer(gui=gui, clipboard=clipboard)
    return computer, gui, clipboard, computer.observe()


def run(desktop, steps=None, verification=None, cancelled=lambda: False):
    computer, _gui, _clipboard, expected = desktop
    return computer.execute(
        steps or [{"action": "click", "x": 2, "y": 3}], verification, expected, cancelled
    )


def test_observe_preserves_retina_coordinate_spaces_and_png_identity(desktop):
    _computer, gui, _clipboard, observation = desktop
    png = base64.b64decode(observation["data_url"].split(",")[1])
    assert observation["sha256"] == hashlib.sha256(png).hexdigest()
    assert (observation["width"], observation["height"]) == (32, 24)
    assert (observation["input_width"], observation["input_height"]) == (16, 12)
    assert observation["coordinate_space"] == "input"
    assert gui.calls == []


@pytest.mark.parametrize(
    "invalid",
    [
        {"action": "click", "x": True, "y": 0},
        {"action": "click", "x": -1, "y": 0},
        {"action": "click", "x": float("nan"), "y": 0},
        {"action": "click", "x": float("inf"), "y": 0},
        {"action": "click", "x": 1.0, "y": 0},
        {"action": "click", "x": 16, "y": 0},
        {"action": "click", "x": 10**1000, "y": 0},
        {"action": "drag", "x": 1, "y": 1, "to_x": 2, "to_y": 2, "duration": 2},
        {"action": "scroll", "x": 1, "y": 1, "clicks": 0},
        {"action": "click", "x": 1, "y": 1, "clicks": True},
        {"action": "type", "text": "x" * 2001},
        {"action": "type", "text": "one\ntwo"},
        {"action": "press", "keys": ["unknown-key"]},
        {"action": "press", "keys": ["ctrl"] * 5},
        {"action": "click", "x": 1, "y": 1, "shell": "arbitrary command"},
        {"action": "exec", "command": "arbitrary command"},
    ],
)
def test_entire_plan_validated_before_first_input(desktop, invalid):
    result = run(desktop, [{"action": "click", "x": 1, "y": 1}, invalid])
    assert result["code"] == "invalid_input"
    assert result["steps_completed"] == 0
    assert desktop[1].calls == []


def test_bounded_plan_and_verification_checked_before_input(desktop):
    result = run(desktop, [{"action": "click", "x": 1, "y": 1}] * 21)
    assert result["code"] == "invalid_input"
    result = run(desktop, verification={"pixels": [{"x": 1, "y": 1, "rgb": [True, 2, 3]}]})
    assert result["code"] == "invalid_input"
    assert desktop[1].calls == []


@pytest.mark.parametrize("change", ["image", "input_size"])
def test_stale_observation_never_executes(desktop, change):
    if change == "image":
        desktop[1].image.putpixel((2, 2), (0, 0, 0))
    else:
        desktop[1].input_size = (20, 12)
    result = run(desktop)
    assert result["status"] == "stale_observation"
    assert result["steps_completed"] == 0
    assert desktop[1].calls == []


@pytest.mark.parametrize(
    "next_step",
    [
        {"action": "click", "x": 8, "y": 8},
        {"action": "move", "x": 8, "y": 8},
        {"action": "drag", "x": 8, "y": 8, "to_x": 9, "to_y": 9},
        {"action": "scroll", "x": 8, "y": 8, "clicks": 1},
    ],
)
def test_coordinate_batch_stops_after_screen_changes(desktop, next_step):
    result = run(desktop, [{"action": "click", "x": 2, "y": 3}, next_step])
    assert result["code"] == "stale_observation"
    assert result["status"] == "outcome_unknown"
    assert result["steps_completed"] == 1
    assert result["may_have_executed"] is True
    assert result["success"] is result["verified"] is False
    assert [call[0] for call in desktop[1].calls] == ["click"]


def test_coordinate_batch_continues_on_unchanged_screen(desktop, monkeypatch):
    gui = desktop[1]
    monkeypatch.setattr(gui, "_input", lambda *args, **kwargs: gui.calls.append(args))
    result = run(
        desktop, [{"action": "click", "x": 2, "y": 3}, {"action": "click", "x": 8, "y": 8}]
    )
    assert result["steps_completed"] == 2
    assert len(gui.calls) == 2


def test_executed_input_without_assertion_is_not_task_success(desktop):
    result = run(desktop)
    assert result["success"] is result["verified"] is False
    assert result["executed"] is True
    assert result["status"] == "needs_verification"
    assert result["steps_completed"] == 1
    assert result["observation"]["sha256"] != desktop[3]["sha256"]


@pytest.mark.parametrize("rgb,verified", [([10, 20, 30], True), ([255, 255, 255], False)])
def test_pixels_verify_actual_physical_image_only(desktop, rgb, verified):
    result = run(desktop, verification={"pixels": [{"x": 4, "y": 6, "rgb": rgb}]})
    assert result["verified"] is verified
    assert result["success"] is verified
    assert result["verification"]["business_verified"] is False
    assert result["verification"]["scope"] == "visual_pixels"


def test_cancellation_before_start_and_between_steps(desktop):
    assert run(desktop, cancelled=lambda: True)["status"] == "cancelled"
    assert desktop[1].calls == []
    result = run(
        desktop, [{"action": "click", "x": 1, "y": 1}] * 2, cancelled=lambda: bool(desktop[1].calls)
    )
    assert result["status"] == "cancelled"
    assert result["steps_completed"] == 1
    assert len(desktop[1].calls) == 1


def test_unknown_exception_after_input_is_never_retried(desktop):
    desktop[1].error = RuntimeError("private data")
    result = run(desktop)
    assert result["status"] == "outcome_unknown"
    assert result["verified"] is False
    assert result["executed"] is None
    assert result["may_have_executed"] is True
    assert len(desktop[1].calls) == 1
    assert "private data" not in str(result)


@pytest.mark.parametrize("name", ["cmd", "Command", "⌘"])
def test_mac_command_alias_preserves_original_step(desktop, monkeypatch, name):
    monkeypatch.setattr(module.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(module, "_capture_allowed", lambda: None)
    monkeypatch.setattr(module.MacDriver, "accessibility_trusted", lambda self: True)
    keys = [name, "a"]
    result = run(desktop, [{"action": "press", "keys": keys}])
    assert result["steps_completed"] == 1 and keys == [name, "a"]
    assert desktop[1].calls[0] == ("hotkey", ("command", "a"), {})
    assert desktop[1].calls[-1] == ("key_up", "command", False)


def test_native_mac_chord_marks_both_events_and_releases_on_failure(monkeypatch):
    import sys
    from unittest.mock import call

    quartz = Mock(kCGHIDEventTap=0, kCGEventFlagMaskCommand=42)
    quartz.CGEventCreateKeyboardEvent.side_effect = ["down", "up"]
    quartz.CGEventPost.side_effect = [RuntimeError("interrupted"), None]
    monkeypatch.setitem(sys.modules, "Quartz", quartz)
    monkeypatch.setattr(module.platform, "system", lambda: "Darwin")
    gui = Mock()
    gui.platformModule.keyboardMapping = {"l": 37}
    with pytest.raises(RuntimeError, match="interrupted"):
        PyAutoGuiComputer()._press(gui, ["command", "l"])
    assert quartz.CGEventSetFlags.call_args_list == [call("down", 42), call("up", 42)]
    assert quartz.CGEventPost.call_args_list == [call(0, "down"), call(0, "up")]
    gui.failSafeCheck.assert_called_once()


def test_failsafe_releases_hotkeys_and_stays_enabled(desktop):
    desktop[1].error = FakeGui.FailSafeException()
    result = run(desktop, [{"action": "press", "keys": ["ctrl", "a"]}])
    assert result["status"] == "cancelled"
    assert desktop[1].calls[1:] == [("key_up", "a", False), ("key_up", "ctrl", False)]
    assert desktop[1].FAILSAFE is True


@pytest.mark.parametrize("prefix", [False, True])
def test_stop_during_unicode_clipboard_read_prevents_paste(desktop, monkeypatch, prefix):
    computer, gui, clipboard, _ = desktop
    original = computer._clipboard_text
    reads = 0
    stop = False

    def read_and_stop():
        nonlocal reads, stop
        value = original()
        reads += 1
        if reads == 2:
            stop = True
        return value

    monkeypatch.setattr(computer, "_clipboard_text", read_and_stop)
    steps = [{"action": "type", "text": "first"}] if prefix else []
    steps.append({"action": "type", "text": "测试"})
    result = run(desktop, steps, cancelled=lambda: stop)
    assert result["status"] == "cancelled"
    assert result["steps_completed"] == int(prefix)
    assert result["executed"] is prefix
    assert result["may_have_executed"] is prefix
    assert [call[0] for call in gui.calls] == (["write"] if prefix else [])
    assert not clipboard.copied


@pytest.mark.parametrize("rich_change", [False, True])
def test_stop_during_clipboard_write_prevents_paste_and_preserves_restore(
    desktop, monkeypatch, rich_change
):
    _computer, gui, clipboard, _ = desktop
    original = clipboard.copy
    stop = False

    def copy_and_stop(value):
        nonlocal stop
        original(value)
        if value == "测试":
            stop = True
            if rich_change:
                clipboard.formats = {13, 49153}

    monkeypatch.setattr(clipboard, "copy", copy_and_stop)
    result = run(desktop, [{"action": "type", "text": "测试"}], cancelled=lambda: stop)
    assert result["status"] == "cancelled"
    assert result["steps_completed"] == 0
    assert result["executed"] is None
    assert result["may_have_executed"] is True
    assert result["clipboard_text_restored"] is (not rich_change)
    assert not gui.calls
    assert clipboard.copied == (["测试"] if rich_change else ["测试", "private original clipboard"])


def test_stop_after_drag_positioning_prevents_button_input(desktop, monkeypatch):
    _computer, gui, _clipboard, _ = desktop
    stopped = False
    original = gui.moveTo

    def position_and_stop(*args, **kwargs):
        nonlocal stopped
        original(*args, **kwargs)
        stopped = True

    monkeypatch.setattr(gui, "moveTo", position_and_stop)
    result = run(
        desktop,
        [{"action": "drag", "x": 2, "y": 3, "to_x": 4, "to_y": 5}],
        cancelled=lambda: stopped,
    )
    assert result["status"] == "cancelled" and result["steps_completed"] == 0
    assert result["may_have_executed"] is True
    assert [call[0] for call in gui.calls] == ["move"]


@pytest.mark.parametrize("rich", [False, True])
def test_clipboard_replacement_before_paste_preserves_human_input(desktop, monkeypatch, rich):
    _computer, gui, clipboard, _ = desktop
    original = clipboard.copy
    formats = {13, 49153} if rich else {13}
    other_text = "中文" if rich else "replacement from another app"

    def replace_after_copy(value):
        original(value)
        clipboard.text = other_text
        clipboard.formats = formats

    monkeypatch.setattr(clipboard, "copy", replace_after_copy)
    result = run(desktop, [{"action": "type", "text": "中文"}])
    assert not gui.calls
    assert clipboard.copied == ["中文"]
    assert clipboard.text == other_text and clipboard.formats == formats
    assert not result["success"] and not result["verified"] and result["steps_completed"] == 0
    assert result["may_have_executed"] is True
    assert other_text not in str(result)


def test_stop_during_pre_paste_read_skips_keys_and_restores_clipboard(desktop, monkeypatch):
    _computer, gui, clipboard, _ = desktop
    stopped = False
    original = clipboard.paste

    def stop_when_verifying_copy():
        nonlocal stopped
        value = original()
        if value == "中文":
            stopped = True
        return value

    monkeypatch.setattr(clipboard, "paste", stop_when_verifying_copy)
    result = run(desktop, [{"action": "type", "text": "中文"}], cancelled=lambda: stopped)
    assert result["status"] == "cancelled" and result["steps_completed"] == 0
    assert result["may_have_executed"] is True and result["clipboard_text_restored"] is True
    assert not gui.calls and clipboard.copied == ["中文", "private original clipboard"]


def test_unicode_paste_restores_text_without_returning_clipboard(desktop):
    result = run(desktop, [{"action": "type", "text": "中文输入"}])
    assert desktop[2].copied == ["中文输入", "private original clipboard"]
    assert result["clipboard_text_restored"] is True
    assert "private original clipboard" not in str(result)
    assert "中文输入" not in str(result)


@pytest.mark.parametrize("formats", [{2}, {13, 8}, {13, 49153}, {15}, {13, "unknown"}, set(), {16}])
def test_non_plain_clipboard_prevents_entire_batch_without_read_or_write(desktop, formats):
    clipboard = desktop[2]
    clipboard.formats = formats
    result = run(desktop, [{"action": "click", "x": 1, "y": 1}, {"action": "type", "text": "中文"}])
    assert result["code"] == "clipboard_format_unsupported"
    assert result["steps_completed"] == 0 and result["executed"] is False
    assert clipboard.formats == formats and clipboard.text == "private original clipboard"
    assert clipboard.copied == [] and clipboard.reads == 0 and desktop[1].calls == []


def test_unknown_clipboard_formats_fail_closed(desktop, monkeypatch):
    def unavailable():
        raise OSError("private format probe error")

    monkeypatch.setattr(module, "_clipboard_formats", unavailable)
    result = run(desktop, [{"action": "click", "x": 1, "y": 1}, {"action": "type", "text": "中文"}])
    assert result["code"] == "clipboard_format_unsupported"
    assert result["steps_completed"] == 0
    assert desktop[1].calls == desktop[2].copied == [] and desktop[2].reads == 0
    assert "private format probe error" not in str(result)


def test_format_change_during_text_read_prevents_all_input(desktop, monkeypatch):
    original = desktop[2].paste

    def changed():
        desktop[2].formats = {13, 49153}
        return original()

    monkeypatch.setattr(desktop[2], "paste", changed)
    result = run(desktop, [{"action": "click", "x": 1, "y": 1}, {"action": "type", "text": "中文"}])
    assert result["code"] == "clipboard_format_unsupported"
    assert result["steps_completed"] == 0 and desktop[1].calls == desktop[2].copied == []
    assert desktop[2].formats == {13, 49153}


def test_copying_rich_data_earlier_in_batch_prevents_unicode_overwrite(desktop, monkeypatch):
    original = desktop[1].hotkey

    def copy_rich(*keys):
        original(*keys)
        desktop[2].formats = {13, 49153}

    monkeypatch.setattr(desktop[1], "hotkey", copy_rich)
    result = run(
        desktop, [{"action": "press", "keys": ["ctrl", "c"]}, {"action": "type", "text": "中文"}]
    )
    assert result["code"] == "clipboard_format_unsupported"
    assert result["steps_completed"] == 1
    assert desktop[2].formats == {13, 49153} and desktop[2].copied == []
    assert [call[0] for call in desktop[1].calls] == ["hotkey", "key_up", "key_up"]


def test_restore_does_not_destroy_new_rich_clipboard_with_same_text(desktop, monkeypatch):
    original = desktop[1].hotkey

    def new_rich_clipboard(*keys):
        original(*keys)
        desktop[2].formats = {13, 49153}

    monkeypatch.setattr(desktop[1], "hotkey", new_rich_clipboard)
    result = run(desktop, [{"action": "type", "text": "中文"}])
    assert result["clipboard_text_restored"] is False
    assert desktop[2].copied == ["中文"] and desktop[2].text == "中文"
    assert desktop[2].formats == {13, 49153}


@pytest.mark.parametrize("failsafe", [False, True])
def test_long_ascii_keeps_clipboard_untouched_and_failsafe_enabled(desktop, failsafe):
    desktop[2].formats = {2}
    if failsafe:
        desktop[1].error = FakeGui.FailSafeException()
    result = run(desktop, [{"action": "type", "text": "x" * 2000}])
    assert result["status"] == ("cancelled" if failsafe else "needs_verification")
    assert len(desktop[1].calls) == 1 and desktop[1].calls[0][0] == "write"
    assert desktop[2].copied == [] and desktop[2].reads == 0
    assert desktop[2].formats == {2} and desktop[1].FAILSAFE is True


def test_unicode_does_not_overwrite_clipboard_changed_by_user(desktop, monkeypatch):
    original = desktop[1].hotkey

    def changed(*args):
        original(*args)
        desktop[2].text = "new user clipboard"

    monkeypatch.setattr(desktop[1], "hotkey", changed)
    result = run(desktop, [{"action": "type", "text": "中文输入"}])
    assert desktop[2].text == "new user clipboard"
    assert result["clipboard_text_restored"] is False


def test_missing_clipboard_prevents_earlier_steps(desktop, monkeypatch):
    monkeypatch.setattr(desktop[2], "paste", lambda: (_ for _ in ()).throw(RuntimeError("missing")))
    result = run(desktop, [{"action": "click", "x": 1, "y": 1}, {"action": "type", "text": "中文"}])
    assert result["code"] == "clipboard_unavailable"
    assert desktop[1].calls == []


def test_capture_failure_is_explicit_before_or_after_input(desktop, monkeypatch):
    desktop[1].fail_capture = True
    assert desktop[0].observe()["code"] == "capture_failed"
    assert desktop[1].calls == []
    desktop[1].fail_capture = False
    original = desktop[1].click

    def capture_breaks(*args, **kwargs):
        original(*args, **kwargs)
        desktop[1].fail_capture = True

    monkeypatch.setattr(desktop[1], "click", capture_breaks)
    result = run(desktop)
    assert result["code"] == "capture_failed"
    assert result["status"] == "outcome_unknown"
    assert result["steps_completed"] == 1


def test_mac_accessibility_and_disabled_failsafe_fail_closed(desktop, monkeypatch):
    monkeypatch.setattr(module.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(module, "_capture_allowed", lambda: None)
    monkeypatch.setattr(module.MacDriver, "accessibility_trusted", lambda self: False)
    assert run(desktop)["code"] == "accessibility_required"
    desktop[1].FAILSAFE = False
    assert run(desktop)["code"] == "failsafe_disabled"
    assert desktop[1].calls == []


def test_missing_display_or_dependency_reports_unavailable(monkeypatch):
    monkeypatch.setattr(module.platform, "system", lambda: "Linux")
    monkeypatch.delenv("DISPLAY", raising=False)
    assert PyAutoGuiComputer().observe()["code"] == "desktop_session_unavailable"
    monkeypatch.setattr(module.platform, "system", lambda: "Windows")
    monkeypatch.setattr(
        module.importlib,
        "import_module",
        lambda _name: (_ for _ in ()).throw(ImportError("missing")),
    )
    assert PyAutoGuiComputer().observe()["code"] == "desktop_backend_unavailable"


def test_drag_failure_releases_button_and_preserves_failsafe(desktop, monkeypatch):
    def fail_drag(*args, **kwargs):
        raise FakeGui.FailSafeException()

    monkeypatch.setattr(desktop[1], "dragTo", fail_drag)
    result = run(desktop, [{"action": "drag", "x": 1, "y": 1, "to_x": 2, "to_y": 2}])
    assert result["status"] == "cancelled"
    assert desktop[1].calls[-1][0] == "mouse_up"
    assert desktop[1].FAILSAFE is True


def test_mac_capture_permissions_block_observation(desktop, monkeypatch):
    monkeypatch.setattr(module.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(module.ctypes.util, "find_library", lambda _name: None)
    assert desktop[0].observe()["code"] == "screen_permission_required"
    assert desktop[1].calls == []


@pytest.mark.parametrize("opened,error", [(True, 0), (True, 5), (False, 0)])
def test_windows_native_format_enumeration_is_read_only_and_closes_on_error(
    monkeypatch, opened, error
):
    state = {"last_error": 0}
    formats = iter([13, 1, 7, 16, 0])

    def enumerate_format(_previous):
        value = next(formats)
        if not value:
            state["last_error"] = error
        return value

    api = SimpleNamespace(
        OpenClipboard=Mock(return_value=int(opened)),
        CloseClipboard=Mock(return_value=1),
        EnumClipboardFormats=Mock(side_effect=enumerate_format),
    )
    monkeypatch.setattr(module.platform, "system", lambda: "Windows")
    monkeypatch.setattr(module.ctypes, "WinDLL", lambda *_a, **_k: api, raising=False)
    monkeypatch.setattr(
        module.ctypes, "set_last_error", lambda value: state.update(last_error=value), raising=False
    )
    monkeypatch.setattr(module.ctypes, "get_last_error", lambda: state["last_error"], raising=False)
    if error or not opened:
        with pytest.raises(module._DesktopError, match="纯文本剪贴板"):
            module._require_plain_text_clipboard()
    else:
        module._require_plain_text_clipboard()
    api.OpenClipboard.assert_called_once_with(None)
    assert api.CloseClipboard.call_count == (1 if opened else 0)
    if not opened:
        api.EnumClipboardFormats.assert_not_called()


@pytest.mark.parametrize(
    "types,items,allowed",
    [
        (["public.utf8-plain-text"], [object()], True),
        (["public.utf8-plain-text", "public.rtf"], [object()], False),
        (["public.tiff"], [object()], False),
        (["public.file-url"], [object()], False),
        (["private.unknown"], [object()], False),
        (["public.utf8-plain-text"], [object(), object()], False),
        (None, [object()], False),
        (["public.utf8-plain-text"], None, False),
    ],
)
def test_mac_native_types_require_one_plain_text_item(monkeypatch, types, items, allowed):
    board = SimpleNamespace(
        types=lambda: types, pasteboardItems=lambda: items, changeCount=lambda: 1
    )
    monkeypatch.setattr(module.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(
        module.importlib,
        "import_module",
        lambda _name: SimpleNamespace(
            NSPasteboard=SimpleNamespace(generalPasteboard=lambda: board)
        ),
    )
    if allowed:
        module._require_plain_text_clipboard()
    else:
        with pytest.raises(module._DesktopError, match="纯文本剪贴板"):
            module._require_plain_text_clipboard()


@pytest.mark.parametrize(
    "targets,allowed",
    [
        ("TARGETS\nTIMESTAMP\nMULTIPLE\nSAVE_TARGETS\nUTF8_STRING\ntext/plain\n", True),
        ("TARGETS\nUTF8_STRING\ntext/html\n", False),
        ("TARGETS\nimage/png\n", False),
        ("TARGETS\nUTF8_STRING\ntext/uri-list\n", False),
        ("TARGETS\nUTF8_STRING\nprivate.unknown\n", False),
        ("TARGETS\nTIMESTAMP\n", False),
        ("", False),
    ],
)
def test_x11_native_target_inspection_only_requests_formats(monkeypatch, targets, allowed):
    probe = Mock(return_value=SimpleNamespace(stdout=targets))
    monkeypatch.setattr(module.platform, "system", lambda: "Linux")
    monkeypatch.setattr(module.shutil, "which", lambda _name: "/usr/bin/xclip")
    monkeypatch.setattr(module.subprocess, "run", probe)
    if allowed:
        module._require_plain_text_clipboard()
    else:
        with pytest.raises(module._DesktopError, match="纯文本剪贴板"):
            module._require_plain_text_clipboard()
    args, kwargs = probe.call_args
    assert args == (["/usr/bin/xclip", "-selection", "clipboard", "-out", "-target", "TARGETS"],)
    assert kwargs["timeout"] == 1 and kwargs["check"] is True
    assert not kwargs.get("shell")


@pytest.mark.parametrize("failure", ["missing", "timeout", "failed"])
def test_x11_missing_or_failed_format_probe_fails_closed(monkeypatch, failure):
    monkeypatch.setattr(module.platform, "system", lambda: "Linux")
    monkeypatch.setattr(
        module.shutil, "which", lambda _name: None if failure == "missing" else "xclip"
    )
    probe = Mock(
        side_effect=module.subprocess.TimeoutExpired("xclip", 1)
        if failure == "timeout"
        else module.subprocess.CalledProcessError(1, "xclip")
    )
    monkeypatch.setattr(module.subprocess, "run", probe)
    with pytest.raises(module._DesktopError, match="纯文本剪贴板"):
        module._require_plain_text_clipboard()
    assert probe.call_count == (0 if failure == "missing" else 1)


def test_native_button_requires_observed_target_and_independent_verification(desktop, monkeypatch):
    computer, gui, _, snapshot = desktop
    invoked = []
    monkeypatch.setattr(gui, "failSafeCheck", lambda: None, raising=False)

    def invoke(window_handle, process_id, automation_id, *, before_invoke):
        assert before_invoke()
        invoked.append((window_handle, process_id, automation_id))
        return True

    monkeypatch.setattr(module.windows_controls, "invoke_observed_button", invoke)
    step = {"action": "invoke_button", "automation_id": "save"}
    expected = {**snapshot, "button_ids": ["save"], "window_handle": 1, "process_id": 37}
    for invalid in [
        snapshot,
        {**expected, "button_ids": ["save", "save"]},
        {**expected, "button_ids": ["other"]},
    ]:
        assert computer.execute([step], None, invalid, lambda: False)["code"] == "invalid_control"
    assert (
        computer.execute([step, step], None, expected, lambda: False)["code"] == "invalid_control"
    )
    assert invoked == []
    result = computer.execute([step], None, expected, lambda: False)
    assert invoked == [(1, 37, "save")]
    assert result["executed"] is True and not result["verified"]
    assert result["status"] == "needs_verification" and not gui.calls


def test_native_observe_is_opt_in_and_rejects_mismatched_screens(desktop, monkeypatch):
    computer, gui, _, _ = desktop

    def changing_view():
        gui.image.putpixel((2, 2), (20, 41, 255))
        return {"window_handle": 1, "process_id": 37, "controls": [], "truncated": False}

    monkeypatch.setattr(module.windows_controls, "inspect_window_controls", changing_view)
    assert "native_controls" not in computer.observe()
    assert computer.observe(include_controls=True)["code"] == "stale_observation"
    assert computer.observe(include_controls=True)["native_controls"]["process_id"] == 37
    monkeypatch.setattr(module.windows_controls, "inspect_window_controls", lambda: None)
    assert computer.observe(include_controls=True)["code"] == "controls_unavailable"
    assert computer.observe()["success"]


def test_grounding_native_candidates_never_click(desktop, monkeypatch):
    computer, gui, _, _ = desktop
    button = {"name": "保存", "enabled": True, "control_type": "Button", "automation_id": "save"}
    monkeypatch.setattr(
        module.windows_controls,
        "inspect_window_controls",
        lambda: {"controls": [button], "truncated": False, "window_handle": 1, "process_id": 2},
    )
    result = computer.observe(grounding_query="保存")
    assert result["success"]
    assert result["grounding"]["candidates"] == [button]
    assert result["grounding"]["status"] == "candidate"
    assert not gui.calls


def test_grounding_ambiguous_native_never_falls_back(desktop, monkeypatch):
    computer, gui, _, _ = desktop
    button = {"name": "保存", "enabled": True, "control_type": "Button", "automation_id": "save"}
    monkeypatch.setattr(
        module.windows_controls,
        "inspect_window_controls",
        lambda: {"controls": [button, button], "truncated": False, "window_handle": 1, "process_id": 2},
    )
    fallback = Mock(side_effect=AssertionError("ambiguous control cannot trigger fallback"))
    monkeypatch.setattr(module.control_grounding, "ground_text", fallback)
    result = computer.observe(grounding_query="保存")
    assert result["grounding"]["status"] == "ambiguous"
    fallback.assert_not_called()
    assert not gui.calls


def test_grounding_visual_observation_rejects_changed_screen(desktop, monkeypatch):
    computer, gui, _, _ = desktop
    monkeypatch.setattr(module.windows_controls, "inspect_window_controls", lambda: None)

    def ground(*args):
        gui.image.putpixel((0, 0), (1, 2, 3))
        return {"status": "candidate", "candidate": {"x": 2, "y": 3}}

    monkeypatch.setattr(module.control_grounding, "ground_text", ground)
    result = computer.observe(grounding_query="保存")
    assert not result["success"]
    assert result["code"] == "stale_observation"
    assert not gui.calls


@pytest.mark.parametrize("query", ["", "a" * 129, "bad\x00"])
def test_grounding_rejects_invalid_query(desktop, query):
    computer, gui, _, _ = desktop
    assert not computer.observe(grounding_query=query)["success"]
    assert not gui.calls


def test_agent_s_text_geometry_preserves_hidpi_and_ambiguity():
    from app.desktop_automation.control_grounding import text_candidates

    block = {
        "text": "保存", "confidence": 0.96, "left": 4, "top": 6, "width": 8, "height": 4,
    }
    dimensions = {"image_size": (32, 24), "input_size": (16, 12)}
    assert text_candidates([block], "保存", **dimensions) == [
        {"valid": True, "x": 4, "y": 4, "confidence": 0.96}
    ]
    assert len(text_candidates([block, {**block, "confidence": 0.2}], "保存", **dimensions)) == 2
    assert text_candidates([{**block, "left": -1}], "保存", **dimensions) == [{"valid": False}]
    assert text_candidates([{**block, "width": float("nan")}], "保存", **dimensions) == [
        {"valid": False}
    ]
    assert text_candidates([{**block, "text": "保存并退出"}], "保存", **dimensions) == []


@pytest.mark.parametrize(
    "labels,truncated,status",
    [
        ([], True, "ambiguous"),
        ([("保存", False)], False, "unavailable"),
        ([("保存", True), ("保存", False)], False, "ambiguous"),
        ([("保存并退出", True)], False, "no_reliable_match"),
        ([("保存", True)], True, "ambiguous"),
    ],
)
def test_native_grounding_never_promotes_unreliable_match(
    desktop, monkeypatch, labels, truncated, status
):
    computer, gui, _, _ = desktop
    controls = [
        {"name": name, "enabled": enabled, "control_type": "Button"} for name, enabled in labels
    ]
    monkeypatch.setattr(
        module.windows_controls,
        "inspect_window_controls",
        lambda: {"controls": controls, "truncated": truncated, "window_handle": 1, "process_id": 2},
    )
    fallback = Mock(side_effect=AssertionError("unsafe native evidence cannot be bypassed"))
    monkeypatch.setattr(module.control_grounding, "ground_text", fallback)
    result = computer.observe(grounding_query="保存")
    assert result["success"]
    assert result["grounding"]["status"] == status
    fallback.assert_not_called()
    assert not gui.calls


def test_ocr_failure_preserves_screen_without_candidate(desktop, monkeypatch):
    computer, gui, _, _ = desktop
    monkeypatch.setattr(module.windows_controls, "inspect_window_controls", lambda: None)
    monkeypatch.setattr(
        module.control_grounding, "ground_text", Mock(side_effect=OSError("private diagnostics"))
    )
    result = computer.observe(grounding_query="保存")
    assert result["success"] and result["data_url"]
    assert result["grounding"] == {"source": "local_ocr", "status": "unavailable"}
    assert "private diagnostics" not in str(result)
    assert not gui.calls


def test_native_button_rechecks_screen_at_invoke_boundary(desktop, monkeypatch):
    computer, gui, _, snapshot = desktop
    monkeypatch.setattr(gui, "failSafeCheck", lambda: None, raising=False)

    def invoke(*args, before_invoke):
        gui.image.putpixel((0, 0), (1, 2, 3))
        assert not before_invoke()
        return False

    monkeypatch.setattr(module.windows_controls, "invoke_observed_button", invoke)
    expected = {**snapshot, "button_ids": ["save"], "window_handle": 1, "process_id": 37}
    result = computer.execute(
        [{"action": "invoke_button", "automation_id": "save"}], None, expected, lambda: False
    )
    assert result["code"] == "control_unavailable"
    assert result["executed"] is False and not result["may_have_executed"]
    assert not gui.calls


def test_click_text_uses_reobserved_ocr_and_cannot_reuse_other_query(desktop, monkeypatch):
    computer, gui, _, _ = desktop
    monkeypatch.setattr(module.windows_controls, "inspect_window_controls", lambda: None)
    point = {"x": 2, "y": 3}
    monkeypatch.setattr(
        module.control_grounding,
        "ground_text",
        lambda *_: {
            "source": "local_ocr",
            "status": "candidate",
            "coordinate_space": "input",
            "candidate": point.copy(),
        },
    )
    observed = computer.observe(grounding_query="保存")
    expected = {
        **observed,
        "text_target": module.control_grounding.bind_text_target("保存", observed),
    }
    step = {"action": "click_text", "text": "保存"}
    for invalid in (
        [{**step, "text": "删除"}],
        [step, step],
        [{**step, "x": 6}],
        [{**step, "text": ""}],
    ):
        assert computer.execute(invalid, None, expected, lambda: False)["executed"] is False
    assert computer.execute([step], None, observed, lambda: False)["executed"] is False
    assert not gui.calls

    point["x"] = 5
    refusal = computer.execute([step], None, expected, lambda: False)
    assert refusal["status"] == "stale_observation" and refusal["executed"] is False
    assert not gui.calls
    fresh = refusal["fresh_observation"]
    expected = {**fresh, "text_target": module.control_grounding.bind_text_target("保存", fresh)}
    result = computer.execute([step], None, expected, lambda: False)
    assert result["executed"] and result["status"] == "needs_verification"
    assert [(action, args) for action, args, _ in gui.calls] == [("click", (5, 3))]


def test_click_text_cannot_promote_visual_prediction_or_ambiguous_text(desktop, monkeypatch):
    computer, gui, _, _ = desktop
    monkeypatch.setattr(module.windows_controls, "inspect_window_controls", lambda: None)
    grounded = {
        "source": "local_ocr",
        "coordinate_space": "input",
        "status": "candidate",
        "candidate": {"x": 3, "y": 4},
    }
    monkeypatch.setattr(module.control_grounding, "ground_text", lambda *_: grounded.copy())
    original = computer.observe(grounding_query="保存")
    expected = {
        **original,
        "text_target": module.control_grounding.bind_text_target("保存", original),
    }
    step = [{"action": "click_text", "text": "保存"}]
    for change in ({"source": "local_ui_tars"}, {"source": "local_ocr", "status": "ambiguous"}):
        grounded.update(change)
        assert (
            computer.execute(step, None, expected, lambda: False)["code"] == "control_unavailable"
        )
    assert not gui.calls


@pytest.mark.parametrize("mode", ["text", "visual"])
@pytest.mark.parametrize(
    ("enabled", "native_size", "expected", "reason"),
    [
        (False, [16, 12], "unavailable", "native_control_disabled"),
        (None, [16, 12], "unreliable", "native_control_state_unknown"),
        (True, [32, 24], "unreliable", "native_coordinate_space_unverified"),
        (True, [16, 12], "candidate", None),
    ],
)
def test_pixel_grounding_respects_native_control_state(
    desktop, monkeypatch, mode, enabled, native_size, expected, reason
):
    from app.desktop_automation import visual_grounding

    computer, gui, _, _ = desktop
    control = {
        "name": "",
        "control_type": "Button",
        "enabled": enabled,
        "bounds": [1, 2, 5, 6],
        "automation_id": "",
    }
    monkeypatch.setattr(
        module.windows_controls,
        "inspect_window_controls",
        lambda: {
            "controls": [control],
            "truncated": False,
            "input_size": native_size,
        },
    )
    source = "local_ocr" if mode == "text" else "local_ui_tars"
    grounded = {
        "source": source,
        "status": "candidate",
        "candidate": {"x": 2, "y": 3},
        "coordinate_space": "input",
    }
    ocr = grounded if mode == "text" else {
        "source": "local_ocr", "status": "no_reliable_match"
    }
    monkeypatch.setattr(module.control_grounding, "ground_text", lambda *_: ocr)
    monkeypatch.setattr(visual_grounding, "ground_visual", lambda *_: grounded)
    result = computer.observe(grounding_query="保存 Save", grounding_mode=mode)
    assert result["success"] and result["grounding"]["status"] == expected
    assert result["grounding"].get("reason") == reason
    if reason:
        assert "candidate" not in result["grounding"]
        assert module.control_grounding.bind_text_target("保存 Save", result) is None
    else:
        assert result["grounding"] == grounded
    assert not gui.calls


def test_ocr_mixed_text_preserves_english_word_boundaries_and_duplicate_guard():
    from app.desktop_automation.control_grounding import text_candidates

    block = {
        "text": "保 存 Ｓａｖｅ Now", "confidence": 0.96,
        "left": 4, "top": 6, "width": 8, "height": 4,
    }
    dimensions = {"image_size": (32, 24), "input_size": (16, 12)}
    assert text_candidates([block], "保存 Save Now", **dimensions) == [
        {"valid": True, "x": 4, "y": 4, "confidence": 0.96}
    ]
    assert text_candidates([block], "保存 SaveNow", **dimensions) == []
    duplicate = {**block, "text": "保存Save Now", "confidence": 0.2}
    assert len(text_candidates([block, duplicate], "保存 Save Now", **dimensions)) == 2



def test_batch_spatial_action_stops_when_first_action_changes_screen(desktop):
    result = run(desktop, [{"action": "click", "x": 1, "y": 1}] * 2)
    assert result["code"] == "stale_observation"
    assert result["status"] == "outcome_unknown"
    assert result["steps_completed"] == 1 and result["may_have_executed"] is True
    assert len(desktop[1].calls) == 1
    assert result["screen_change"] == {
        "status": "changed", "bounds": [4, 6, 5, 7], "coordinate_space": "screenshot_pixels",
    }


def test_batch_spatial_actions_continue_on_unchanged_screen(desktop, monkeypatch):
    calls = desktop[1].calls
    monkeypatch.setattr(desktop[1], "click", lambda *args, **kwargs: calls.append(args))
    result = run(desktop, [{"action": "click", "x": 1, "y": 1}] * 2)
    assert result["steps_completed"] == 2 and len(calls) == 2
    assert result["screen_change"]["status"] == "unchanged"
    assert result["screen_change"]["bounds"] is None


def test_spatial_action_rechecks_screen_after_initial_capture(desktop, monkeypatch):
    original = desktop[1].screenshot
    count = 0

    def changed():
        nonlocal count
        count += 1
        if count == 2:
            desktop[1].image.putpixel((3, 2), (0, 0, 0))
        return original()

    monkeypatch.setattr(desktop[1], "screenshot", changed)
    result = run(desktop)
    assert result["code"] == "stale_observation" and result["executed"] is False
    assert desktop[1].calls == []
    assert result["screen_change"]["bounds"] == [3, 2, 4, 3]


def test_screen_change_reports_exact_pixel_bounds(desktop):
    result = run(desktop)
    assert result["screen_change"] == {
        "status": "changed", "bounds": [4, 6, 5, 7], "coordinate_space": "screenshot_pixels",
    }
    assert result["verified"] is False


def test_ocr_far_edge_stays_inside_scaled_input():
    from app.desktop_automation.control_grounding import text_candidates

    block = {"text": "Save", "confidence": 0.96, "left": 31, "top": 23, "width": 1, "height": 1}
    assert text_candidates([block], "Save", image_size=(32, 24), input_size=(16, 12)) == [
        {"valid": True, "x": 15, "y": 11, "confidence": 0.96}
    ]


def test_capture_rejects_dimensions_outside_input_contract(desktop):
    desktop[1].image = Image.new("RGB", (32769, 1))
    assert desktop[0].observe()["code"] == "capture_invalid"


@pytest.mark.parametrize("focus,success", [((5, 7), True), ((6, 7), False)])
def test_mac_reobserves_only_the_original_window(desktop, monkeypatch, focus, success):
    computer, gui, _, _ = desktop
    monkeypatch.setattr(module.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(module, "_capture_allowed", lambda: None)
    monkeypatch.setattr(module.macos_controls, "foreground_identity", lambda: focus)

    def controls():
        gui.image.putpixel((0, 0), (3, 4, 5))
        return {"source": "ax", "window_handle": 5, "process_id": 7, "controls": []}

    monkeypatch.setattr(module.macos_controls, "inspect_window_controls", controls)
    result = computer.observe(include_controls=True)
    assert result["success"] is success
    assert not gui.calls


def test_mac_keyboard_digest_binds_tab_title_without_volatile_usage():
    def digest(label):
        return module.macos_controls.window_digest({
            "window_handle": 3, "process_id": 4, "window_bounds": [1, 1, 8, 8], "input_size": [10, 10],
            "controls": [{"control_type": "RadioButton", "name": label}],
        }, Image.new("RGB", (20, 20)))

    original = digest("tab - 内存使用量 - 16.8 MB")
    assert original == digest("tab - 内存使用量 - 16.9 MB")
    assert original != digest("other - 内存使用量 - 16.9 MB")
    assert original != digest("tab 17 MB")


def test_mac_background_change_requires_unchanged_target_and_controls(monkeypatch):
    ax = module.macos_controls
    controls = {"window_handle": 3, "process_id": 4, "window_bounds": [1, 1, 8, 8], "input_size": [10, 10]}
    monkeypatch.setattr(ax, "inspect_window_controls", lambda: controls)
    original = Image.new("RGB", (20, 20))
    latest = original.copy()
    latest.putpixel((0, 0), (1, 2, 3))
    assert ax.unchanged_window(controls, original, latest, None)
    assert not ax.unchanged_window({**controls, "process_id": 5}, original, latest, None)
    outside = {"status": "candidate", "candidate": {"x": 8, "y": 2}}
    assert not ax.unchanged_window(controls, original, latest, outside)
    latest.putpixel((2, 2), (2, 3, 4))
    assert not ax.unchanged_window(controls, original, latest, None)
