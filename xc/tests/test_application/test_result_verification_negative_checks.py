"""Negative subchecks remain authoritative when a verifier is unavailable."""

from dataclasses import replace

import pytest

from app.application.agent_orchestrator import result_verification as verification
from tests.fixtures.result_verification import _adapter, _passed, _receipt


@pytest.mark.parametrize(
    "statuses",
    [("failed",), ("unavailable", "failed"), ("failed", "unavailable"), ("passed", "failed")],
)
@pytest.mark.parametrize("semantics", ["control", "factual"])
def test_unavailable_verifier_preserves_negative_checks(monkeypatch, statuses, semantics):
    evidence = {
        "status": "inconclusive",
        "code": "result_verifier_unavailable",
        "checks": [
            {**_passed()["checks"][0], "check_id": str(index), "status": status}
            for index, status in enumerate(statuses)
        ],
    }
    _adapter(monkeypatch, lambda **_: evidence)
    run, step, call, context = _receipt(read_only=True, result_semantics=semantics)
    report = verification.verify_step_result(run=run, step=step, call=call, context=context)
    assert not report["accepted"]
    assert report["status"] == "inconclusive"
    assert report["code"] == evidence["code"]
    assert report["checks"] == evidence["checks"]


def test_only_latest_attempt_can_verify_each_active_step(monkeypatch):
    _adapter(monkeypatch, lambda **_: _passed())
    run, step, call, context = _receipt()
    verification.verify_step_result(run=run, step=step, call=call, context=context)
    run.steps.append(replace(step, step_id="next", status="pending"))
    run.tool_calls.append(replace(call, call_id="unbound"))
    assert verification.verification_blocked(run)
    report = verification.summarize_verification(run)
    assert report["steps"][0]["code"] == "verification_binding_changed"
    run.tool_calls.reverse()
    assert not verification.verification_blocked(run)
    assert verification.summarize_verification(run)["accepted"]
