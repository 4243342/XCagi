"""Pure validation, coordinate-space, and failure-payload helpers for computer_desktop."""

from __future__ import annotations

import math
from typing import Any

from PIL import ImageChops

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
    payload = {
        "success": False,
        "status": status,
        "code": code,
        "message": message,
        "executed": True if completed else None if uncertain else False,
        "may_have_executed": completed > 0 or uncertain,
        "steps_completed": completed,
        "verified": False,
    }
    if completed == 0 and not uncertain and status == "failed":
        payload["execution"] = {
            "outcome": "not_executed",
            "committed": False,
            "effect": "none",
        }
    return payload
