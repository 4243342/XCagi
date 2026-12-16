"""Pure outcome rules for verified and uncertain Computer Use effects."""

from __future__ import annotations

from typing import Any


def normalize_computer_effect(result: dict[str, Any]) -> dict[str, Any]:
    """Return a new receipt; uncertain input effects never permit blind replay."""
    result = dict(result)
    result["success"] = result.get("success") is True and result.get("verified") is True
    if result["success"]:
        result.pop("retryable", None)
    else:
        result["retryable"] = False
    if result.get("code") and not result.get("error_code"):
        result["error_code"] = result["code"]
    if result.get("success") is not True and (
        result.get("executed")
        or result.get("may_have_executed")
        or result.get("outcome_unknown")
        or result.get("steps_completed", 0)
        or result.get("status") == "outcome_unknown"
    ):
        result.update(outcome="unknown", reconciliation_required=True)
    return result


def desktop_readback_failure(result: dict, step_count: int) -> dict | None:
    """Only complete, acknowledged desktop input may proceed to independent readback."""
    if (
        result.get("status") == "needs_verification"
        and result.get("executed") is True
        and result.get("success") is False
        and result.get("verified") is False
        and type(result.get("steps_completed")) is int
        and result["steps_completed"] == step_count
    ):
        return None
    if result.get("success") or result.get("verified"):
        return {
            **result,
            "status": "outcome_unknown",
            "success": False,
            "verified": False,
            "verification": {},
            "artifacts": [],
        }
    return result


def navigation_assertion(steps):
    """A root URL permits proof of site navigation, never of a page action."""
    from app.domain.browser_policy import canonical_origin

    if not isinstance(steps, list) or len(steps) not in (3, 4) or not all(isinstance(s, dict) for s in steps):
        return None
    for step in [steps[0], *steps[2:-1]]:
        if step.get("action") != "press" or step.get("keys") not in (["cmd", "l"], ["command", "l"], ["⌘", "l"]):
            return None
    if steps[1].get("action") != "type" or steps[-1].get("action") != "press" or steps[-1].get("keys") not in (["enter"], ["return"]):
        return None
    try:
        origin = canonical_origin(steps[1].get("text"), configured=True)
    except ValueError:
        return None
    return {"kind": "document_origin", "expected": origin}


def visual_pixels_match(expected, observed, acceptance):
    import time

    pixels, values = expected.get("pixels"), observed.get("actual_pixels")
    return bool(
        isinstance(pixels, list)
        and pixels
        and isinstance(values, list)
        and len(values) == len(pixels)
        and type(observed.get("observed_at")) in {int, float}
        and acceptance["frozen_at"] <= observed["observed_at"] <= time.time() + 5
        and all(
            isinstance(value, list)
            and len(value) == 3
            and all(
                type(channel) is int
                and 0 <= channel <= 255
                and abs(channel - wanted) <= pixel.get("tolerance", 0)
                for channel, wanted in zip(value, pixel["rgb"])
            )
            for pixel, value in zip(pixels, values)
        )
    )
