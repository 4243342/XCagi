"""A read receipt cannot settle an interrupted parent run."""

import pytest

from app.domain.task_lifecycle.agent_runtime_results import (
    base_runtime_result,
    classify_runtime_result,
)


@pytest.mark.parametrize(
    ("parent", "code"),
    [
        ("cancelled", ""),
        ("paused", ""),
        ("interrupted", ""),
        ("running", ""),
        ("failed", "xiaox_runtime_failed"),
        ("failed", "runtime_event_conflict"),
    ],
)
def test_unsettled_read_preserves_parent_exit(parent, code):
    result = base_runtime_result("run")
    result["error_code"] = code
    rows = [
        {
            "read_only": True,
            "state": "unknown",
            "receipt": {"status": "unknown", "success": False},
        }
    ]
    assert classify_runtime_result(result, rows, {}, "auto", parent) == "blocked"
    assert result["error_code"] == code
    assert result["reconciliation_required"] is True
    assert result["retryable"] is False
    assert result["business_receipts"] == rows


@pytest.mark.parametrize(
    "conflict",
    [
        {"run_id": "other-run"},
        {"task_id": "other-task"},
        {"execution": {"committed": True}},
        {"execution": {"status": "running"}},
        {"execution": {"pending_approval": True}},
        {"execution": {"outcome": "succeeded"}},
        {"execution": {"ok": True}},
        {"requires_reconciliation": True},
        {"result": {"reconciliation_required": True}},
    ],
)
def test_conflicting_read_does_not_offer_requery(conflict):
    result = base_runtime_result("run")
    row = {
        "read_only": True,
        "state": "unknown",
        "child_run_id": "child",
        "child_task_id": "task",
        "receipt": {
            "run_id": "child",
            "task_id": "task",
            "status": "unknown",
            "success": False,
            **conflict,
        },
    }
    assert classify_runtime_result(result, [row], {}, "auto", "failed") == "blocked"
    assert result["reconciliation_required"] is True
    assert "重新查询" not in result["output"]


def test_matching_failed_read_can_still_offer_requery():
    result = base_runtime_result("run")
    row = {
        "read_only": True,
        "state": "timed_out",
        "child_run_id": "child",
        "child_task_id": "task",
        "receipt": {
            "run_id": "child",
            "task_id": "task",
            "status": "timed_out",
            "success": False,
            "execution": {"outcome": "not_executed", "committed": False},
        },
    }
    assert classify_runtime_result(result, [row], {}, "auto", "completed") == "failed"
    assert result["error_code"] == "business_read_failed"
    assert "重新查询" in result["output"]
