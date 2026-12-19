"""Public macOS Accessibility and Core Foundation bindings for one foreground scan."""

import ctypes as C
from contextlib import ExitStack, contextmanager
from functools import lru_cache

P = C.c_void_p
OUT = C.POINTER(P)
_INDEX = C.c_long
_ERROR = C.c_int32
_ABSENT = {-25205, -25212}  # kAXErrorAttributeUnsupported, kAXErrorNoValue
_UTF8 = 0x08000100


class AXReadError(ValueError):
    """Diagnostics contain only API attribute names and status codes, never AX values."""

    def __init__(self, stage, code=None):
        self.stage = stage
        self.code = code
        super().__init__(stage)


@lru_cache(maxsize=1)
def _frameworks():
    root = "/System/Library/Frameworks"
    ax = C.CDLL(f"{root}/ApplicationServices.framework/ApplicationServices")
    cf = C.CDLL(f"{root}/CoreFoundation.framework/CoreFoundation")
    # An undeclared ctypes return type would truncate native pointers.
    for lib, name, result, args in (
        (ax, "AXIsProcessTrusted", C.c_bool, []),
        (ax, "AXUIElementCreateSystemWide", P, []),
        (ax, "AXUIElementCreateApplication", P, [C.c_int32]),
        (
            ax,
            "AXUIElementCopyElementAtPosition",
            _ERROR,
            [P, C.c_float, C.c_float, OUT],
        ),
        (ax, "AXUIElementGetTypeID", C.c_ulong, []),
        (ax, "AXUIElementGetPid", _ERROR, [P, C.POINTER(C.c_int32)]),
        (ax, "AXUIElementSetMessagingTimeout", _ERROR, [P, C.c_float]),
        (ax, "AXUIElementCopyAttributeValue", _ERROR, [P, P, OUT]),
        (ax, "AXUIElementGetAttributeValueCount", _ERROR, [P, P, C.POINTER(_INDEX)]),
        (ax, "AXUIElementCopyAttributeValues", _ERROR, [P, P, _INDEX, _INDEX, OUT]),
        (ax, "AXUIElementPerformAction", _ERROR, [P, P]),
        (ax, "AXValueGetTypeID", C.c_ulong, []),
        (ax, "AXValueGetValue", C.c_bool, [P, C.c_uint32, P]),
        (cf, "CFRelease", None, [P]),
        (cf, "CFEqual", C.c_bool, [P, P]),
        (cf, "CFURLGetTypeID", C.c_ulong, []),
        (cf, "CFURLGetString", P, [P]),
        (cf, "CFGetTypeID", C.c_ulong, [P]),
        (cf, "CFStringGetTypeID", C.c_ulong, []),
        (cf, "CFStringCreateWithCString", P, [P, C.c_char_p, C.c_uint32]),
        (cf, "CFStringGetCString", C.c_bool, [P, P, _INDEX, C.c_uint32]),
        (cf, "CFBooleanGetTypeID", C.c_ulong, []),
        (cf, "CFBooleanGetValue", C.c_bool, [P]),
        (cf, "CFArrayGetTypeID", C.c_ulong, []),
        (cf, "CFArrayGetCount", _INDEX, [P]),
        (cf, "CFArrayGetValueAtIndex", P, [P, _INDEX]),
    ):
        function = getattr(lib, name)
        function.argtypes, function.restype = args, result
    return ax, cf


def onscreen_windows():
    from Quartz import (
        CGWindowListCopyWindowInfo,
        kCGNullWindowID,
        kCGWindowListExcludeDesktopElements,
        kCGWindowListOptionOnScreenOnly,
    )

    return (
        CGWindowListCopyWindowInfo(
            kCGWindowListOptionOnScreenOnly | kCGWindowListExcludeDesktopElements, kCGNullWindowID
        )
        or ()
    )


