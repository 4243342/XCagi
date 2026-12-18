"""Bounded accessibility inspection and AXPress on the focused macOS window."""

import hashlib
import json
import math
import re
import sys
import time
from collections import Counter

from app.desktop_automation import macos_ax, macos_capture
from app.desktop_automation.control_grounding import normalized_text
from app.utils.operational_errors import BOUNDARY_ERRORS

_MAX_ELEMENTS = 160
_EDIT_ROLES = {"AXTextField", "AXTextArea", "AXComboBox", "AXSecureTextField"}
_NAMED_ROLES = {"AXButton", "AXCheckBox", "AXRadioButton", "AXMenuItem", "AXLink"}


def post_key(gui, key, *, command=False):
    """Set modifiers on key-down only. Never inherit the preceding chord."""
    import Quartz

    gui.failSafeCheck()
    unicode_char = len(key) == 1 and not key.isascii() and not command
    key_code = 0 if unicode_char else gui.platformModule.keyboardMapping.get(key.lower())
    if key_code is None:
        raise ValueError("当前键盘不支持这个按键")
    flags = Quartz.kCGEventFlagMaskCommand if command else (
        Quartz.kCGEventFlagMaskShift if gui.isShiftCharacter(key) else 0
    )
    down, up = (Quartz.CGEventCreateKeyboardEvent(None, key_code, state) for state in (True, False))
    if down is None or up is None:
        raise RuntimeError("系统未能创建快捷键事件")
    if unicode_char:
        for event in (down, up):
            Quartz.CGEventKeyboardSetUnicodeString(event, len(key.encode("utf-16-le")) // 2, key)
        flags = 0
    Quartz.CGEventSetFlags(down, flags)
    Quartz.CGEventSetFlags(up, 0)
    try:
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, down)
    finally:
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, up)
    time.sleep(gui.PAUSE if command or len(key) > 1 else gui.DARWIN_CATCH_UP_TIME)


def write_text(gui, text, cancelled):
    import Quartz

    for char in text:
        if cancelled():
            return True
        flags = Quartz.CGEventSourceFlagsState(Quartz.kCGEventSourceStateCombinedSessionState)
        if flags & (Quartz.kCGEventFlagMaskCommand | Quartz.kCGEventFlagMaskControl | Quartz.kCGEventFlagMaskAlternate):
            raise RuntimeError("修饰键未释放，已停止文字输入")
        post_key(gui, char)
    time.sleep(gui.PAUSE)
    return False


def _window_number(api, pid, window):
    """Resolve a unique live CGWindowID, stable across worker processes."""
    pos = api.pair(window, "AXPosition", 1)
    size = api.pair(window, "AXSize", 2)
    if not pos or not size or not all(math.isfinite(v) for v in (*pos, *size)) or min(size) <= 0:
        return None
    matches = []
    for row in macos_ax.onscreen_windows():
        if row.get("kCGWindowOwnerPID") != pid or row.get("kCGWindowLayer") != 0:
            continue
        rect = row.get("kCGWindowBounds") or {}
        frame = [rect.get(k) for k in ("X", "Y", "Width", "Height")]
        # Quartz may round the AX frame to the nearest screen point.
        if all(
            actual is not None and abs(actual - expected) <= 0.5
            for actual, expected in zip(frame, (*pos, *size))
        ):
            matches.append(row.get("kCGWindowNumber"))
    if len(matches) == 1 and matches[0] is not None and matches[0] > 0:
        return int(matches[0])
    return None


def _size():
    from Quartz import CGDisplayBounds, CGMainDisplayID

    bounds = CGDisplayBounds(CGMainDisplayID())
    return int(bounds.size.width), int(bounds.size.height)


def _bounds(api, node, size):
    pos = api.pair(node, "AXPosition", 1)
    extent = api.pair(node, "AXSize", 2)
    if not pos or not extent or not all(math.isfinite(v) for v in (*pos, *extent)):
        return None
    x, y = pos
    w, h = extent
    if w <= 0 or h <= 0:
        return None
    # 允许部分超出屏幕的窗口（例如右侧贴边或部分在副屏），按可见区域裁剪。
    left, top = max(0.0, x), max(0.0, y)
    right, bottom = min(float(size[0]), x + w), min(float(size[1]), y + h)
    if right <= left or bottom <= top:
        return None
    return [math.floor(left), math.floor(top), math.ceil(right), math.ceil(bottom)]


