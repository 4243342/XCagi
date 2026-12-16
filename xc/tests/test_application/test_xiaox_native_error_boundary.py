"""Malformed gateway capability details must not erase native failure facts."""

import copy
import json

import pytest

from app.application.agent_runtime.runtime_error_surface import apply_native_capability_rejection
from app.infrastructure.llm import response_completion
from app.infrastructure.xiaox.lifecycle import _native_error_facts

_TRANSPORT = {"native_error_kind": "xiaox_connection_failed", "native_http_status": 422}
_QUALIFICATION = {**_TRANSPORT, "native_error_code": "model_capability_unverified"}


def _message(required):
    return (
        "unexpected 422: "
        + json.dumps(
            {
                "detail": {
                    "code": "model_capability_unverified",
                    "required": required,
                    "message": "private-detail",
                }
            },
            separators=(",", ":"),
        )
        + " trailing transport"
    )


def _facts(message, status=422):
    return _native_error_facts(
        {
            "codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": status}},
            "message": message,
        }
    )


@pytest.mark.parametrize(
    ("required", "expected"),
    [
        (["schema", {}, "tools"], ["schema", "tools"]),
        ([[], "vision"], ["vision"]),
        ([{"private-key": ["private-value"]}, ["schema"], False, None], []),
        ([[["context"]], "context"], ["context"]),
        (["tools", "schema", "tools", "private-unknown"], ["schema", "tools"]),
        (["vision", "context", "schema", "tools"], ["context", "schema", "tools", "vision"]),
        ([1, False, None, "private-unknown"], []),
        ({"schema": True}, []),
        ("schema", []),
        ([], []),
    ],
)
def test_capability_details_preserve_native_error(required, expected):
    facts = _facts(_message(required))
    assert facts == {
        **_QUALIFICATION,
        **({"native_required_capabilities": expected} if expected else {}),
    }
    assert "private-" not in repr(facts)


@pytest.mark.parametrize(
    "message",
    [
        '{"detail":{"code":"model_capability_unverified","required":[NaN]}}',
        '{"detail":{"code":"model_capability_unverified","required":[],"required":["tools"]}}',
        '{"detail":{"code":"unknown","required":["schema"]}}',
        "private-prose",
        '{"detail":',
    ],
)
def test_invalid_envelope_keeps_transport_fact(message):
    assert _facts(message) == _TRANSPORT


def test_parser_recursion_keeps_transport_fact(monkeypatch):
    def fail(raw):
        raise RecursionError("private-detail")

    monkeypatch.setattr(response_completion, "strict_json_loads", fail)
    assert _facts(_message(["schema"])) == _TRANSPORT


def test_changed_host_does_not_blame_model_capabilities():
    facts = _facts('{"detail":{"code":"qualification_host_changed"}}')
    result = {"execution_state": "failed", "turn_id": "t",
              "trajectory": [{"event": "turn/completed", "turn_id": "t", **facts}]}
    assert apply_native_capability_rejection(result, pending_model=False)
    assert "程序版本" in result["error"] and result["execution_state"] == "blocked"


def test_non_422_never_parses_capabilities():
    assert _facts(_message([{}]), 503) == {
        "native_error_kind": "xiaox_connection_failed",
        "native_http_status": 503,
    }


@pytest.mark.parametrize("status", [422.0, "422", None, True, False, {}, [], 422.00001, 399, 600])
def test_unverified_http_status_cannot_establish_qualification(status):
    assert _facts(_message(["schema"]), status) == {
        "native_error_kind": "xiaox_connection_failed",
    }


@pytest.mark.parametrize(
    "code",
    ["model_call_budget_exhausted", "tool_call_budget_exhausted", "tool_loop_detected"],
)
def test_native_capability_rejection_preserves_host_budget_stop(code):
    result = {
        "execution_state": "failed",
        "turn_id": "t1",
        "error_code": code,
        "exit_status": code,
        "planning_stop_reason": code,
        "ok": False,
        "business_completed": False,
        "reply_completed": False,
        "runtime_completed": False,
        "trajectory": [
            {
                "event": "turn/completed",
                "status": "failed",
                "turn_id": "t1",
                "native_error_code": "model_capability_unverified",
                "native_required_capabilities": ["tools"],
            }
        ],
    }
    original = copy.deepcopy(result)
    assert not apply_native_capability_rejection(result, pending_model=False)
    assert result == original
