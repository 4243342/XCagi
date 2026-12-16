"""Read-only desktop grounding, never input or task authority.

UFO text filtering adapted from microsoft/UFO control_filter.py (MIT).
Agent S text-box center and coordinate scaling adapted from
simular-ai/Agent-S gui_agents/s3/agents/grounding.py (Apache-2.0).
See xc/third_party/gui-grounding/ for pinned sources and licenses.
"""

from __future__ import annotations

import hashlib
import math
import re
import unicodedata
from typing import Any

from app.utils.operational_errors import BOUNDARY_ERRORS


def validate_query(query: Any) -> str:
    if (
        not isinstance(query, str)
        or not 1 <= len(query.strip()) <= 128
        or len(query) > 128
        or any(ord(c) < 32 or ord(c) == 127 for c in query)
    ):
        raise ValueError("grounding_query requires 1–128 printable characters")
    return query.strip()


def normalized_text(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def normalized_ocr_text(value: str) -> str:
    """Normalize OCR spacing around Han characters, but preserve English word boundaries."""
    return re.sub(r"(?<=[\u3400-\u9fff]) +| +(?=[\u3400-\u9fff])", "", normalized_text(value))


def guard_pixel_grounding(grounding: dict, controls: dict, input_size: tuple[int, int]) -> dict:
    """Native disabled/unknown state must not be bypassed by a pixel-only candidate."""
    if grounding.get("status") != "candidate":
        return grounding
    source = grounding.get("source")
    rejected = {"source": source, "status": "unreliable"}
    point = grounding.get("candidate")
    if (
        controls.get("truncated") is not False
        or controls.get("input_size") != list(input_size)
        or grounding.get("coordinate_space") != "input"
        or not isinstance(point, dict)
    ):
        return {**rejected, "reason": "native_coordinate_space_unverified"}
    x, y = point.get("x"), point.get("y")
    if (
        type(x) is not int or type(y) is not int
        or not (0 <= x < input_size[0] and 0 <= y < input_size[1])
    ):
        return {**rejected, "reason": "invalid_candidate_point"}
    for control in controls["controls"]:
        bounds = control.get("bounds")
        if (
            not isinstance(bounds, (list, tuple)) or len(bounds) != 4
            or not all(type(v) is int for v in bounds)
        ):
            return {**rejected, "reason": "native_bounds_unverified"}
        left, top, right, bottom = bounds
        if left <= x < right and top <= y < bottom:
            if control.get("enabled") is False:
                return {**rejected, "status": "unavailable", "reason": "native_control_disabled"}
            if control.get("enabled") is not True:
                return {**rejected, "reason": "native_control_state_unknown"}
    return grounding


def native_candidates(controls: list[dict], query: str) -> list[dict]:
    """UFO keyword filter adapted to existing bounded observations."""
    target = normalized_text(validate_query(query))
    # Adapted from BasicControlFilter.plans_to_keywords / TextControlFilter.
    keywords = [
        word
        for word in target.replace("'", "").strip(".").split()
        if word.isalpha() or bool(re.fullmatch(r"[\u4e00-\u9fa5]+", word))
    ]
    exact, related = [], []
    for item in controls:
        # Disabled matches remain evidence; do not promote an OCR fallback.
        label = item.get("name")
        if not isinstance(label, str) or not label.strip():
            continue
        name = normalized_text(label)
        if target == name:
            exact.append(item)
        elif any(word in name or name in word for word in keywords):
            related.append(item)
    return exact or related


def native_grounding(controls: dict, query: str) -> dict | None:
    """Only one exact, enabled match in a complete tree is reliable evidence."""
    candidates = native_candidates(controls["controls"], query)
    target = normalized_text(validate_query(query))
    exact = [item for item in candidates if normalized_text(item["name"]) == target]
    if controls["truncated"] or len(exact) > 1:
        status = "ambiguous"
    elif len(exact) == 1:
        status = "candidate" if exact[0].get("enabled") is True else "unavailable"
    elif candidates:
        status = "no_reliable_match"
    else:
        return None
    return {
        "source": controls.get("source", "uia"),
        "status": status,
        "match_count": len(candidates),
        "candidates": candidates,
        "truncated": controls["truncated"],
    }


def query_digest(query: str) -> str:
    return hashlib.sha256(validate_query(query).encode("utf-8")).hexdigest()


def bind_text_target(query: str, observation: dict) -> dict | None:
    """Bind a unique actionable match without keeping screen text or images on disk."""
    grounding = observation.get("grounding") or {}
    if not observation.get("success") or grounding.get("status") != "candidate":
        return None
    source = grounding.get("source")
    binding = {"source": source, "query_sha256": query_digest(query)}
    if source in {"uia", "ax"}:
        candidates = grounding["candidates"]
        native = observation["native_controls"]
        if native["truncated"] or len(candidates) != 1:
            return None
        button = candidates[0]
        if (
            button["control_type"] == "Button"
            and button.get("enabled") is True
            and button.get("automation_id")
            and normalized_text(button["name"]) == normalized_text(query)
        ):
            return {
                **binding,
                "automation_id": button["automation_id"],
                "window_handle": native["window_handle"],
                "process_id": native["process_id"],
            }
    if source == "local_ocr" and grounding.get("coordinate_space") == "input":
        point = grounding["candidate"]
        x, y = point["x"], point["y"]
        if (
            type(x) is int
            and 0 <= x < observation["input_width"]
            and type(y) is int
            and 0 <= y < observation["input_height"]
        ):
            return {**binding, "x": x, "y": y}
    return None


def bind_visual_target(query: str, observation: dict) -> dict | None:
    """Bind only a local model point to its query and observed foreground, if available."""
    grounding = observation.get("grounding") or {}
    if (
        observation.get("success") is not True
        or grounding.get("source") != "local_ui_tars"
        or grounding.get("status") != "candidate"
        or grounding.get("coordinate_space") != "input"
    ):
        return None
    point = grounding.get("candidate") or {}
    x, y = point.get("x"), point.get("y")
    if not (
        type(x) is int and 0 <= x < observation["input_width"]
        and type(y) is int and 0 <= y < observation["input_height"]
    ):
        return None
    target = {"query_sha256": query_digest(query), "x": x, "y": y}
    native = observation.get("native_controls")
    if native is not None:
        if native.get("truncated") is not False or not all(
            native.get(key) for key in ("process_id", "window_handle")
        ):
            return None
        target.update(process_id=native["process_id"], window_handle=native["window_handle"])
    return target


def _finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def text_candidates(
    blocks: list[dict], query: str, *, image_size: tuple[int, int], input_size: tuple[int, int]
) -> list[dict]:
    """Agent S text-box center and resize, with strict confidence and bounds checks."""
    target = normalized_ocr_text(validate_query(query))
    width, height = image_size
    input_width, input_height = input_size
    if min(width, height, input_width, input_height) < 1:
        raise ValueError("invalid grounding coordinate space")
    matches = []
    for block in blocks:
        text = block.get("text")
        if not isinstance(text, str) or normalized_ocr_text(text) != target:
            continue
        score = block.get("confidence")
        values = [block.get(k) for k in ("left", "top", "width", "height")]
        candidate: dict[str, Any] = {"valid": False}
        if _finite(score) and 0.85 <= score <= 1 and all(_finite(v) for v in values):
            left, top, w, h = values
            if w > 0 and h > 0 and 0 <= left < left + w <= width and 0 <= top < top + h <= height:
                # Agent S generate_text_coords / resize_coordinates.
                # The valid image center is half-open; rounding at the far edge
                # must not turn an in-bounds pixel into an out-of-bounds input.
                x = min(input_width - 1, round((left + w / 2) * input_width / width))
                y = min(input_height - 1, round((top + h / 2) * input_height / height))
                if 0 <= x < input_width and 0 <= y < input_height:
                    candidate = {"valid": True, "x": x, "y": y, "confidence": score}
        # Even low-confidence duplicate text must prevent a unique suggestion.
        matches.append(candidate)
    return matches


def ground_text(image: Any, query: str, input_size: tuple[int, int]) -> dict:
    """Reuse existing local RapidOCR; do not send the screen to a new service."""
    from app.infrastructure.document_parsing.ocr import ocr_array_blocks, ocr_available

    if not ocr_available():
        return {"source": "local_ocr", "status": "unavailable"}
    import numpy as np

    frame = image.copy()
    frame.thumbnail((2400, 2400))
    blocks = ocr_array_blocks(np.array(frame.convert("RGB")))
    candidates = text_candidates(blocks, query, image_size=frame.size, input_size=input_size)
    if len(candidates) != 1:
        return {
            "source": "local_ocr",
            "status": "ambiguous" if candidates else "no_reliable_match",
            "match_count": len(candidates),
        }
    if not candidates[0]["valid"]:
        return {"source": "local_ocr", "status": "unreliable", "match_count": 1}
    point = candidates[0]
    return {
        "source": "local_ocr",
        "status": "candidate",
        "match_count": 1,
        "candidate": {"x": point["x"], "y": point["y"], "confidence": point["confidence"]},
        "coordinate_space": "input",
    }


def locate(controls, image, query, mode, input_size):
    if controls is not None and (native := native_grounding(controls, query)) is not None:
        return native
    try:
        match = ground_text(image, query, input_size)
    except BOUNDARY_ERRORS:
        match = {"source": "local_ocr", "status": "unavailable"}
    if mode == "visual" and match["status"] in ("no_reliable_match", "unavailable"):
        from app.desktop_automation.visual_grounding import ground_visual

        match = ground_visual(image, query, input_size)
    return guard_pixel_grounding(match, controls, input_size) if controls is not None else match