def _identity(api, node):
    value = api.text(node, "AXIdentifier")
    return value if 0 < len(value) <= 256 and all(c.isprintable() for c in value) else ""


def _scan(api, pid, window, size):
    stack = [window]
    controls, matches = [], {}
    counts = Counter()
    deadline = time.monotonic() + 2
    seen = 0
    try:
        while stack:
            if time.monotonic() >= deadline:
                raise ValueError("scan timed out")
            node = stack.pop()
            seen += 1
            if seen > _MAX_ELEMENTS or api.checked_pid(node) != pid:
                raise ValueError("AX scope changed")
            role = api.text(node, "AXRole")
            if not role:
                raise ValueError("unknown AX role")
            private = role in _EDIT_ROLES or api.text(node, "AXSubrole") == "AXSecureTextField"
            if node != window:
                identity = _identity(api, node) if role == "AXButton" and not private else ""
                if identity:
                    counts[identity] += 1  # include hidden and disabled duplicates
                    matches[identity] = node
                bounds = _bounds(api, node, size)
                if bounds:
                    controls.append(
                        {
                            "automation_id": identity,
                            "control_type": "Edit" if private else role.removeprefix("AX"),
                            "name": api.text(node, "AXTitle")[:128]
                            if not private and role in _NAMED_ROLES
                            else "",
                            "bounds": bounds,
                            "enabled": None if private else api.enabled(node),
                        }
                    )
            if not private:
                stack.extend(api.children(node, _MAX_ELEMENTS - seen - len(stack)))
        if time.monotonic() >= deadline:
            raise ValueError("scan timed out")
        complete = True
    except ValueError:
        complete = False
    for control in controls:
        if not complete or counts[control["automation_id"]] != 1:
            control["automation_id"] = ""
    unique = {key: value for key, value in matches.items() if complete and counts[key] == 1}
    return controls, unique, complete


def _focused(api, pid, window):
    current_pid, current = api.foreground()
    return pid == current_pid and api.equal(window, current)


def foreground_identity() -> tuple[int, int] | None:
    """Resolve only the current focused AX window to its stable Quartz window number."""
    with macos_ax.session() as api:
        pid, window = api.foreground()
        number = _window_number(api, pid, window)
        if number is not None and _focused(api, pid, window):
            return number, pid
    return None


def identity(controls):
    if controls and controls.get("window_handle") and controls.get("process_id"):
        return controls["window_handle"], controls["process_id"]
    return None


def window_digest(controls, image, *, native=False):
    """Bind the original AX tree and exact foreground pixels, never store the image."""
    if not identity(controls) or controls.get("truncated"):
        return None
    bounds, size = controls.get("window_bounds"), controls.get("input_size")
    if not bounds or not size:
        return None
    box = tuple(
        (math.floor if i < 2 else math.ceil)(v * image.size[i % 2] / size[i % 2])
        for i, v in enumerate(bounds)
    )
    # Browser tabs expose live RAM usage in their AX label, even when the page,
    # selection and visible pixels are unchanged. Retain the actual tab title.
    stable = dict(controls)
    if "controls" in controls:
        stable["controls"] = [
            dict(item, name=re.sub(
                r" - (?:内存使用量|Memory usage) - [0-9.,]+ [KMGT]B$", "", item.get("name", "")
            )) if item.get("control_type") == "RadioButton" else item
            for item in controls["controls"]
        ]
    pixels = macos_capture.window_image(*identity(controls)) if native else image.crop(box)
    digest = hashlib.sha256(json.dumps([stable, image.size, pixels.size], sort_keys=True).encode())
    digest.update(pixels.tobytes())
    return ("sc:" if native else "") + digest.hexdigest()


def bind_window(observation, image, query, sites):
    controls = observation["native_controls"]
    native = query is None and observation.get("capture_method") == "screencapturekit"
    digest = None
    if query is None and any(site == "https://www.douyin.com" for site in sites):
        reason = []
        digest = web_editor_digest(controls, None, reason=reason)
        if digest.count(":") == 2:
            observation["editor_status"] = "已有草稿，仅完全相同的输入加回车可确认，不重复输入"
        if reason:
            observation["editor_status"] = reason[0]
    digest = digest or window_digest(controls, image, native=native)
    if digest:
        observation["window_digest"] = digest


