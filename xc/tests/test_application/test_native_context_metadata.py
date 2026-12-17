"""Malformed persisted context facts remain unknown without aborting projection."""

import json

import pytest

from app.domain.task_lifecycle.native_context import (
    frozen_context_fields,
    request_context_capacity,
)


@pytest.mark.parametrize("native", [None, [], [1], "legacy", 42, True])
def test_non_mapping_native_context_config_is_unknown(native):
    facts = frozen_context_fields(
        "a" * 64, 5000, {"generation": 1, "_native_context_config": native}, {"input": "text"}
    )
    assert facts == {
        "_context_window": 5000,
        "_context_compact_at": None,
        "_context_input_kind": "text",
    }


@pytest.mark.parametrize(
    ("generation", "window", "expected"),
    [
        (1, 5000, 4000), (True, 5000, None), (1.0, 5000, None),
        (1, 5000.0, None), (2, 5000, None), (1, 6000, None),
    ],
)
def test_native_context_binding_requires_integer_facts(generation, window, expected):
    metadata = {"generation": 1, "_native_context_config": {
        "route_identity": "a" * 64, "generation": generation,
        "window": window, "compact_at": 4000,
    }}
    facts = frozen_context_fields("a" * 64, 5000, metadata, {"input": "text"})
    assert facts["_context_compact_at"] == expected


@pytest.mark.parametrize(
    ("kind", "verified", "expected"),
    [
        ([], True, None), ({}, True, None), (None, True, None),
        ("unknown", True, None), ("responses", False, 12),
        ("litellm", True, 12), ("market", True, 12), ("market", False, None),
    ],
)
def test_context_projection_rejects_unknown_gateway_shape(kind, verified, expected):
    row = {
        "state": "completed", "model_identity_verified": True, "attempt": 1,
        "gateway_kind": kind, "gateway_attempts_verified": verified,
        "route_identity": "a" * 64, "_context_window": 5000,
        "_context_input_kind": "text",
        "_context_input_receipt": {
            "basis": "responses.usage.input_tokens", "count": 12, "observed_at": 2,
        },
        "usage": {"prompt_tokens": 12, "completion_tokens": 1, "total_tokens": 13},
    }
    result = request_context_capacity("original", row)
    assert result["recent_input"] == expected
    assert result["status"] == ("observed" if expected is not None else "unknown")
    assert result["recent_input_ratio"] == (0.0024 if expected is not None else None)
    assert result["current_remaining"] is None
    assert result["window_capacity"] == 5000


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ([], "mixed_or_unknown"),
        ({}, "mixed_or_unknown"),
        (["input_text"], "mixed_or_unknown"),
        ({"type": "input_text"}, "mixed_or_unknown"),
        (None, "mixed_or_unknown"),
        (True, "mixed_or_unknown"),
        (1, "mixed_or_unknown"),
        ("input_image", "mixed_or_unknown"),
        ("input_text", "text"),
        ("output_text", "text"),
    ],
)
def test_context_input_part_type_is_classified_without_raising(kind, expected):
    body = {"input": [{"content": [
        {"type": "input_text", "text": "first"},
        {"type": kind, "text": "second"},
    ]}]}
    facts = frozen_context_fields("a" * 64, 5000, {}, body)
    assert facts["_context_input_kind"] == expected
    assert facts["_context_window"] == 5000
    assert facts["_context_compact_at"] is None



@pytest.mark.parametrize("attempt", [None, False, True, 0, -1, 1.0, "1", [], {}, 1, 2, 3])
@pytest.mark.parametrize(
    ("kind", "verified"), [("responses", False), ("market", True), ("litellm", True)]
)
def test_context_observation_requires_original_positive_attempt(attempt, kind, verified):
    from copy import deepcopy

    row = {
        "state": "completed",
        "model_identity_verified": True,
        "gateway_kind": kind,
        "gateway_attempts_verified": verified,
        "route_identity": "a" * 64,
        "_context_window": 5000,
        "_context_input_kind": "text",
        "_context_input_receipt": {
            "basis": "responses.usage.input_tokens",
            "count": 12,
            "observed_at": 2,
        },
        "usage": {"prompt_tokens": 12, "completion_tokens": 1, "total_tokens": 13},
    }
    if attempt is not None:
        row["attempt"] = attempt
    original = deepcopy(row)
    valid = type(attempt) is int and attempt > 0
    result = request_context_capacity("original", row)
    assert row == original
    assert result["request_id"] == "original"
    assert result["window_capacity"] == 5000
    assert result["current_remaining"] is None
    assert result["attempt"] == (attempt if valid else None)
    assert result["status"] == ("observed" if valid else "unknown")
    assert result["recent_input"] == (12 if valid else None)
    assert result["recent_input_ratio"] == (0.0024 if valid else None)
    assert result["observed_at"] == (2 if valid else None)
    assert result["usage_basis"] == ("responses.usage.input_tokens" if valid else None)


@pytest.mark.parametrize(
    ("request_id", "valid"),
    [("", False), (" ", False), ("\t\n", False), ("\u3000", False),
     ("original", True), ("model_" + "a" * 32, True), ("legacy-请求", True)],
)
@pytest.mark.parametrize(
    ("kind", "verified"), [("responses", False), ("market", True), ("litellm", True)]
)
def test_context_observation_requires_nonblank_original_request_id(request_id, valid, kind, verified):
    row = {
        "state": "completed", "model_identity_verified": True, "attempt": 1,
        "gateway_kind": kind, "gateway_attempts_verified": verified,
        "route_identity": "a" * 64, "_context_window": 5000,
        "_context_compact_at": 4000, "_context_input_kind": "text",
        "_context_input_receipt": {
            "basis": "responses.usage.input_tokens", "count": 12, "observed_at": 2,
        },
        "usage": {"prompt_tokens": 12, "completion_tokens": 1, "total_tokens": 13},
    }
    # Model the real persisted model_requests mapping, including malformed keys.
    raw = json.dumps({request_id: row}, ensure_ascii=False, sort_keys=True)
    stored = json.loads(raw)
    key, request = next(iter(stored.items()))
    result = request_context_capacity(key, request)
    assert json.dumps(stored, ensure_ascii=False, sort_keys=True) == raw
    assert result["request_id"] == key
    assert result["window_capacity"] == 5000
    assert result["route_identity"] == "a" * 64
    assert result["auto_compact_at"] == 4000
    assert result["attempt"] == 1
    assert result["current_remaining"] is None
    assert result["status"] == ("observed" if valid else "unknown")
    assert result["recent_input"] == (12 if valid else None)
    assert result["recent_input_ratio"] == (0.0024 if valid else None)
    assert result["usage_basis"] == ("responses.usage.input_tokens" if valid else None)
    assert result["observed_at"] == (2 if valid else None)
