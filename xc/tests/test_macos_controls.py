"""AX policy and desktop routing contracts that also run on non-Mac builders."""

from contextlib import nullcontext
from unittest.mock import Mock

import pytest
from PIL import Image

from app.desktop_automation import computer_desktop as module

from app.desktop_automation import control_grounding
from app.desktop_automation import macos_controls as controls


class FakeAX:
    def __init__(self):
        self.window = 1
        self.pid = 73
        self.nodes = {
            1: {"AXRole": "AXWindow", "children": [2, 3]},
            2: {
                "AXRole": "AXButton",
                "AXIdentifier": "save",
                "AXTitle": "存盘",
                "enabled": True,
            },
            3: {
                "AXRole": "AXTextField",
                "AXSubrole": "AXSecureTextField",
                "children": [4],
            },
            4: {"AXRole": "AXButton", "AXTitle": "private", "AXIdentifier": "private"},
        }
        self.hit = Mock(return_value=True)
        self.press = Mock()

    def checked_pid(self, node):
        return self.pid

    def foreground(self):
        return self.pid, self.window

    def equal(self, first, second):
        return first is not None and first == second

    def attr(self, node, key):
        assert key == "AXWindow"
        return self.window

    def text(self, node, key):
        assert key != "AXValue" and node != 4
        return self.nodes[node].get(key, "")

    def enabled(self, node):
        return self.nodes[node].get("enabled")

    def children(self, node, limit):
        children = self.nodes[node].get("children", [])
        if len(children) > limit:
            raise ValueError
        return children

    def pair(self, node, key, kind):
        return (2, 3) if kind == 1 else (6, 4)


def _window_row(number):
    return {
        "kCGWindowOwnerPID": 73,
        "kCGWindowLayer": 0,
        "kCGWindowNumber": number,
        "kCGWindowBounds": {"X": 2, "Y": 3, "Width": 6, "Height": 4},
    }


@pytest.fixture
def observed(monkeypatch):
    api = FakeAX()
    monkeypatch.setattr(controls.sys, "platform", "darwin")
    monkeypatch.setattr(controls.macos_ax, "session", lambda: nullcontext(api))
    monkeypatch.setattr(controls, "_size", lambda: (80, 60))
    monkeypatch.setattr(controls.macos_ax, "onscreen_windows", lambda: [_window_row(42)])
    view = controls.inspect_window_controls()
    assert view["source"] == "ax" and not view["truncated"]
    return api, view


def press(view, before=lambda: True):
    return controls.invoke_observed_button(
        view["window_handle"],
        view["process_id"],
        "save",
        before_invoke=before,
        expected_name="存盘",
    )


def test_foreground_observe_bind_and_press(observed):
    api, view = observed
    assert "private" not in repr(view)
    grounding = control_grounding.native_grounding(view, "存盘")
    binding = control_grounding.bind_text_target(
        "存盘",
        {"success": True, "native_controls": view, "grounding": grounding},
    )
    assert binding["source"] == "ax" and binding["window_handle"] == view["window_handle"]
    assert press(view)
    api.press.assert_called_once_with(2)


@pytest.mark.parametrize("change", ["window", "duplicate", "name", "disabled", "covered", "cancel"])
def test_live_target_changes_prevent_input(observed, change):
    api, view = observed

    def changed():
        if change == "window":
            api.nodes[5] = api.nodes[1]
            api.window = 5
        elif change == "duplicate" and 5 not in api.nodes:
            api.nodes[5] = {**api.nodes[2], "enabled": False}
            api.nodes[1]["children"].append(5)
        elif change == "name":
            api.nodes[2]["AXTitle"] = "不同按钮"
        elif change == "disabled":
            api.nodes[2]["enabled"] = False
        elif change == "covered":
            api.hit.return_value = False
        return change != "cancel"

    assert not press(view, changed)
    api.press.assert_not_called()
    if change == "duplicate":
        assert all(
            not row["automation_id"] for row in controls.inspect_window_controls()["controls"]
        )


def test_truncated_scan_cannot_bind_and_incomplete_effect_cannot_retry(observed, monkeypatch):
    api, view = observed
    monkeypatch.setattr(controls, "_MAX_ELEMENTS", 2)
    assert controls.inspect_window_controls()["truncated"]
    assert not press(view)
    api.press.assert_not_called()
    monkeypatch.setattr(controls, "_MAX_ELEMENTS", 160)
    api.press.side_effect = OSError("lost response")
    with pytest.raises(RuntimeError, match="unknown"):
        press(view)
    api.press.assert_called_once()