def web_editor_digest(expected, draft="", *, reason=None):
    """Bind a focused Douyin text area to its actual page, peer context and draft."""
    def reject(code):
        if reason is not None:
            reason.append(code)
        return ""

    with macos_ax.session() as api:
        pid, window = api.foreground()
        if identity(expected) != (_window_number(api, pid, window), pid):
            return reject("editor_window")
        system = api.own(api.ax.AXUIElementCreateSystemWide())
        editor = api.attr(system, "AXFocusedUIElement")
        if (not editor or api.checked_pid(editor) != pid or api.text(editor, "AXRole") != "AXTextArea"
                or not api.equal(api.attr(editor, "AXWindow"), window)
                or api.text(editor, "AXSubrole") == "AXSecureTextField"):
            return reject("editor_focus")
        bounds = _bounds(api, editor, _size())
        if not bounds:
            return reject("editor_bounds")
        if not api.hit(editor, bounds, editor_pid=pid):
            return reject("editor_hit")
        if not api.attr(editor, "AXValue"):
            return reject("editor_unreadable")
        parent = api.attr(editor, "AXParent")
        node = editor
        for _ in range(40):
            node = api.attr(node, "AXParent")
            if not node or api.checked_pid(node) != pid:
                return reject("editor_scope")
            if api.text(node, "AXRole") == "AXWebArea":
                break
        else:
            return reject("editor_tree")
        url = api.text(node, "AXURL")
        if not url.startswith("https://www.douyin.com/") or url != _web_document(api, window, pid):
            return reject("editor_site")
        # Discard all page data after hashing. No clipboard, message or DOM content in the receipt.
        digest = hashlib.sha256(json.dumps([pid, url, bounds, _identity(api, editor)]).encode())
        pending, found = [node], False
        for _ in range(1024):
            if not pending:
                break
            current = pending.pop()
            if api.checked_pid(current) != pid:
                return reject("editor_process")
            role = api.text(current, "AXRole")
            if api.equal(current, editor):
                digest.update(b"focused-editor")
                found = True
                continue
            if role in _EDIT_ROLES or (current != node and role == "AXWebArea"):
                continue
            text = api.text(current, "AXValue") if role == "AXStaticText" else ""
            if re.fullmatch(r"[0-9]{1,2}分钟前", text):
                text = "分钟前"
            link = api.text(current, "AXURL") if role == "AXLink" else ""
            # Profile video previews expose a ticking playhead in both title and descendants.
            # Bind the exact video URL. A composer inside a preview cannot satisfy 'found'.
            if url.startswith("https://www.douyin.com/user/") and re.fullmatch(
                r"https://www\.douyin\.com/video/[0-9]+", link
            ):
                title = re.sub(r"\s*\b\d{2}:\d{2} / \d{2}:\d{2}\b", "", api.text(current, "AXTitle"))
                digest.update(json.dumps([role, link, title]).encode())
                continue
            digest.update(json.dumps([role, text, link, api.text(current, "AXTitle")]).encode())
            children = api.children(current, 1024)
            # The upload and send buttons following the editor change as it fills.
            # Retain the peer and message history, and all other containers.
            if api.equal(current, parent):
                for index, child in enumerate(children):
                    if api.equal(child, editor):
                        children = children[:index + 1]
                        break
            pending.extend(reversed(children))
        if pending or not found:
            return reject("editor_context")
        if not _focused(api, pid, window) or not api.equal(api.attr(system, "AXFocusedUIElement"), editor):
            return reject("editor_focus_changed")
        # Chromium adds a trailing paragraph break to contenteditable values.
        raw = api.text(editor, "AXValue")
        value = raw.strip("\u200b\ufeff\r\n\u2028\u2029")
        if not raw and not api.equal(api.attr(editor, "AXValue"), api.key("")):
            return reject("editor_unreadable")
        # The empty composer exposes its placeholder and a separate zero-width paragraph.
        if raw in {"发送消息\n\u200b", "发送消息\n\u200b\n"}:
            children = api.children(editor, 16)
            for _ in range(16):
                if not children:
                    return reject("editor_placeholder")
                child = children.pop()
                if api.checked_pid(child) != pid:
                    return reject("editor_process")
                if api.text(child, "AXRole") == "AXStaticText" and api.text(child, "AXValue") == "发送消息":
                    break
                children.extend(api.children(child, 16))
            else:
                return reject("editor_placeholder")
            value = ""
        context = "editor:" + digest.hexdigest()
        if draft is None and value:
            return context + ":" + hashlib.sha256(value.encode()).hexdigest()
        if value != (draft or ""):
            return reject("editor_draft_changed")
        return context


