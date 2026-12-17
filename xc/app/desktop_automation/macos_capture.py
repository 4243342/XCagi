"""Bounded, one-shot capture of the complete primary display on supported macOS."""

from __future__ import annotations

import importlib
import io
from concurrent.futures import Future
from typing import Any

from PIL import Image


def _capture_image(capture: Any, rect: Any, *, timeout: float = 5) -> Any:
    result: Future[Any] = Future()

    def completed(image: Any, error: Any) -> None:
        # A late native completion must not retain the image after a timed-out request.
        if result.set_running_or_notify_cancel():
            if error is not None or image is None:
                result.set_exception(OSError("ScreenCaptureKit capture failed"))
            else:
                result.set_result(image)

    capture(rect, completed)
    try:
        return result.result(timeout=timeout)
    except TimeoutError:
        result.cancel()
        raise


def primary_image() -> Image.Image | None:
    """Return None only when this OS or installation lacks the one-shot API."""
    try:
        kit = importlib.import_module("ScreenCaptureKit")
    except ImportError:
        return None
    manager = getattr(kit, "SCScreenshotManager", None)
    capture = getattr(manager, "captureImageInRect_completionHandler_", None)
    if capture is None:
        return None

    quartz = importlib.import_module("Quartz")
    foundation = importlib.import_module("Foundation")
    rect = quartz.CGDisplayBounds(quartz.CGMainDisplayID())
    return _rgb(_capture_image(capture, rect), quartz, foundation)


def window_image(handle: int, pid: int) -> Image.Image:
    """Capture only the already focused on-screen window for local fingerprinting."""
    import ScreenCaptureKit as kit

    content = _capture_image(
        lambda _, done: kit.SCShareableContent.getShareableContentExcludingDesktopWindows_onScreenWindowsOnly_completionHandler_(
            True, True, done
        ), None,
    )
    window = next((w for w in content.windows() if w.windowID() == handle
                   and w.owningApplication().processID() == pid), None)
    if window is None:
        raise OSError("Focused window no longer visible")
    target = kit.SCContentFilter.alloc().initWithDesktopIndependentWindow_(window)
    config = kit.SCStreamConfiguration.alloc().init()
    config.setShowsCursor_(False)
    config.setIgnoreShadowsSingleWindow_(True)
    size = window.frame().size
    config.setWidth_(int(size.width))
    config.setHeight_(int(size.height))
    image = _capture_image(
        lambda source, done: kit.SCScreenshotManager.captureImageWithFilter_configuration_completionHandler_(
            source, config, done
        ), target,
    )
    return _rgb(image, importlib.import_module("Quartz"), importlib.import_module("Foundation"))


def _rgb(image, quartz, foundation):
    width, height = quartz.CGImageGetWidth(image), quartz.CGImageGetHeight(image)
    if not (1 <= width <= 32768 and 1 <= height <= 32768 and width * height <= 40_000_000):
        raise ValueError("invalid primary display capture size")
    data = foundation.NSMutableData.data()
    destination = quartz.CGImageDestinationCreateWithData(data, "public.png", 1, None)
    if destination is None:
        raise OSError("ScreenCaptureKit image encoder unavailable")
    quartz.CGImageDestinationAddImage(destination, image, None)
    if not quartz.CGImageDestinationFinalize(destination):
        raise OSError("ScreenCaptureKit image encoding failed")
    with Image.open(io.BytesIO(bytes(data))) as png:
        return png.convert("RGB")
