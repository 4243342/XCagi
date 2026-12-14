"""Real CSV employee and original SQL occurrence/result-notice chain.

This exercises admitted canonical calendar occurrences, not a customer device or
wall-clock background scheduling SLA. No employee executor or verifier doubles.
"""

import csv
import io
import json
import os
import subprocess
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from app.application.agent_orchestrator import AgentOrchestrator
from app.application.agent_orchestrator.artifact_files import read_owned_run_file
from app.application.employee_runtime import scheduler
from app.application.employee_runtime import scheduler_canonical as cron
from app.application.employee_runtime.scheduler_failure_notice import reconcile_cron_failure_notices
from app.db.models.agent import AgentRunRecord, AgentTaskExecutionRecord
from app.db.models.mobile_notification import MobileNotificationOutbox
from tests.application.test_employee_cron_failure_notice import trusted_actor as trusted_actor
from tests.application.test_employee_runtime_scheduler import _reset_scheduler as _reset_scheduler
from tests.application.test_employee_runtime_scheduler import canonical_cron as canonical_cron
from tests.fixtures.task_admission import admission_sessions as admission_sessions


def test_two_original_calendar_occurrences_execute_real_csv_and_notify(
    canonical_cron, monkeypatch, tmp_path, record_testsuite_property
):
    _exercise_calendar(
        canonical_cron, monkeypatch, tmp_path, record_testsuite_property, monthly=True
    )


def test_daily_local_times_execute_real_csv_and_notify(
    canonical_cron, monkeypatch, tmp_path, record_testsuite_property
):
    _exercise_calendar(
        canonical_cron, monkeypatch, tmp_path, record_testsuite_property, monthly=False
    )


@pytest.mark.parametrize("admission_sessions", ["postgres"], indirect=True)
def test_locked_first_enrollment_does_not_delay_the_other_csv_notice(
    canonical_cron, monkeypatch, tmp_path, record_testsuite_property
):
    _exercise_calendar(
        canonical_cron,
        monkeypatch,
        tmp_path,
        record_testsuite_property,
        monthly=False,
        contended=True,
    )


def test_damaged_first_history_does_not_delay_the_other_csv_notice(
    canonical_cron, monkeypatch, tmp_path, record_testsuite_property
):
    _exercise_calendar(
        canonical_cron,
        monkeypatch,
        tmp_path,
        record_testsuite_property,
        monthly=False,
        damaged=True,
    )


def _observe_damaged_history(case, receipts):
    from app.db.models.task_lifecycle import TaskLifecycleRecord

    first, second = sorted(record["run_id"] for record in receipts)
    key = ("agent", str(case.actor.tenant_id), first)
    cursor = {}

    def scan():
        return reconcile_cron_failure_notices(
            repository=case.repository, stopped=lambda: False, cursor=cursor
        )

    with case.actor.factory.begin() as db:
        row = db.get(TaskLifecycleRecord, key)
        original = row.body_json
        row.body_json = "{"
    assert scan() == 1
    with case.actor.factory.begin() as db:
        assert db.get(AgentTaskExecutionRecord, first).result_notice_pending
        assert not db.get(AgentTaskExecutionRecord, second).result_notice_pending
        row = db.get(TaskLifecycleRecord, key)
        assert row.body_json == "{"
        row.body_json = original
    assert scan() == 0  # End of the bounded page resets the cursor.
    assert scan() == 1


def _observe_unlocked_peer(case, receipts, plans, context):
    from concurrent.futures import ThreadPoolExecutor

    from app.domain.shared_services.user_preference_service import _lock_preference_write

    first, second = sorted(range(2), key=lambda i: receipts[i]["run_id"])
    job = plans[first][0]
    cursor = {}

    def scan():
        return reconcile_cron_failure_notices(
            repository=case.repository, stopped=lambda: False, cursor=cursor
        )

    with ThreadPoolExecutor(max_workers=1) as worker:
        with case.actor.factory.begin() as db:
            _lock_preference_write(
                db, cron._REGISTRATION_PREFIX + cron.task_id(job, context), cron._REGISTRATION_KEY
            )
            assert worker.submit(scan).result(timeout=2) == 1
            peer = db.query(MobileNotificationOutbox).filter_by(title="定时任务结果已就绪").one()
            assert json.loads(peer.data_json)["run_id"] == receipts[second]["run_id"]
            assert db.get(AgentTaskExecutionRecord, receipts[first]["run_id"]).result_notice_pending
    # The same observer wraps its cursor, then picks up only the deferred row.
    assert scan() == 0
    assert scan() == 1


