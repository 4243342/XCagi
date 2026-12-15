"""Negative subchecks remain authoritative when a verifier is unavailable."""

import pytest

from app.application.agent_orchestrator.result_verification import verify_step_result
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
    report = verify_step_result(run=run, step=step, call=call, context=context)
    assert not report["accepted"]
    assert report["status"] == "inconclusive"
    assert report["code"] == evidence["code"]
    assert report["checks"] == evidence["checks"]
