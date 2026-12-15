import json
from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from modstore_server import models
from modstore_server import xiaoc_operations as ops
from modstore_server.db.scheduler_ops import JobHealth, JobRun
from modstore_server.maintenance_loop import schedule, store


def test_joined_evidence_and_redaction(monkeypatch):
    engine = create_engine("sqlite://")
    for table in (JobHealth.__table__, JobRun.__table__):
        table.create(engine)
    factory = sessionmaker(engine)
    monkeypatch.setattr(models, "get_session_factory", lambda: factory)
    monkeypatch.setattr(
        store,
        "_load_loop_memory",
        lambda: {
            "pending_execution": {
                "step": "code",
                "request_id": "private_id",
                "run_id": "private_run",
            }
        },
    )
    now = datetime(2026, 1, 2)
    started = now - timedelta(minutes=4)
    with factory.begin() as db:
        db.add(
            JobHealth(
                job_id=ops.MAINTENANCE,
                last_run_id=12,
                last_started_at=started,
                last_status="failed",
                consecutive_failures=3,
                last_error_code="self_maintenance_loop_daily_failed:waiting_reconciliation:unclassified",
            )
        )
        db.add(
            JobRun(
                id=12,
                job_id=ops.STORAGE,
                started_at=started,
                finished_at=now,
                status="failed",
                error="private_error",
            )
        )
    assert ops._scheduler(now) == {}
    with factory.begin() as db:
        db.get(JobRun, 12).job_id = ops.MAINTENANCE
    data = ops._scheduler(now)
    assert data[ops.MAINTENANCE]["checkpoint"] == "awaiting_original_receipt"
    assert "private" not in json.dumps(data)
    assert ops._scheduler(now + timedelta(days=2)) == {}
    assert ops._scheduler(started) == {}
    with factory.begin() as db:
        db.get(JobRun, 12).status = "success"
    assert ops._scheduler(now) == {}


@pytest.mark.parametrize(
    "cause,expected",
    [
        ("pending_execution_task_unavailable", "pending_execution_task_unavailable"),
        ("not_for_public_use", "unclassified"),
    ],
)
def test_missing_receipt_is_still_a_failure(cause, expected):
    with pytest.raises(RuntimeError, match="waiting_reconciliation:" + expected + "$"):
        schedule.raise_if_self_maintenance_scheduler_failed(
            {"status": "waiting_reconciliation", "reconciliation_reason": cause}
        )


def test_colocated_ledger_requires_fresh_matching_aggregates():
    from datetime import UTC

    now = datetime.now(UTC)
    data = {
        "version": 1,
        "source_sha": "c" * 40,
        "observed_at": now.isoformat(),
        "counts": {
            "pending": 7,
            "failed": 0,
            "conflicts": 0,
            "unknown": 2,
            "blocked": 4,
            "body": "private",
        },
    }
    current = ops._project_fhd(data, "c" * 40, now)
    assert set(current) == {ops.QUEUE, ops.SYNC}
    assert "private" not in json.dumps(current)
    assert not ops._project_fhd(data, "a" * 40, now)
    assert not ops._project_fhd(data, "c" * 40, now + timedelta(minutes=11))
    assert not ops._project_fhd(data, "c" * 40, now - timedelta(seconds=1))
    data["counts"]["unknown"] = True
    assert not ops._project_fhd(data, "c" * 40, now)