def reply_batch(steps):
    return (len(steps) in (1, 2) and steps[0].get("action") == "type"
            and not any(c in steps[0]["text"] for c in "\r\n\t")
            and (len(steps) == 1 or steps[1] == {"action": "press", "keys": ["enter"]}))


def reply_steps(steps, digest):
    if not reply_batch(steps):
        return []
    if digest.count(":") == 1:
        return steps
    # A prior task may have typed successfully before stopping. Never append to a draft.
    if len(steps) == 2 and digest.endswith(":" + hashlib.sha256(steps[0]["text"].encode()).hexdigest()):
        return steps[1:]
    return []


def keyboard_change(steps, expected, image):
    """An approved keyboard batch may ignore only changes outside its original window."""
    digest = expected.get("window_digest")
    if not digest or any(step["action"] not in {"press", "type"} for step in steps):
        return "屏幕已经变化，请重新观察后规划"
    controls = inspect_window_controls()
    if not controls or controls.get("truncated"):
        return "未能完整读取审批后的前台窗口，请将目标窗口置前后重新观察"
    if identity(controls) != identity(expected):
        return "审批后前台窗口已切换，请切回原窗口并重新观察"
    if digest != window_digest(controls, image, native=digest.startswith("sc:")):
        return "原窗口画面、位置或控件已变化，请重新观察"
    return None


def unchanged_window(controls, before, after, grounding):
    """A new observation may use the latest full frame when only background pixels changed."""
    bounds = controls.get("window_bounds")
    original = window_digest(controls, before)
    if not original:
        return False
    if grounding and grounding.get("source") != "ax":
        point = grounding.get("candidate") or {}
        x, y = point.get("x", -1), point.get("y", -1)
        if grounding.get("status") == "candidate" and not (
            bounds[0] <= x < bounds[2] and bounds[1] <= y < bounds[3]
        ):
            return False
    return original == window_digest(inspect_window_controls(), after)


def inspect_window_controls():
    if sys.platform != "darwin":
        return None
    try:
        with macos_ax.session() as api:
            pid, window = api.foreground()
            size = _size()
            controls, _, complete = _scan(api, pid, window, size)
            number = _window_number(api, pid, window)
            if number is None:
                complete = False
                for control in controls:
                    control["automation_id"] = ""
            if _focused(api, pid, window):
                return {
                    "source": "ax",
                    "window_bounds": _bounds(api, window, size),
                    "process_id": pid,
                    "window_handle": number,
                    **({"native_save_panel": True} if api.text(window, "AXIdentifier") == "save-panel" else {}),
                    "input_size": list(size),
                    "controls": controls,
                    "truncated": not complete,
                }
    except BOUNDARY_ERRORS:
        pass
    return None


def invoke_observed_button(
    window_handle, process_id, automation_id, *, before_invoke, expected_name=None
):
    if sys.platform != "darwin" or not isinstance(automation_id, str) or not automation_id:
        return False
    attempted = False
    try:
        with macos_ax.session() as api:
            pid, window = api.foreground()
            if (
                pid != process_id
                or type(window_handle) is not int
                or _window_number(api, pid, window) != window_handle
            ):
                return False
            size = _size()
            _, targets, _ = _scan(api, pid, window, size)
            target = targets.get(automation_id)
            if not target or not before_invoke():
                return False
            # Read the tree again after the screen and cancellation checks.
            _, targets, _ = _scan(api, pid, window, size)
            if not api.equal(target, targets.get(automation_id)):
                return False
            bounds = _bounds(api, target, size)
            if (
                not bounds
                or not before_invoke()
                or api.enabled(target) is not True
                or api.text(target, "AXRole") != "AXButton"
                or _identity(api, target) != automation_id
                or not api.equal(api.attr(target, "AXWindow"), window)
                or (
                    expected_name is not None
                    and normalized_text(api.text(target, "AXTitle"))
                    != normalized_text(expected_name)
                )
                or not api.hit(target, bounds)
                or _window_number(api, pid, window) != window_handle
                or not _focused(api, pid, window)
            ):
                return False
            attempted = True
            api.press(target)
            return True
    except BOUNDARY_ERRORS as exc:
        if attempted:
            raise RuntimeError("native invocation outcome is unknown") from exc
        return False