def _exercise_calendar(
    canonical_cron,
    monkeypatch,
    tmp_path,
    record_testsuite_property,
    *,
    monthly,
    contended=False,
    damaged=False,
):
    case = canonical_cron
    actor = case.actor
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("WORKSPACE_ROOT", str(workspace))
    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("XCAGI_SKIP_INTENT_LLM", "1")
    monkeypatch.setenv("XCAGI_USER_MEMORY_DIR", str(tmp_path / "memory"))
    monkeypatch.setenv("XCAGI_USER_MEMORY_JSON_PATH", str(tmp_path / "memory/store.json"))
    context = {**actor.context, "workspace_root": str(workspace)}
    base = scheduler._jobs["daily-orchestrator"]
    receipts = []
    plans = []
    for index, (zone, days) in enumerate(
        [("Asia/Tokyo", (1, 15)), ("America/New_York", (29, 30, 31))]
    ):
        if not monthly:
            days = ()
        job = replace(
            base,
            job_id=f"native-csv-{index}",
            employee_id="csv-generate-employee",
            task="将本轮给定的合成订单表写为CSV并独立读回",
            schedule="monthly" if monthly else "daily",
            weekdays=() if monthly else scheduler.DAILY_WEEKDAYS,
            monthdays=days,
            timezone=zone,
            timezone_explicit=True,
            hour=9,
            minute=0,
            schedule_depends_on=[],
            depends_on=[],
        )
        job.next_run_at = scheduler._initial_scheduled_run(
            datetime.now(ZoneInfo(zone)) + timedelta(days=1), 9, 0, job.weekdays, days
        )
        scheduler._jobs[job.job_id] = job
        assert scheduler.set_employee_cron_registration(
            job.job_id,
            enabled=True,
            runtime_context=context,
            monthly_rule=job.monthly_rule,
            schedule_rule=job.schedule_rule,
            notify_on_result_ready=True,
        )["success"]
        generation = cron.registered_contexts(job, case.repository)[0][
            "_cron_registration_generation"
        ]
        table = {
            "columns": ["订单", "件数"],
            "rows": [{"订单": f"synthetic-{index}", "件数": index + 1}],
        }
        payload = {
            "action": "convert",
            "table_json": table,
            "user_request": "使用本轮明确给定的表，不调用模型",
        }
        admitted = cron.submit_occurrence(
            job,
            task=job.task,
            payload=payload,
            context=dict(context),
            scheduled_for=job.next_run_at,
            repository=case.repository,
            queue=case.queue,
            automatic=True,
            registration_generation=generation,
        )
        assert admitted["execution_state"] == "waiting_approval", admitted
        run_id = admitted["run_id"]
        assert case.queue.claim("unapproved", run_id=run_id, lease_seconds=60) is None
        assert case.queue.resolve_approval(run_id, "approve", str(actor.user_id))
        claimed = case.queue.claim("native-csv-worker", run_id=run_id, lease_seconds=60)
        assert claimed is not None
        completed = AgentOrchestrator(repository=case.repository).continue_run(
            run_id, approved_by=str(actor.user_id), runtime_context=context
        )
        assert completed.status == "completed", completed.error
        assert completed.to_dict()["verification_status"] == "passed"
        assert len(completed.tool_calls) == 1 and completed.tool_calls[0].tool_id == "employee"
        assert len(completed.artifacts) == 1
        artifact = completed.artifacts[0]
        output = read_owned_run_file(completed, artifact).decode("utf-8-sig")
        assert list(csv.DictReader(io.StringIO(output))) == [
            {"订单": f"synthetic-{index}", "件数": str(index + 1)}
        ]
        case.queue.finish(
            run_id, "native-csv-worker", "succeeded", execution_count=claimed.execution_count
        )
        original = case.repository.get(run_id).to_dict()
        replay = cron.submit_occurrence(
            job,
            task=job.task,
            payload=payload,
            context=dict(context),
            scheduled_for=job.next_run_at,
            repository=case.repository,
            queue=case.queue,
            automatic=True,
            registration_generation=generation,
        )
        assert replay["run_id"] == run_id and replay["deduplicated"]
        assert case.queue.get(run_id).execution_count == 1
        assert case.repository.get(run_id).to_dict() == original
        assert datetime.fromisoformat(
            completed.metadata["cron_occurrence"]["scheduled_for"]
        ) == job.next_run_at.astimezone(UTC)
        local_slot = datetime.fromisoformat(
            completed.metadata["cron_occurrence"]["scheduled_for"]
        ).astimezone(ZoneInfo(zone))
        assert (local_slot.hour, local_slot.minute) == (9, 0)
        plans.append((job, payload, generation, original, artifact))
        receipts.append(
            {
                "run_id": run_id,
                "task_id": admitted["task_id"],
                "zone": zone,
                "monthdays": days,
                "scheduled_for": job.next_run_at.astimezone(UTC).isoformat(),
                "artifact_sha256": artifact.metadata["sha256"],
                "verified_rows": 1,
                "execution_count": case.queue.get(run_id).execution_count,
            }
        )
    assert len({r["run_id"] for r in receipts}) == 2
    assert len({r["scheduled_for"] for r in receipts}) == 2
    with actor.factory() as db:
        engine = db.get_bind()
    engine.dispose()
    for record, (_, _, _, original, _) in zip(receipts, plans, strict=True):
        assert case.repository.get(record["run_id"]).to_dict() == original
        assert case.queue.get(record["run_id"]).execution_count == 1
    if damaged:
        _observe_damaged_history(case, receipts)
    elif contended:
        _observe_unlocked_peer(case, receipts, plans, context)
    else:
        observed = reconcile_cron_failure_notices(
            repository=case.repository, stopped=lambda: False, cursor={}
        )
        assert observed == 2
    assert (
        reconcile_cron_failure_notices(repository=case.repository, stopped=lambda: False, cursor={})
        == 0
    )
    with actor.factory() as db:
        notes = db.query(MobileNotificationOutbox).filter_by(title="定时任务结果已就绪").all()
        assert len(notes) == 2
        assert {json.loads(n.data_json)["run_id"] for n in notes} == {r["run_id"] for r in receipts}
        assert all(
            n.user_id == actor.user_id and not n.delivered and n.read_at is None for n in notes
        )
        assert db.query(AgentRunRecord).count() == 2
        assert all(
            not db.get(AgentTaskExecutionRecord, r["run_id"]).result_notice_pending
            for r in receipts
        )
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.fastapi_routes.domains.agent import artifact_routes
    from app.fastapi_routes.mobile_extensions.routes_devices import DeviceRoutes, DeviceRoutesPorts
    from app.infrastructure.auth.dependencies import resolve_session_user
    from app.utils.time import utc_now_naive

    application = FastAPI()
    application.include_router(artifact_routes.router)
    application.include_router(
        DeviceRoutes(
            DeviceRoutesPorts(
                database=actor.factory.begin,
                warning=lambda *_: None,
                ensure_outbox_table=lambda: None,
                ensure_mobile_device_table=lambda: None,
                now=utc_now_naive,
            ),
            resolve_session_user,
        ).router
    )
    foreign_actors = [case.create_actor(tenant_id=99), case.create_actor(tenant_id=actor.tenant_id)]
    with TestClient(application) as client:
        for record, (job, payload, generation, original, artifact) in zip(
            receipts, plans, strict=True
        ):
            next_slot = scheduler._next_daily_run(
                job.next_run_at, 9, 0, job.weekdays, job.monthdays
            )
            job.next_run_at = next_slot
            following = cron.submit_occurrence(
                job,
                task=job.task,
                payload=payload,
                context=dict(context),
                scheduled_for=next_slot,
                repository=case.repository,
                queue=case.queue,
                automatic=True,
                registration_generation=generation,
            )
            assert following["run_id"] != record["run_id"]
            assert following["execution_state"] == "waiting_approval"
            downloaded = client.get(artifact.uri, headers=actor.headers)
            assert downloaded.status_code == 200, downloaded.text
            assert downloaded.headers["x-artifact-sha256"] == artifact.metadata["sha256"]
            assert downloaded.content == read_owned_run_file(
                case.repository.get(record["run_id"]), artifact
            )
            for foreign in foreign_actors:
                assert client.get(artifact.uri, headers=foreign.headers).status_code in (403, 404)
            assert case.repository.get(record["run_id"]).to_dict() == original
            assert case.queue.get(record["run_id"]).execution_count == 1
        pending = "/notifications/pending/ack-required"
        owned_notes = client.get(pending, headers=actor.headers).json()["data"]["notifications"]
        assert {n.id for n in notes} <= {n["id"] for n in owned_notes}
        for foreign in foreign_actors:
            assert not client.get(pending, headers=foreign.headers).json()["data"]["notifications"]
        for note in notes:
            endpoint = f"/notifications/{note.id}/delivered"
            for foreign in foreign_actors:
                assert client.post(endpoint, headers=foreign.headers).status_code == 404
            for _ in range(2):
                assert (
                    client.post(endpoint, headers=actor.headers).json()["data"]["delivered"] is True
                )
        remaining = client.get(pending, headers=actor.headers).json()["data"]["notifications"]
        assert not ({n.id for n in notes} & {n["id"] for n in remaining})
    assert (
        reconcile_cron_failure_notices(repository=case.repository, stopped=lambda: False, cursor={})
        == 0
    )
    with actor.factory() as db:
        assert db.query(AgentRunRecord).count() == 4
        for note in notes:
            persisted = db.get(MobileNotificationOutbox, note.id)
            assert persisted.delivered and persisted.read_at is None
    for record, (_, _, _, original, _) in zip(receipts, plans, strict=True):
        assert case.repository.get(record["run_id"]).to_dict() == original
        assert case.queue.get(record["run_id"]).execution_count == 1
    evidence = {
        "backend": engine.dialect.name,
        "schedule": "monthly" if monthly else "daily",
        "source_head": subprocess.check_output(
            ["git", "-C", str(Path(__file__).resolve().parents[3]), "rev-parse", "HEAD"], text=True
        ).strip(),
        "scope": "Isolated original SQL owner/session, calendar admission, approval and real employee subprocess/CSV converter/verifier/artifact readback/result outbox. Synthetic table and local workspace only. No executor or verifier doubles; not physical-device/production or wall-clock background trigger acceptance.",
        "receipts": receipts,
        "result_notices": len(notes),
        "first_enrollment_locked": contended,
        "first_history_recovered": damaged,
        "repeat_observer_new_notices": 0,
        "future_occurrences_waiting_approval": 2,
        "original_artifact_http_after_next_slot": True,
        "foreign_artifact_http_refusals": 4,
        "notification_ack_replays": 4,
        "acks_do_not_mark_read": True,
    }
    record_testsuite_property(
        "native_history_recovery"
        if damaged
        else (
            "native_contended_delivery"
            if contended
            else ("native_cron_delivery" if monthly else "native_daily_delivery")
        ),
        json.dumps(evidence, ensure_ascii=False),
    )
    if monthly and (target := os.environ.get("CRON_NATIVE_CSV_OUTPUT")):
        Path(target).write_text(json.dumps(evidence, indent=2, ensure_ascii=False) + "\n")
