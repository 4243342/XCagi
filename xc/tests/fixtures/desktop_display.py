"""In-memory screen and recorded GUI actions shared by desktop input tests."""

from PIL import Image


class FakeGui:
    FAILSAFE = True
    KEYBOARD_KEYS = ["ctrl", "command", "a", "c", "v", "enter", "esc"]

    class FailSafeException(Exception):
        pass

    def __init__(self):
        self.image = Image.new("RGB", (32, 24), "white")
        self.input_size = (16, 12)
        self.calls = []
        self.error = None
        self.fail_capture = False

    def size(self):
        return self.input_size

    def screenshot(self):
        if self.fail_capture:
            raise OSError("private diagnostic must not leak")
        return self.image.copy()

    def _input(self, action, *args, **kwargs):
        self.calls.append((action, args, kwargs))
        self.image.putpixel((4, 6), (10, 20, 30))
        if self.error:
            raise self.error

    def click(self, *args, **kwargs):
        self._input("click", *args, **kwargs)

    def moveTo(self, *args, **kwargs):
        self._input("move", *args, **kwargs)

    def dragTo(self, *args, **kwargs):
        self._input("drag", *args, **kwargs)

    def scroll(self, *args, **kwargs):
        self._input("scroll", *args, **kwargs)

    def write(self, *args, **kwargs):
        self._input("write", *args, **kwargs)

    def press(self, *args, **kwargs):
        self._input("press", *args, **kwargs)

    def hotkey(self, *args, **kwargs):
        self._input("hotkey", *args, **kwargs)

    def keyUp(self, key, **kwargs):
        self.calls.append(("key_up", key, self.FAILSAFE))

    def mouseUp(self, **kwargs):
        self.calls.append(("mouse_up", kwargs, self.FAILSAFE))


class FakeClipboard:
    def __init__(self):
        self.text = "private original clipboard"
        self.copied = []
        self.formats = {13}
        self.reads = 0

    def paste(self):
        self.reads += 1
        return self.text

    def copy(self, value):
        self.text = value
        self.copied.append(value)