class AXSession:
    def __init__(self, stack):
        self.ax, self.cf = _frameworks()
        self.stack = stack
        self.keys = {}

    def own(self, pointer):
        if not pointer:
            raise AXReadError("empty_cf_object")
        self.stack.callback(self.cf.CFRelease, pointer)
        return pointer

    def key(self, name):
        if name not in self.keys:
            self.keys[name] = self.own(
                self.cf.CFStringCreateWithCString(None, name.encode("ascii"), _UTF8)
            )
        return self.keys[name]

    def attr(self, node, name):
        value = P()
        code = self.ax.AXUIElementCopyAttributeValue(node, self.key(name), C.byref(value))
        if code in _ABSENT:
            return None
        if code:
            raise AXReadError(name, code)
        return self.own(value.value)

    def text(self, node, name):
        value = self.attr(node, name)
        if name in {"AXURL", "AXDocument"} and value and self.cf.CFGetTypeID(value) == self.cf.CFURLGetTypeID():
            value = self.cf.CFURLGetString(value)
        if not value or self.cf.CFGetTypeID(value) != self.cf.CFStringGetTypeID():
            return ""
        buffer = C.create_string_buffer(1025)
        if not self.cf.CFStringGetCString(value, buffer, len(buffer), _UTF8):
            return ""
        # Reject truncated strings such as AX identifiers containing embedded NULs.
        compare = self.own(self.cf.CFStringCreateWithCString(None, buffer.value, _UTF8))
        return buffer.value.decode("utf-8") if self.cf.CFEqual(value, compare) else ""

    def enabled(self, node):
        value = self.attr(node, "AXEnabled")
        if value and self.cf.CFGetTypeID(value) == self.cf.CFBooleanGetTypeID():
            return bool(self.cf.CFBooleanGetValue(value))
        return None

    def pair(self, node, name, kind):
        value = self.attr(node, name)
        pair = (C.c_double * 2)()  # CGPoint and CGSize are two CGFloats on 64-bit macOS.
        if (
            value
            and self.cf.CFGetTypeID(value) == self.ax.AXValueGetTypeID()
            and self.ax.AXValueGetValue(value, kind, C.byref(pair))
        ):
            return tuple(pair)
        return None

    def checked_pid(self, node):
        if not node or self.cf.CFGetTypeID(node) != self.ax.AXUIElementGetTypeID():
            raise AXReadError("element_type")
        pid = C.c_int32()
        code = self.ax.AXUIElementGetPid(node, C.byref(pid))
        if code:
            raise AXReadError("element_pid", code)
        code = self.ax.AXUIElementSetMessagingTimeout(node, 0.2)
        if code:
            raise AXReadError("element_timeout", code)
        return pid.value

    def children(self, node, limit):
        key = self.key("AXChildren")
        count = _INDEX()
        code = self.ax.AXUIElementGetAttributeValueCount(node, key, C.byref(count))
        if code in _ABSENT:
            return []
        if code or not 0 <= count.value <= limit:
            raise ValueError("AX children incomplete")
        if not count.value:
            return []
        array = P()
        if self.ax.AXUIElementCopyAttributeValues(node, key, 0, count.value, C.byref(array)):
            raise ValueError("AX children unreadable")
        result = self.own(array.value)
        if (
            self.cf.CFGetTypeID(result) != self.cf.CFArrayGetTypeID()
            or self.cf.CFArrayGetCount(result) != count.value
        ):
            raise ValueError("AX children changed")
        return [self.cf.CFArrayGetValueAtIndex(result, i) for i in range(count.value)]

    def foreground(self):
        # NSWorkspace caches frontmostApplication and requires a running Cocoa
        # event loop for updates. Host workers may never run that loop.
        # Establish the current WindowServer view first. In a non-AppKit worker
        # a system-wide AX read alone may return kAXErrorCannotComplete while
        # Quartz and an independent focused-element read report a valid window.
        visible_owners = {
            row.get("kCGWindowOwnerPID")
            for row in onscreen_windows()
            if row.get("kCGWindowLayer") == 0
        }
        if not visible_owners:
            raise AXReadError("no_visible_application_window")
        system = self.own(self.ax.AXUIElementCreateSystemWide())
        app = None
        try:
            app = self.attr(system, "AXFocusedApplication")
        except AXReadError as exc:
            if exc.code != -25204:
                raise
            system = self.own(self.ax.AXUIElementCreateSystemWide())
            app = None
        app_pid = self.checked_pid(app) if app else None
        window = None
        if app:
            try:
                window = self.attr(app, "AXFocusedWindow")
            except AXReadError:
                window = None
        # Some applications expose a focused UI element without setting the
        # application-level focused window. Its owning window is independently
        # bound to the element's native PID; never substitute the main window.
        if not window:
            try:
                element = self.attr(system, "AXFocusedUIElement")
            except AXReadError:
                element = None
            if element:
                pid = self.checked_pid(element)
                if app_pid is not None and pid != app_pid:
                    raise AXReadError("focused_element_pid_changed")
                window = (
                    element
                    if self.text(element, "AXRole") == "AXWindow"
                    else self.attr(element, "AXWindow")
                )
            else:
                pid = app_pid
        else:
            pid = app_pid
        if not window or pid not in visible_owners:
            # 系统级 AXFocusedApplication 在部分宿主（如非 AppKit 工具进程或
            # 微信这类自绘窗口）可能读取失败；回退到 NSWorkspace 前台应用，
            # 只从它的原生 AX 窗口里取，不跨应用猜测。
            try:
                from AppKit import NSWorkspace

                front = NSWorkspace.sharedWorkspace().frontmostApplication()
                front_pid = int(front.processIdentifier()) if front is not None else None
            except Exception:
                front_pid = None
            if front_pid in visible_owners:
                app = self.own(self.ax.AXUIElementCreateApplication(front_pid))
                pid = front_pid
                window = None
                for name in ("AXFocusedWindow", "AXMainWindow"):
                    try:
                        candidate = self.attr(app, name)
                    except AXReadError:
                        candidate = None
                    if (
                        candidate
                        and self.checked_pid(candidate) == pid
                        and self.text(candidate, "AXRole") == "AXWindow"
                    ):
                        window = candidate
                        break
                if not window:
                    try:
                        raw = self.attr(app, "AXWindows")
                    except AXReadError:
                        raw = None
                    if raw and self.cf.CFGetTypeID(raw) == self.cf.CFArrayGetTypeID():
                        for index in range(self.cf.CFArrayGetCount(raw)):
                            candidate = self.cf.CFArrayGetValueAtIndex(raw, index)
                            if (
                                candidate
                                and self.checked_pid(candidate) == pid
                                and self.text(candidate, "AXRole") == "AXWindow"
                            ):
                                window = candidate
                                break
        if pid not in visible_owners:
            raise AXReadError("focused_application_not_onscreen")
        if not window:
            raise AXReadError("no_focused_element_window")
        if self.checked_pid(window) != pid or self.text(window, "AXRole") != "AXWindow":
            raise AXReadError("focused_window_identity")
        return pid, window

    def equal(self, a, b):
        return bool(a and b and self.cf.CFEqual(a, b))

    def hit(self, node, bounds, *, editor_pid=None):
        system = self.own(self.ax.AXUIElementCreateSystemWide())
        x, y, right, bottom = bounds
        element = P()
        if self.ax.AXUIElementCopyElementAtPosition(
            system, (x + right) / 2, (y + bottom) / 2, C.byref(element)
        ):
            return False
        child = self.own(element.value)
        # Chromium can hit the editable text node inside a contenteditable box.
        for _ in range(8):
            if self.equal(node, child):
                return True
            if not child or not editor_pid or self.checked_pid(child) != editor_pid:
                break
            if self.text(child, "AXRole") not in {"AXStaticText", "AXGroup", "AXGenericContainer", "AXParagraph"}:
                break
            child = self.attr(child, "AXParent")
        return False

    def press(self, node):
        if self.ax.AXUIElementPerformAction(node, self.key("AXPress")):
            raise RuntimeError("AXPress outcome is unknown")


@contextmanager
def session():
    with ExitStack() as stack:
        api = AXSession(stack)
        if not api.ax.AXIsProcessTrusted():
            raise AXReadError("permission")
        yield api