def test_same_window_can_execute_in_an_independent_ax_session(observed, monkeypatch):
    _, view = observed
    other = FakeAX()
    monkeypatch.setattr(controls.macos_ax, "session", lambda: nullcontext(other))
    assert controls.inspect_window_controls()["window_handle"] == view["window_handle"] == 42
    assert press(view)
    other.press.assert_called_once_with(2)


@pytest.mark.parametrize("numbers", [[81], [42, 81], []])
def test_replaced_or_ambiguous_quartz_windows_reject_old_snapshot(observed, monkeypatch, numbers):
    api, view = observed
    monkeypatch.setattr(
        controls.macos_ax, "onscreen_windows", lambda: [_window_row(n) for n in numbers]
    )
    changed = controls.inspect_window_controls()
    assert changed["truncated"] == (len(numbers) != 1)
    if changed["truncated"]:
        assert all(not row["automation_id"] for row in changed["controls"])
    assert not press(view)
    api.press.assert_not_called()


@pytest.mark.parametrize("visible_owner", [73, 86])
def test_transient_system_ax_requires_matching_focused_element_owner(monkeypatch, visible_owner):
    from app.desktop_automation import macos_ax

    calls = []
    api = Mock()
    api.own.side_effect = lambda obj: obj
    api.ax.AXUIElementCreateSystemWide.side_effect = ["system1", "system2"]
    api.checked_pid.return_value = 73
    api.text.side_effect = lambda obj, key: "AXButton" if obj == "element" else "AXWindow"

    def onscreen():
        calls.append("quartz")
        return [{"kCGWindowLayer": 0, "kCGWindowOwnerPID": visible_owner}]

    def attr(obj, key):
        calls.append(key)
        if key == "AXFocusedApplication":
            raise macos_ax.AXReadError(key, -25204)
        return {("system2", "AXFocusedUIElement"): "element", ("element", "AXWindow"): "window"}[
            obj, key
        ]

    monkeypatch.setattr(macos_ax, "onscreen_windows", onscreen)
    api.attr.side_effect = attr
    if visible_owner == 73:
        assert macos_ax.AXSession.foreground(api) == (73, "window")
    else:
        with pytest.raises(macos_ax.AXReadError, match="not_onscreen"):
            macos_ax.AXSession.foreground(api)
    assert calls == ["quartz", "AXFocusedApplication", "AXFocusedUIElement", "AXWindow"]