def observation_change(observation, image, frame):
    controls = observation["native_controls"]
    focus = identity(controls)
    if not focus or foreground_identity() != focus:
        return "前台窗口已切换或无法识别，请聚焦目标窗口"
    digest = observation.get("window_digest", "")
    if digest.startswith("editor:"):
        return None if web_editor_digest(controls, None) == digest else "回复框或会话已切换"
    if digest.startswith("sc:"):
        if digest == window_digest(inspect_window_controls(), frame, native=True):
            return None
        return "目标窗口内容或控件已变化，请重新观察"
    if unchanged_window(controls, image, frame, observation.get("grounding")):
        return None
    if not observation.get("window_digest"):
        reason = observation.get("editor_status")
        return f"无法核对网页回复框（{reason}）" if reason else "未能完整读取前台窗口范围和控件"
    if observation["window_digest"] != window_digest(controls, frame):
        return "前台窗口内画面持续变化，请等待画面稳定"
    return "前台控件或定位目标发生变化，请重新观察"


def _web_document(api, window, pid, *, profile=False):
    # Only the top web area. Never inspect address suggestions, embedded frames or fields.
    stack = [window]
    for _ in range(_MAX_ELEMENTS):
        if not stack:
            break
        node = stack.pop()
        if api.checked_pid(node) != pid:
            return ""
        role = api.text(node, "AXRole")
        if role == "AXWebArea":
            url = api.text(node, "AXURL")
            if not profile:
                return url
            return _profile_header(api, node, pid, url)
        if role in {"AXWindow", "AXGroup", "AXScrollArea", "AXSplitGroup", "AXTabGroup"}:
            stack.extend(reversed(api.children(node, _MAX_ELEMENTS)))
    return ""


def _profile_header(api, node, pid, url):
    match = re.fullmatch(r"https://www\.douyin\.com/user/([a-zA-Z0-9_-]+)/?(?:[?#].*)?", url)
    if not match:
        return ""
    # Read only the public profile header. Skip inputs, embedded frames and posts.
    header, fragment = [node], ""
    for _ in range(512):
        if not header:
            break
        item = header.pop()
        if api.checked_pid(item) != pid:
            return ""
        role = api.text(item, "AXRole")
        if role == "AXStaticText":
            text = api.text(item, "AXValue").strip()
            if not text:
                continue
            # Edge may split the label, colon and public ID across inline spans.
            fragment += text
            number = re.fullmatch(r"(?:获赞[\d.万亿]+\s*)?抖音号[：:]\s*([a-zA-Z0-9_.-]{3,64}?)(?:\s*IP属地[：:]\s*\S+)?", fragment.replace(" ", ""))
            if number and api.text(node, "AXURL") == url:
                return match[1], number[1]
            if fragment not in {"抖音号", "抖音号：", "抖音号:"}:
                fragment = ""
        elif item == node or role in {"AXGroup", "AXScrollArea", "AXGenericContainer", "AXSection", "AXHeading", "AXParagraph"}:
            header.extend(reversed(api.children(item, 512)))
    return ""


def _focused_document(expected, *, profile=False):
    """Read the focused window's document, never the editable address field."""
    from app.domain.browser_policy import canonical_origin

    with macos_ax.session() as api:
        pid, window = api.foreground()
        if (pid, _window_number(api, pid, window)) != (expected.get("process_id"), expected.get("window_handle")):
            return None
        url = _web_document(api, window, pid, profile=profile)
        if not _focused(api, pid, window):
            return None
        try:
            return url if profile else canonical_origin(url or api.text(window, "AXDocument") or api.text(window, "AXURL"))
        except ValueError:
            return ""


def document_origin(expected):
    return _focused_document(expected)


def document_profile(expected):
    return _focused_document(expected, profile=True)


def finish_navigation(result, assertion, expected, cancelled):
    from app.domain.browser_receipt import observed_assertion

    deadline = time.monotonic() + 3
    while not cancelled():
        try:
            origin = document_origin(expected)
        except (ValueError, OSError):
            origin = ""
        if origin is None:
            return {**result, "message": "回读时已离开原窗口，未确认跳转"}
        if origin == assertion["expected"]:
            return {**result, "success": True, "verified": True, "status": "verified",
                    "verification": observed_assertion(assertion, origin)}
        if time.monotonic() >= deadline:
            break
        time.sleep(0.1)
    return {**result, "message": "未读到匹配的原窗口网页地址，未重复提交"}
