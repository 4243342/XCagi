"""Runtime-truth ledger: record job runs, surface stalled jobs, expose via API."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest


@pytest.fixture
def db_ready():
    import modstore_server.models  # noqa: F401  (registers JobRun on Base.metadata)
    from modstore_server.db.db_base import init_db

    init_db()
    yield


def _job(prefix: str) -> str:
    return f"pytest_{prefix}_{uuid.uuid4().hex[:12]}"


def _find(status: dict, job_id: str) -> dict | None:
    return next((j for j in status["jobs"] if j["job_id"] == job_id), None)


def test_record_and_read_roundtrip(db_ready):
    from modstore_server.scheduler_runtime import get_runtime_status, record_job_run

    job_id = _job("roundtrip")
    now = datetime.now(timezone.utc)
    record_job_run(
        job_id=job_id,
        status="success",
        started_at=now,
        finished_at=now,
        duration_ms=12.5,
    )

    entry = _find(get_runtime_status(), job_id)
    assert entry is not None
    assert entry["state"] == "healthy"
    assert entry["last_status"] == "success"
    assert entry["last_success_at"] is not None
    assert entry["runs_counted"] == 1


@pytest.mark.parametrize("scan_limit, noisy_runs", [(2, 3), (5000, 5001)])
def test_runtime_window_keeps_low_frequency_jobs(db_ready, scan_limit, noisy_runs):
    from modstore_server.db.scheduler_ops import JobRun
    from modstore_server.models import get_session_factory
    from modstore_server.scheduler_runtime import get_runtime_status

    daily, stale, noisy = (_job(name) for name in ("daily", "stale", "noisy"))
    now = datetime.now(timezone.utc)
    with get_session_factory()() as session:
        session.add_all(
            [
                JobRun(job_id=daily, status="success", started_at=now - timedelta(minutes=30)),
                JobRun(job_id=stale, status="success", started_at=now - timedelta(days=2)),
            ]
            + [JobRun(job_id=noisy, status="success", started_at=now) for _ in range(noisy_runs)]
        )
        session.commit()

    status = get_runtime_status(scan_limit=scan_limit)
    assert _find(status, daily)["state"] == "healthy"
    assert _find(status, stale)["state"] == "stale"
    assert _find(status, noisy)["runs_counted"] == scan_limit


@pytest.mark.parametrize("latest_status, state", [("skipped", "healthy"), ("failed", "failing")])
def test_runtime_window_keeps_last_success(db_ready, latest_status, state):
    from modstore_server.scheduler_runtime import get_runtime_status, record_job_run

    job_id = _job("last_success")
    now = datetime.now(timezone.utc)
    record_job_run(job_id=job_id, status="success", started_at=now)
    for _ in range(3):
        record_job_run(job_id=job_id, status=latest_status, started_at=now)

    entry = _find(get_runtime_status(scan_limit=2), job_id)
    assert entry["state"] == state
    assert entry["last_success_at"] is not None
    assert entry["runs_counted"] == 3  # bounded history plus the older successful run


def test_runtime_read_does_not_window_rank_the_ledger(db_ready):
    from sqlalchemy import event

    from modstore_server.db.scheduler_ops import JobRun
    from modstore_server.models import get_session_factory
    from modstore_server.scheduler_runtime import get_runtime_status

    daily = _job("daily")
    now = datetime.now(timezone.utc)
    with get_session_factory()() as session:
        session.add(JobRun(job_id=daily, status="success", started_at=now - timedelta(minutes=5)))
        session.add_all(
            JobRun(
                job_id=_job("noisy"), status="failed", started_at=now, error="api_key=must-not-leak"
            )
            for _ in range(12)
        )
        for _ in range(240):
            session.add(JobRun(job_id=_job("bulk"), status="success", started_at=now))
        session.commit()
        engine = session.get_bind()

    statements: list[str] = []

    def capture(_conn, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", capture)
    try:
        status = get_runtime_status(scan_limit=5000)
        cold = "\n".join(statements).lower()
        statements.clear()
        again = get_runtime_status(scan_limit=5000)
        warm = "\n".join(statements).lower()
    finally:
        event.remove(engine, "before_cursor_execute", capture)

    for blob in (cold, warm):
        assert "row_number" not in blob
        assert " over " not in blob and " over(" not in blob
        assert "partition by" not in blob
    assert "scheduler_job_runs.error" not in warm
    assert _find(status, daily)["state"] == "healthy"
    assert _find(again, daily)["state"] == "healthy"
    assert "must-not-leak" not in json.dumps(status)


def test_track_job_run_failure_reraises_and_records(db_ready):
    from modstore_server.scheduler_runtime import get_runtime_status, track_job_run

    job_id = _job("boom")
    with pytest.raises(ValueError, match="kaboom"):
        with track_job_run(job_id):
            raise ValueError("kaboom")

    entry = _find(get_runtime_status(), job_id)
    assert entry is not None
    assert entry["state"] == "failing"
    assert entry["last_status"] == "failed"
    assert entry["consecutive_failures"] == 1
    # never succeeded → no last_success
    assert entry["last_success_at"] is None


@pytest.mark.parametrize("stop", [asyncio.CancelledError, SystemExit, AssertionError])
def test_interrupted_job_preserves_last_success_and_recovers_on_next_run(db_ready, stop):
    from modstore_server.scheduler_runtime import get_runtime_status, track_job_run

    job_id = _job("interrupted")
    with track_job_run(job_id):
        pass
    before = _find(get_runtime_status(), job_id)

    interruption = stop("private task detail")
    with pytest.raises(stop) as caught:
        with track_job_run(job_id):
            raise interruption
    assert caught.value is interruption
    failed = _find(get_runtime_status(), job_id)
    assert failed["last_status"] == "failed"
    assert failed["last_success_at"] == before["last_success_at"]
    assert failed["last_error_code"] == "scheduler_run_interrupted"
    assert failed["consecutive_failures"] == 1
    assert failed["runs_counted"] == 2

    with track_job_run(job_id):
        pass
    recovered = _find(get_runtime_status(), job_id)
    assert recovered["state"] == "healthy"
    assert recovered["consecutive_failures"] == 0
    assert recovered["runs_counted"] == 3


def test_track_job_run_records_expected_policy_hold_as_deferred(db_ready):
    from modstore_server.scheduler_runtime import (
        DeferredJobRun,
        get_runtime_status,
        track_job_run,
    )

    job_id = _job("policy_hold")
    with track_job_run(job_id):
        raise DeferredJobRun("retort_clarification_pending")

    entry = _find(get_runtime_status(), job_id)
    assert entry is not None
    assert entry["state"] == "deferred"
    assert entry["last_status"] == "deferred"
    assert entry["consecutive_failures"] == 0


def test_employee_cron_failure_code_is_safe_for_public_runtime(db_ready):
    from modstore_server.scheduler_runtime import get_runtime_status, record_job_run

    job_id = f"employee_cron:{uuid.uuid4().hex[:12]}"
    record_job_run(
        job_id=job_id,
        status="failed",
        started_at=datetime.now(timezone.utc),
        error=(
            "RuntimeError('employee_cron_unsuccessful:handler_failed:quota "
            "provider_response=api_key=must-not-leak')"
        ),
    )

    entry = _find(get_runtime_status(), job_id)
    assert entry is not None
    assert entry["last_error_code"] == "employee_cron_unsuccessful:handler_failed:quota"
    assert "must-not-leak" not in json.dumps(entry, ensure_ascii=False)


@pytest.mark.parametrize(
    "error, code",
    [
        ("RuntimeError('api_key=must-not-leak')", "scheduler_exception:RuntimeError"),
        ("FileNotFoundError('/private/must-not-leak')", "scheduler_exception:FileNotFoundError"),
        (
            "TimeoutExpired(['git', 'token=must-not-leak'], 20)",
            "scheduler_exception:TimeoutExpired",
        ),
        ("HTTPError('https://user:must-not-leak@host')", "scheduler_exception:HTTPError"),
        ("HTTPStatusError('must-not-leak')", "scheduler_exception:HTTPStatusError"),
        ("ConnectError('must-not-leak')", "scheduler_exception:ConnectError"),
        ("SSHException('key=must-not-leak')", "scheduler_exception:SSHException"),
        ("JSONDecodeError('must-not-leak', 'doc', 0)", "scheduler_exception:JSONDecodeError"),
        ("ValidationError('must-not-leak')", "scheduler_exception:ValidationError"),
        ("must-not-leak('secret')", None),
        ("message RuntimeError('must-not-leak')", None),
        ("execution_timeout", "execution_timeout"),
        ("CustomError('safe_code')", None),
    ],
)
def test_non_employee_failure_exposes_only_reviewed_exception_type(db_ready, error, code):
    from modstore_server.scheduler_runtime import get_runtime_status, record_job_run

    job_id = _job("maintenance_failure")
    record_job_run(
        job_id=job_id, status="failed", started_at=datetime.now(timezone.utc), error=error
    )
    entry = _find(get_runtime_status(), job_id)
    assert entry["state"] == "failing"
    assert entry["last_error_code"] == code
    assert "must-not-leak" not in json.dumps(entry)


def test_public_exception_type_keeps_recoverable_subclass_names():
    import subprocess

    from modstore_server.scheduler_runtime import public_exception_type

    assert public_exception_type(subprocess.TimeoutExpired(["git"], 1)) == "TimeoutExpired"
    assert public_exception_type(json.JSONDecodeError("m", "d", 0)) == "JSONDecodeError"
    assert public_exception_type(subprocess.CalledProcessError(1, ["git"])) == "CalledProcessError"


@pytest.mark.parametrize(
    "status",
    [
        "skipped_active_lease",
        "skipped_cooldown",
        "completed",
        "completed_merged",
        "completed_held_for_remediation",
        "success",
    ],
)
def test_daily_self_maintenance_keeps_skip_and_completed_as_success(status):
    from modstore_server.maintenance_loop.schedule import (
        raise_if_self_maintenance_scheduler_failed,
    )

    result = {"status": status, "error": "api_key=must-not-leak"}
    assert raise_if_self_maintenance_scheduler_failed(result) is result


@pytest.mark.parametrize(
    "status",
    ["failed", "blocked", "kb_schema_failed", "waiting_reconciliation", "", "secret_token"],
)
def test_daily_self_maintenance_soft_failure_raises_without_raw_error(status):
    from modstore_server.maintenance_loop.schedule import (
        raise_if_self_maintenance_scheduler_failed,
    )

    with pytest.raises(RuntimeError, match=r"^self_maintenance_loop_daily_failed:") as caught:
        raise_if_self_maintenance_scheduler_failed(
            {"status": status, "error": "TimeoutExpired(['token=must-not-leak'], 5)"}
        )
    message = str(caught.value)
    assert "must-not-leak" not in message
    if status in {"failed", "blocked", "kb_schema_failed", "waiting_reconciliation"}:
        assert message.startswith(f"self_maintenance_loop_daily_failed:{status}:")
        assert "scheduler_exception:TimeoutExpired" in message
    else:
        assert message.startswith("self_maintenance_loop_daily_failed:invalid_status:")


def test_daily_self_maintenance_soft_failure_is_a_runtime_failure(db_ready):
    from modstore_server.maintenance_loop.schedule import (
        raise_if_self_maintenance_scheduler_failed,
    )
    from modstore_server.models import get_session_factory
    from modstore_server.scheduler_runtime import (
        _rebuild_job_health,
        get_runtime_status,
        record_job_run,
        track_job_run,
    )

    job_id = "self_maintenance_loop_daily"
    record_job_run(job_id=job_id, status="success", started_at=datetime.now(timezone.utc))
    with pytest.raises(RuntimeError):
        with track_job_run(job_id):
            raise_if_self_maintenance_scheduler_failed(
                {"status": "failed", "error": "ConnectError('api_key=must-not-leak')"}
            )

    entry = _find(get_runtime_status(), job_id)
    assert entry is not None
    assert entry["state"] == "failing"
    assert entry["last_status"] == "failed"
    assert entry["consecutive_failures"] == 1
    expected = "self_maintenance_loop_daily_failed:failed:scheduler_exception:ConnectError"
    assert entry["last_error_code"] == expected
    assert "must-not-leak" not in json.dumps(entry)

    with get_session_factory()() as session:
        _rebuild_job_health(session)
        session.commit()
    rebuilt = _find(get_runtime_status(), job_id)
    assert rebuilt["last_error_code"] == expected
    assert rebuilt["last_status"] == "failed"
    assert rebuilt["consecutive_failures"] == 1


@pytest.mark.parametrize(
    "status, cause, expected",
    [
        ("blocked", "secret_token", "blocked:unclassified"),
        ("kb_schema_failed", "secret_token", "kb_schema_failed:unclassified"),
        ("waiting_reconciliation", None, "waiting_reconciliation:unclassified"),
        ("secret_token", "secret_token", "invalid_status:unclassified"),
    ],
)
def test_daily_maintenance_failure_receipt_is_fixed_vocabulary(status, cause, expected):
    from modstore_server.maintenance_loop.schedule import (
        raise_if_self_maintenance_scheduler_failed,
    )
    from modstore_server.scheduler_runtime import public_error_code

    with pytest.raises(RuntimeError) as caught:
        raise_if_self_maintenance_scheduler_failed({"status": status, "error": cause})
    assert public_error_code("self_maintenance_loop_daily", repr(caught.value)) == (
        f"self_maintenance_loop_daily_failed:{expected}"
    )
    assert "secret_token" not in repr(caught.value)
    assert public_error_code("other_job", repr(caught.value)) == "scheduler_exception:RuntimeError"


@pytest.mark.parametrize(
    "error",
    [
        "RuntimeError('api_key=must-not-leak')",
        "RuntimeError('self_maintenance_loop_daily_failed:failed:secret_token')",
        "RuntimeError('self_maintenance_loop_daily_failed:secret_token:unclassified')",
        "RuntimeError('self_maintenance_loop_daily_failed:failed:unclassified extra')",
    ],
)
def test_daily_maintenance_unrecognized_legacy_error_is_not_exposed(error):
    from modstore_server.scheduler_runtime import public_error_code

    assert (
        public_error_code("self_maintenance_loop_daily", error)
        == "scheduler_exception:RuntimeError"
    )


def test_deferred_employee_cron_is_not_reported_as_failure(db_ready):
    from modstore_server.scheduler_runtime import get_runtime_status, record_job_run

    job_id = f"employee_cron_registered:{uuid.uuid4().hex[:12]}"
    record_job_run(
        job_id=job_id,
        status="deferred",
        started_at=datetime.now(timezone.utc),
        error="employee_cron_policy_deferred:approval_required_high_risk",
    )

    status = get_runtime_status()
    entry = _find(status, job_id)
    assert entry is not None
    assert entry["state"] == "deferred"
    assert entry["consecutive_failures"] == 0
    assert entry["last_error_code"] == "employee_cron_policy_deferred:approval_required_high_risk"
    assert status["summary"]["deferred"] >= 1


def test_workflow_scheduler_non_daily_job_uses_runtime_ledger(db_ready):
    from modstore_server.scheduler_runtime import get_runtime_status
    from modstore_server.workflow_scheduler import _run_tracked_scheduler_job

    job_id = _job("employee_loop")
    result = _run_tracked_scheduler_job(job_id, lambda: {"ok": True})

    entry = _find(get_runtime_status(), job_id)
    assert result == {"ok": True}
    assert entry is not None
    assert entry["state"] == "healthy"
    assert entry["last_status"] == "success"


def test_customer_value_scheduler_requires_authoritative_source():
    from modstore_server.workflow_scheduler import _require_customer_value_source_ready

    ready = {"source_ready": True, "source_owner": "java_postgresql_internal_api"}
    assert _require_customer_value_source_ready(ready) is ready

    with pytest.raises(
        RuntimeError,
        match="customer_value_source_unready:java_postgresql_internal_api",
    ):
        _require_customer_value_source_ready(
            {
                "source_ready": False,
                "source_owner": "java_postgresql_internal_api",
            }
        )


def test_customer_value_unready_source_is_recorded_as_job_failure(db_ready):
    from modstore_server.scheduler_runtime import get_runtime_status
    from modstore_server.workflow_scheduler import _run_authoritative_customer_value_job

    with pytest.raises(
        RuntimeError,
        match="customer_value_source_unready:java_postgresql_internal_api",
    ):
        _run_authoritative_customer_value_job(
            lambda: {
                "source_ready": False,
                "source_owner": "java_postgresql_internal_api",
            }
        )

    entry = _find(get_runtime_status(), "customer_value_reconciler")
    assert entry is not None
    assert entry["state"] == "failing"
    assert entry["last_status"] == "failed"
    assert entry["consecutive_failures"] >= 1


def test_stale_when_last_success_too_old(db_ready):
    from modstore_server.scheduler_runtime import get_runtime_status, record_job_run

    job_id = _job("frozen")
    old = datetime.now(timezone.utc) - timedelta(days=2)
    record_job_run(job_id=job_id, status="success", started_at=old, finished_at=old)

    # The job DID run successfully — just not recently. Heartbeat-style liveness would
    # miss this; the ledger flags it as stale.
    entry = _find(get_runtime_status(stale_after_seconds=3600), job_id)
    assert entry is not None
    assert entry["state"] == "stale"
    assert entry["last_status"] == "success"
    assert entry["seconds_since_success"] > 3600


def test_recovery_clears_consecutive_failures(db_ready):
    from modstore_server.scheduler_runtime import get_runtime_status, record_job_run

    job_id = _job("recover")
    base = datetime.now(timezone.utc)
    record_job_run(job_id=job_id, status="failed", started_at=base, error="x")
    record_job_run(job_id=job_id, status="success", started_at=base + timedelta(seconds=1))

    entry = _find(get_runtime_status(), job_id)
    assert entry is not None
    assert entry["state"] == "healthy"
    assert entry["consecutive_failures"] == 0
    assert entry["runs_counted"] == 2


def test_skip_is_not_a_failure(db_ready):
    from modstore_server.scheduler_runtime import (
        get_runtime_status,
        record_job_run,
        record_skip,
    )

    job_id = _job("skip")
    now = datetime.now(timezone.utc)
    record_job_run(job_id=job_id, status="success", started_at=now, finished_at=now)
    record_skip(job_id, reason="daily_pipeline_lock_busy")

    entry = _find(get_runtime_status(), job_id)
    assert entry is not None
    # A skip after a healthy success must not flip the job to failing.
    assert entry["state"] == "healthy"
    assert entry["last_status"] == "skipped"
    assert entry["consecutive_failures"] == 0


def test_runtime_status_endpoint(client):
    resp = client.get("/api/scheduler/runtime")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert isinstance(body["ok"], bool)
    assert body["status"] == ("healthy" if body["ok"] else "degraded")
    assert isinstance(body["jobs"], list)
    assert {"total", "healthy", "failing", "stale"} <= set(body["summary"])
    assert "stale_after_seconds" in body
    duty = body["employee_duty"]
    assert set(duty) == {
        "registration_observable",
        "registered_cron_count",
        "registration_failing_count",
        "retired_registration_count",
        "retirement_conflict_count",
        "approval_required_count",
        "observed_cron_count",
        "last_success_count",
        "deferred_count",
        "failing_count",
        "failure_code_counts",
        "never_run_count",
        "approval_required_observed_execution_count",
        "policy_held_observed_failure_count",
        "policy_held_observed_stale_count",
        "unregistered_observed_count",
    }
    assert isinstance(duty["registration_observable"], bool)
    assert isinstance(duty["failure_code_counts"], dict)
    assert all(
        isinstance(duty[name], int)
        for name in set(duty) - {"registration_observable", "failure_code_counts"}
    )
    assert {
        "registered_employee_ids",
        "retired_employee_ids",
        "retirement_conflict_employee_ids",
        "registration_failing_employee_ids",
        "approval_required_employee_ids",
        "observed_employee_ids",
        "successful_employee_ids",
        "deferred_employee_ids",
        "failing_employee_ids",
        "stale_employee_ids",
        "never_run_employee_ids",
        "unregistered_observed_employee_ids",
    } == set(body["employee_duty_details"])


def test_runtime_status_aggregates_registered_employee_duty(monkeypatch):
    import modstore_server.api.scheduler_runtime_api as runtime_api

    monkeypatch.setattr(
        "modstore_server.storage_pressure_self_heal.get_storage_pressure_status",
        lambda **_kwargs: {"ok": True, "latest": {"status": "healthy_no_action"}},
    )

    monkeypatch.setattr(
        runtime_api,
        "get_runtime_status",
        lambda **_kwargs: {
            "ok": True,
            "jobs": [
                {
                    "job_id": "employee_cron_registered:one",
                    "last_status": "success",
                },
                {
                    "job_id": "employee_cron_registered:two",
                    "last_status": "success",
                },
                {
                    "job_id": "employee_cron_registered:never-ran",
                    "last_status": "success",
                },
                {
                    "job_id": "employee_cron_registered:registration-failed",
                    "last_status": "failed",
                    "state": "failing",
                },
                {
                    "job_id": "employee_cron_registered:approval-required",
                    "last_status": "deferred",
                    "state": "deferred",
                },
                {
                    "job_id": "employee_cron:one",
                    "last_status": "success",
                    "state": "healthy",
                },
                {
                    "job_id": "employee_cron:two",
                    "last_status": "failed",
                    "last_error_code": "employee_cron_unsuccessful:handler_failed:quota",
                    "state": "failing",
                },
                {
                    "job_id": "employee_cron:approval-required",
                    "last_status": "failed",
                    "state": "failing",
                },
                {
                    "job_id": "employee_cron:old-unregistered",
                    "last_status": "success",
                    "state": "healthy",
                },
            ],
            "summary": {
                "total": 8,
                "healthy": 2,
                "failing": 3,
                "stale": 0,
                "deferred": 1,
            },
        },
    )

    body = runtime_api.scheduler_runtime()

    assert body["employee_duty"] == {
        "registration_observable": True,
        "registered_cron_count": 3,
        "registration_failing_count": 1,
        "retired_registration_count": 0,
        "retirement_conflict_count": 0,
        "approval_required_count": 1,
        "observed_cron_count": 2,
        "last_success_count": 1,
        "deferred_count": 0,
        "failing_count": 1,
        "failure_code_counts": {"employee_cron_unsuccessful:handler_failed:quota": 1},
        "never_run_count": 1,
        "approval_required_observed_execution_count": 1,
        "policy_held_observed_failure_count": 1,
        "policy_held_observed_stale_count": 0,
        "unregistered_observed_count": 1,
    }
    assert body["summary"] == {
        "total": 8,
        "healthy": 2,
        "failing": 3,
        "stale": 0,
        "deferred": 1,
        "policy_held_failures": 1,
        "policy_held_stale": 0,
        "actionable_failing": 2,
        "actionable_stale": 0,
        "actionable_never_run": 1,
    }
    assert body["ok"] is False
    assert body["status"] == "degraded"
    assert body["employee_duty_details"] == {
        "registered_employee_ids": ["never-ran", "one", "two"],
        "retired_employee_ids": [],
        "retirement_conflict_employee_ids": [],
        "registration_failing_employee_ids": ["registration-failed"],
        "approval_required_employee_ids": ["approval-required"],
        "observed_employee_ids": ["one", "two"],
        "successful_employee_ids": ["one"],
        "deferred_employee_ids": [],
        "failing_employee_ids": ["two"],
        "stale_employee_ids": [],
        "never_run_employee_ids": ["never-ran"],
        "unregistered_observed_employee_ids": ["old-unregistered"],
    }
    assert body["storage_pressure"]["latest"]["status"] == "healthy_no_action"


def test_runtime_status_excludes_policy_held_stale_execution(monkeypatch):
    import modstore_server.api.scheduler_runtime_api as runtime_api

    monkeypatch.setattr(
        "modstore_server.storage_pressure_self_heal.get_storage_pressure_status",
        lambda **_kwargs: {"ok": True, "latest": {"status": "healthy_no_action"}},
    )
    monkeypatch.setattr(
        runtime_api,
        "get_runtime_status",
        lambda **_kwargs: {
            "ok": True,
            "jobs": [
                {
                    "job_id": "employee_cron_registered:approval-required",
                    "last_status": "deferred",
                    "state": "deferred",
                },
                {
                    "job_id": "employee_cron:approval-required",
                    "last_status": "success",
                    "state": "stale",
                },
                {
                    "job_id": "customer_value_reconciler",
                    "last_status": "success",
                    "state": "stale",
                },
            ],
            "summary": {
                "total": 3,
                "healthy": 0,
                "failing": 0,
                "stale": 2,
                "deferred": 1,
            },
        },
    )

    body = runtime_api.scheduler_runtime()

    assert body["summary"] == {
        "total": 3,
        "healthy": 0,
        "failing": 0,
        "stale": 2,
        "deferred": 1,
        "policy_held_failures": 0,
        "policy_held_stale": 1,
        "actionable_failing": 0,
        "actionable_stale": 1,
        "actionable_never_run": 0,
    }
    assert body["employee_duty"]["policy_held_observed_stale_count"] == 1
    assert body["ok"] is False
    assert body["status"] == "degraded"


def test_runtime_status_policy_holds_do_not_degrade_health(monkeypatch):
    import modstore_server.api.scheduler_runtime_api as runtime_api

    monkeypatch.setattr(
        "modstore_server.storage_pressure_self_heal.get_storage_pressure_status",
        lambda **_kwargs: {"ok": True, "latest": {"status": "healthy_no_action"}},
    )
    monkeypatch.setattr(
        runtime_api,
        "get_runtime_status",
        lambda **_kwargs: {
            "ok": True,
            "jobs": [
                {
                    "job_id": "employee_cron_registered:approval-required",
                    "last_status": "deferred",
                    "state": "deferred",
                },
                {
                    "job_id": "employee_cron:approval-required",
                    "last_status": "failed",
                    "state": "failing",
                },
            ],
            "summary": {
                "total": 2,
                "healthy": 0,
                "failing": 1,
                "stale": 0,
                "deferred": 1,
            },
        },
    )

    body = runtime_api.scheduler_runtime()

    assert body["summary"]["actionable_failing"] == 0
    assert body["summary"]["policy_held_failures"] == 1
    assert body["ok"] is True
    assert body["status"] == "healthy"


@pytest.mark.parametrize("driver_field", ["sqlstate", "pgcode"])
def test_runtime_read_logs_only_reviewed_sqlstate_and_fixed_stage(
    monkeypatch, caplog, driver_field
):
    from sqlalchemy.exc import ProgrammingError

    from modstore_server import models, scheduler_runtime

    driver_error = Exception("secret details")
    setattr(driver_error, driver_field, "42501")

    def fail():
        raise ProgrammingError("SELECT secret_query", {"token": "private_parameters"}, driver_error)

    monkeypatch.setattr(models, "get_session_factory", fail)
    for value, expected in [
        ("42501", "42501"),
        ("FAKE1", "unknown"),
        ("42501\\nsecret", "unknown"),
    ]:
        caplog.clear()
        setattr(driver_error, driver_field, value)
        body = scheduler_runtime.get_runtime_status()
        assert body["summary"] == {"error": "runtime_status_unavailable"}
        assert "sqlstate" not in str(body)
        assert f"stage=open_session sqlstate={expected}" in caplog.text
        assert not any(value in caplog.text for value in ("secret", "private_parameters", "FAKE1"))
