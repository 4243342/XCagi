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