@pytest.mark.parametrize("change", ["background", "target", "focus", "geometry", "partial", "click"])
def test_mac_keyboard_rechecks_exact_window_after_approval(monkeypatch, change):
    from app.desktop_automation import computer_desktop as desktop
    from tests.fixtures.desktop_display import FakeGui

    gui = FakeGui()
    adapter = desktop.PyAutoGuiComputer(gui=gui)
    view = {"source": "ax", "window_handle": 3, "process_id": 4, "window_bounds": [1, 1, 8, 8],
            "input_size": [16, 12], "controls": [], "truncated": False}
    monkeypatch.setattr(desktop.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(desktop, "_capture_allowed", lambda: None)
    monkeypatch.setattr(desktop.MacDriver, "accessibility_trusted", lambda self: True)
    monkeypatch.setattr(controls, "inspect_window_controls", lambda: view.copy())
    monkeypatch.setattr(controls, "foreground_identity", lambda: controls.identity(view))
    expected = adapter.observe(include_controls=True)
    expected.update(window_handle=3, process_id=4)
    gui.image.putpixel((2, 2) if change == "target" else (0, 0), (1, 2, 3))
    if change == "focus":
        view["window_handle"] += 1
    if change == "geometry":
        gui.input_size = (15, 12)
    if change == "partial":
        view["truncated"] = True
    steps = [{"action": "press", "keys": ["esc"]}]
    if change == "click":
        steps.append({"action": "click", "x": 2, "y": 2})
    result = adapter.execute(steps, None, expected, lambda: False)
    assert bool(gui.calls) == (change == "background")
    if not gui.calls:
        assert result["code"] == "stale_observation"


def test_native_mac_chord_clears_flags_even_on_failure(monkeypatch):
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
        module.PyAutoGuiComputer()._press(gui, ["command", "l"])
    assert quartz.CGEventSetFlags.call_args_list == [call("down", 42), call("up", 0)]
    assert quartz.CGEventPost.call_args_list == [call(0, "down"), call(0, "up")]
    gui.failSafeCheck.assert_called_once()


@pytest.mark.parametrize("key", ["return", "enter"])
def test_mac_single_key_uses_one_native_pair(monkeypatch, key):
    monkeypatch.setattr(module.platform, "system", lambda: "Darwin")
    post = Mock()
    monkeypatch.setattr(controls, "post_key", post)
    gui = Mock()
    module.PyAutoGuiComputer()._press(gui, [key])
    post.assert_called_once_with(gui, key, command=False)
    gui.keyUp.assert_not_called()


def test_mac_editor_unicode_preserves_clipboard(monkeypatch):
    import sys
    from unittest.mock import call

    monkeypatch.setattr(module.platform, "system", lambda: "Darwin")
    step = {"action": "type", "text": "你🐇"}
    assert module._uses_clipboard(step, {})
    assert not module._uses_clipboard(step, {"window_digest": "editor:verified"})
    quartz = Mock(kCGEventFlagMaskCommand=8, kCGEventFlagMaskControl=4, kCGEventFlagMaskAlternate=2)
    quartz.CGEventSourceFlagsState.return_value = 0
    quartz.CGEventCreateKeyboardEvent.side_effect = ["d", "u", "D", "U"]
    monkeypatch.setitem(sys.modules, "Quartz", quartz)
    controls.write_text(Mock(PAUSE=0, DARWIN_CATCH_UP_TIME=0), step["text"], lambda: False)
    assert quartz.CGEventKeyboardSetUnicodeString.call_args_list == [
        call("d", 1, "你"), call("u", 1, "你"), call("D", 2, "🐇"), call("U", 2, "🐇")
    ]


def test_mac_text_does_not_inherit_shortcut_flags(monkeypatch):
    import sys
    from unittest.mock import call

    quartz = Mock(kCGEventFlagMaskCommand=8, kCGEventFlagMaskControl=4,
                  kCGEventFlagMaskAlternate=2, kCGEventFlagMaskShift=1)
    quartz.CGEventCreateKeyboardEvent.side_effect = ["d", "u", "D", "U"]
    quartz.CGEventSourceFlagsState.side_effect = [0, 0, 8]
    monkeypatch.setitem(sys.modules, "Quartz", quartz)
    gui = Mock(PAUSE=0, DARWIN_CATCH_UP_TIME=0)
    gui.platformModule.keyboardMapping = {"h": 4, ":": 41}
    gui.isShiftCharacter.side_effect = [False, True]
    with pytest.raises(RuntimeError, match="修饰键"):
        controls.write_text(gui, "h:o", lambda: False)
    assert quartz.CGEventSetFlags.call_args_list == [
        call("d", 0), call("u", 0), call("D", 1), call("U", 0)
    ]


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


def test_exact_keyboard_window_pixels_independent_of_desktop_overlay(monkeypatch):
    view = {"window_handle": 3, "process_id": 4, "window_bounds": [1, 1, 8, 8],
            "input_size": [16, 12], "controls": []}
    screen = Image.new("RGB", (16, 12))
    target = Image.new("RGB", (7, 7))
    capture = Mock(return_value=target)
    monkeypatch.setattr(controls.macos_capture, "window_image", capture)
    monkeypatch.setattr(controls, "inspect_window_controls", lambda: view.copy())
    expected = {**view, "window_digest": controls.window_digest(view, screen, native=True)}
    capture.assert_called_once_with(3, 4)
    screen.putpixel((3, 3), (1, 1, 1))
    assert not controls.keyboard_change([{"action": "press"}], expected, screen)
    assert controls.keyboard_change([{"action": "click"}], expected, screen)
    target.putpixel((3, 3), (1, 1, 1))
    assert controls.keyboard_change([{"action": "press"}], expected, screen)


def test_navigation_receipt_checks_original_site_without_replaying(monkeypatch):
    from app.domain.autonomy.computer_use_policy import navigation_assertion
    from app.application.agent_orchestrator.verification_surface import _assertion_matches
    from app.infrastructure.xiaox.tools import _desktop_keys

    focus = _desktop_keys({"action": "press", "keys": ["cmd+l"]})
    enter = {"action": "press", "keys": ["enter"]}
    typed = {"action": "type", "text": "https://example.org/"}
    assertion = navigation_assertion([focus, typed, focus, enter])
    assert assertion == navigation_assertion([focus, typed, enter])
    assert assertion == {"kind": "document_origin", "expected": "https://example.org"}
    assert navigation_assertion([focus, dict(typed, text="https://example.org/private"), enter]) is None
    assert navigation_assertion([focus, typed, enter, enter]) is None
    original = {"status": "needs_verification", "success": False, "executed": True}
    read = Mock(side_effect=[None, "https://other.example.org", "https://example.org"])
    monkeypatch.setattr(controls, "document_origin", read)
    assert not controls.finish_navigation(original, assertion, {}, lambda: False)["success"]
    result = controls.finish_navigation(original, assertion, {}, lambda: False)
    assert _assertion_matches(assertion, result["verification"], 0)
    assert "example.org" not in str(result)
    assert not controls.finish_navigation(original, assertion, {}, lambda: True)["success"]
    assert read.call_count == 3


def test_document_origin_ignores_address_bar_and_nested_web_content():
    api = Mock()
    api.checked_pid.return_value = 73
    api.children.side_effect = lambda node, _: {1: [2, 3], 3: [4]}[node]
    api.text.side_effect = lambda n, k: {
        (1, "AXRole"): "AXWindow", (2, "AXRole"): "AXTextField",
        (3, "AXRole"): "AXGroup", (4, "AXRole"): "AXWebArea",
        (4, "AXURL"): "https://example.org/page",
    }[n, k]
    assert controls._web_document(api, 1, 73) == "https://example.org/page"
    assert controls._web_document(api, 1, 99) == ""


def test_verified_site_completes_only_its_bound_surface():
    from app.domain.browser_receipt import evidence_hash, observed_assertion
    from app.domain.task_lifecycle.results import (
        verification_supports_surface_completion as accepts,
        verification_supports_business_completion,
    )

    condition = {"kind": "document_origin", "expected": "https://example.org"}
    contract = {"protocol": "xcagi.result-verification.v1", "tool_id": "desktop_automation",
                "action": "computer_execute", "read_only": False, "input_sha256": evidence_hash({}),
                "surface_acceptance": {"scope": "recorded_document_origin", "assertion": condition,
                                       "effect_request_id": "nav", "business_effect_verified": False,
                                       "frozen_at": 1}}
    contract["contract_sha256"] = evidence_hash(contract)
    output = {"success": True, "verified": True, "executed": True, "request_id": "nav",
              "verification": observed_assertion(condition, condition["expected"])}
    checks = [{"check_id": "computer_effect", "source": "computer_effect", "status": "passed",
               "evidence": {"verification_scope": "recorded_document_origin", "request_id": "nav",
                            "params_sha256": contract["input_sha256"], "business_effect_verified": False,
                            "contract_sha256": contract["contract_sha256"]}}]
    report = {"protocol": contract["protocol"], "accepted": True, "code": "result_verified",
              "checks": checks, "status": "verified", "contract_sha256": contract["contract_sha256"],
              "output_sha256": evidence_hash(output), "evidence_sha256": evidence_hash(checks)}
    report["report_sha256"] = evidence_hash(report)
    assert accepts(report, contract, output)
    assert not verification_supports_business_completion(report)
    assert not accepts(report, contract, dict(output, request_id="other"))
    assert not accepts(report, dict(contract, action="different"), output)


def test_control_read_only_counts_for_matching_verified_navigation(monkeypatch):
    from app.domain.task_lifecycle import results

    read = {"tool_id": "desktop_automation", "action": "computer_observe", "read_only": True,
            "generation": 2, "receipt": {"execution_receipt_verified": True, "contract_checked": True,
                "business_effect_verified": False, "tool_calls": [{"status": "completed", "action": "computer_observe",
                    "output": {"success": True, "snapshot_id": "original"}}]}}
    nav = {"action": "computer_execute", "state": "completed", "generation": 2,
           "params": {"snapshot_id": "original"}}
    monkeypatch.setattr(results, "verified_document_navigation", lambda row: True)
    assert results.navigation_read(read, [nav], bool)
    assert not results.navigation_read(read, [nav], lambda _: False)
    assert not results.navigation_read(read, [dict(nav, generation=3)], bool)
    assert not results.navigation_read(read, [dict(nav, params={"snapshot_id": "other"})], bool)
    assert not results.navigation_read(read, [], bool)


def test_douyin_profile_only_matches_the_top_document_and_header(observed):
    api, view = observed
    url = "https://www.douyin.com/user/profile_12345678"
    api.nodes[2] = {"AXRole": "AXWebArea", "AXURL": url, "children": [5]}
    api.nodes[5] = {"AXRole": "AXStaticText", "AXValue": "获赞 15 抖音号： account_1 IP属地：北京"}
    api.text = lambda n, k: api.nodes[n].get(k, "")
    assert controls.document_profile(view) == ("profile_12345678", "account_1")
    api.nodes[5]["AXValue"] = "抖音号"
    api.nodes[2]["children"] += [6, 7]
    api.nodes[6] = {"AXRole": "AXStaticText", "AXValue": "："}
    api.nodes[7] = {"AXRole": "AXStaticText", "AXValue": " account_1"}
    assert controls.document_profile(view) == ("profile_12345678", "account_1")
    api.nodes[2]["AXURL"] = url.replace(".com", ".com.example.org")
    assert not controls.document_profile(view)
    api.nodes[2]["AXURL"] = url
    api.nodes[5]["AXRole"] = "AXTextField"
    assert not controls.document_profile(view)


def test_web_editor_pins_draft_peer_focus_and_no_extra_steps(observed):
    api, view = observed
    api.own, api.ax = lambda v: v, Mock()
    api.attr = lambda n, k: {"AXFocusedUIElement": 5, "AXWindow": 1, "AXParent": 2, "AXValue": 7}[k]
    api.key = lambda key: 7
    api.nodes[2] = {"AXRole": "AXWebArea", "AXURL": "https://www.douyin.com/user/profile", "children": [6, 5]}
    api.nodes[5] = {"AXRole": "AXTextArea", "AXValue": ""}
    api.nodes[6] = {"AXRole": "AXStaticText", "AXValue": "peer A"}
    api.text = lambda n, k: api.nodes[n].get(k, "")
    initial = controls.web_editor_digest(view)
    assert initial.startswith("editor:")
    api.nodes[5]["AXValue"] = "\u200b\n"
    assert controls.web_editor_digest(view) == initial
    api.nodes[5]["AXValue"] = "发送消息\n\u200b"
    assert not controls.web_editor_digest(view)
    api.nodes[5]["children"] = [8]
    api.nodes[8] = {"AXRole": "AXGroup", "children": [7]}
    api.nodes[7] = {"AXRole": "AXStaticText", "AXValue": "发送消息"}
    assert controls.web_editor_digest(view) == initial
    api.nodes[5]["AXValue"] = "发送消息"
    assert not controls.web_editor_digest(view)
    api.nodes[5]["AXValue"] = "你好"
    assert not controls.web_editor_digest(view)
    assert controls.web_editor_digest(view, "你好") == initial
    api.nodes[6]["AXValue"] = "peer B"
    assert controls.web_editor_digest(view, "你好") != initial
    batch = [{"action": "type", "text": "你好"}, {"action": "press", "keys": ["enter"]}]
    assert controls.reply_batch(batch)
    existing = controls.web_editor_digest(view, None)
    assert controls.reply_steps(batch, existing) == batch[1:]
    assert not controls.reply_steps([{"action": "type", "text": "不一致"}, batch[1]], existing)
    assert controls.reply_steps(batch, initial) == batch
    assert not controls.reply_batch(batch + batch[1:])
    assert not controls.reply_batch([{"action": "type", "text": "你好\n"}])
    api.nodes[2]["children"].insert(0, 9)
    api.nodes[9] = {"AXRole": "AXLink", "AXURL": "https://www.douyin.com/video/123",
                    "AXTitle": "作品 00:17 / 01:16", "children": [10]}
    api.nodes[10] = {"AXRole": "AXStaticText", "AXValue": "00:17"}
    playing = controls.web_editor_digest(view, None)
    api.nodes[9]["AXTitle"], api.nodes[10]["AXValue"] = "作品 00:30 / 01:16", "00:30"
    assert playing and controls.web_editor_digest(view, None) == playing
    api.nodes[9].update(AXTitle="作品", children=[])
    assert controls.web_editor_digest(view, None) == playing
    api.nodes[9]["AXTitle"] = "其他作品"
    assert controls.web_editor_digest(view, None) != playing
    api.nodes[9]["AXTitle"] = "作品"
    api.nodes[6]["AXValue"] = "peer C"
    assert controls.web_editor_digest(view, None) != playing
    api.nodes[6]["AXValue"], api.nodes[9]["AXURL"] = "peer B", "https://www.douyin.com/video/124"
    assert controls.web_editor_digest(view, None) != playing
