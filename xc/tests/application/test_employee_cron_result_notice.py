"""Original SQL enrollment, verified artifact and inbox projection stay one chain."""

import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import event

from app.application.agent_orchestrator import AgentOrchestrator
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.employee_runtime import scheduler
from app.application.employee_runtime.scheduler_failure_notice import reconcile_cron_failure_notices
from app.db.models import NeuroEventLog
from app.db.models.agent import AgentRunRecord, AgentTaskExecutionRecord
from app.db.models.mobile_notification import MobileNotificationOutbox
from app.db.models.user import Session as UserSession
from app.domain.task_lifecycle.control import SessionBook
from tests.application.test_employee_cron_failure_notice import check_busy_notice, notice_scenarios
from tests.application.test_employee_cron_failure_notice import trusted_actor as trusted_actor
from tests.application.test_employee_cron_scoped_admission import enrolled
from tests.application.test_employee_runtime_scheduler import _reset_scheduler as _reset_scheduler
from tests.application.test_employee_runtime_scheduler import canonical_cron as canonical_cron
from tests.fixtures.task_admission import admission_sessions as admission_sessions


@notice_scenarios(
    [
        "ready",
        "default_off",
        "late_opt_in",
        "withdraw_reopen",
        "disabled",
        "expired_session",
        "unknown_effect",
        "unverified",
        "broken_receipts",
        "active_lease",
        "busy_enrollment",
        "busy_owner",
        "busy_session",
        "busy_queue",
        "busy_history",
        "rollback",
        "restart",
        "tenant_changed",
        "inactive_owner",
        "tampered_grant",
        "settlement_later",
        "large_history",
        "damaged_neighbors",
        "history_recovery",
        "registration_recovery",
        "snapshot_occurrence",
        "snapshot_grant",
        "snapshot_generation",
        "snapshot_missing",
        "snapshot_concurrent",
        "snapshot_withdrawn",
        "next_slot",
        "mod_revoked",
    ],
)
def test_only_new_opted_in_verified_original_result_notifies(
    canonical_cron,
    monkeypatch,
    local_tools,
    tmp_path,
    scenario,
):
    case = canonical_cron
    if scenario == "mod_revoked":
        case.actor = case.create_actor(role="admin", mod_id="cron-result-fixture")
    actor = case.actor
    scheduler._jobs["daily-orchestrator"].employee_id = "csv-generate-employee"
    job, clock = enrolled(case, monkeypatch)
    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path / "data"))
    executions = []

    def execute(*args, **kwargs):
        from app.application.tools.workflow_spreadsheet_scope import store_employee_output

        context = kwargs["runtime_context"]
        executions.append(context["run_id"])
        artifact = store_employee_output(
            context["run_id"],
            tmp_path / "result.csv",
            b"count\n1\n",
            context,
        )
        return {"success": True, "artifacts": [artifact]}

    monkeypatch.setattr(
        "app.application.employee_runtime.executor.execute_employee_task_local", execute
    )

    def opt(value):
        assert scheduler.set_employee_cron_registration(
            job.job_id,
            enabled=True,
            runtime_context=actor.context,
            notify_on_result_ready=value,
        )["success"]

    if scenario not in {"default_off", "late_opt_in"}:
        opt(True)
    assert scheduler.run_employee_cron_job(job.job_id, source="cron")["admitted"] == 1
    with actor.factory() as db:
        run_id = db.query(AgentRunRecord.run_id).one()[0]
        assert db.get(AgentTaskExecutionRecord, run_id).result_notice_pending is (
            scenario not in {"default_off", "late_opt_in"}
        )
    case.queue.resolve_approval(run_id, "approve", str(actor.user_id))
    claimed = case.queue.claim("result-worker", run_id=run_id, lease_seconds=60)
    assert claimed
    completed = AgentOrchestrator(repository=case.repository).continue_run(
        run_id,
        approved_by=str(actor.user_id),
        runtime_context=actor.context,
    )
    assert completed.status == "completed", completed.error
    assert completed.to_dict()["verification_status"] == "passed"
    case.queue.finish(run_id, "result-worker", "succeeded", execution_count=claimed.execution_count)
    original = case.repository.get(run_id).to_dict()
    if scenario == "late_opt_in":
        opt(True)
    if scenario == "withdraw_reopen":
        opt(False)
        opt(True)
    if scenario == "disabled":
        assert scheduler.set_employee_cron_registration(
            job.job_id,
            enabled=False,
            runtime_context=actor.context,
        )["success"]
    if scenario == "mod_revoked":
        assert (
            original["metadata"]["runtime_context"]["_mod_authorization"]["mod_id"]
            == "cron-result-fixture"
        )
        with actor.factory.begin() as db:
            db.get(UserSession, actor.session_row_id).entitled_mod_ids_json = "[]"
    if scenario == "expired_session":
        with actor.factory.begin() as db:
            db.delete(db.query(UserSession).filter_by(session_id=actor.session_id).one())
    if scenario in {"tenant_changed", "inactive_owner"}:
        from app.db.models.user import User

        with actor.factory.begin() as db:
            owner = db.get(User, actor.user_id)
            if scenario == "tenant_changed":
                owner.tenant_id = 99
            else:
                owner.is_active = False
    if scenario == "tampered_grant":
        with case.repository.transaction() as db:
            run = case.repository._record_to_run(db.get(AgentRunRecord, run_id))
            run.metadata["cron_result_notice_grant"]["grant"] = "different-original-grant"
            case.repository.save_in_session(db, run)
        original = case.repository.get(run_id).to_dict()
    if scenario in {"unknown_effect", "settlement_later"}:
        with case.repository.transaction() as db:
            book = SessionBook(db)
            history = book.get("agent", str(actor.tenant_id), run_id)
            history["effects"] = ["unresolved-original-call"]
            book.put("agent", str(actor.tenant_id), run_id, history)
    if scenario == "active_lease":
        with actor.factory.begin() as db:
            db.get(AgentTaskExecutionRecord, run_id).lease_owner = "still-running"
    if scenario in {"unverified", "broken_receipts"}:
        with case.repository.transaction() as db:
            run = case.repository._record_to_run(db.get(AgentRunRecord, run_id))
            if scenario == "broken_receipts":
                run.final_output.setdefault("xiaox_result", {})["business_receipts"] = 1
            else:
                run.metadata["runtime_goal_verification_task"] = {"state": "pending"}
            case.repository.save_in_session(db, run)
        original = case.repository.get(run_id).to_dict()

    def scan():
        reopened = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
        return reconcile_cron_failure_notices(repository=reopened, stopped=lambda: False, cursor={})

    if scenario.startswith("snapshot_"):
        snapshot = case.repository.get(run_id)
        with actor.factory.begin() as db:
            row = db.get(AgentRunRecord, run_id)
            saved = row.payload_json
            payload = json.loads(saved)
            metadata = payload["metadata"]
            marker = "cron_result_notice_grant"
            if scenario == "snapshot_occurrence":
                metadata["cron_occurrence"] = ["broken"]
            elif scenario == "snapshot_grant":
                metadata[marker]["grant"] = []
            elif scenario == "snapshot_generation":
                metadata[marker].pop("registration_generation")
            else:
                metadata.pop(marker)
            damaged = row.payload_json = json.dumps(payload)
        if scenario == "snapshot_concurrent":
            # The scan read the intact row, but the locked reread sees the damage.
            reopened = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
            monkeypatch.setattr(reopened, "get", lambda key: snapshot if key == run_id else None)
            assert (
                reconcile_cron_failure_notices(
                    repository=reopened, stopped=lambda: False, cursor={}
                )
                == 0
            )
        for _ in range(2):
            assert scan() == 0
        with actor.factory.begin() as db:
            row = db.get(AgentRunRecord, run_id)
            assert row.payload_json == damaged
            assert db.get(AgentTaskExecutionRecord, run_id).result_notice_pending
            assert (
                db.query(MobileNotificationOutbox).filter_by(title="定时任务结果已就绪").count()
                == 0
            )
            row.payload_json = saved
        if scenario == "snapshot_withdrawn":
            opt(False)
            opt(True)
    if scenario == "registration_recovery":
        from app.application.employee_runtime import scheduler_canonical as cron

        with actor.factory() as db:
            saved = cron._registration_record(db, job, actor.context).preference_value
        variants = ["{", "[]", "{}", json.dumps({**json.loads(saved), "enabled": "invalid"})]
        for invalid in (None, ["invalid"], {}):
            variants.append(json.dumps({**json.loads(saved), "result_notice_grant": invalid}))
            enrollment = json.loads(saved)
            if invalid is None:
                enrollment.pop("context")
            else:
                enrollment["context"] = invalid
            variants.append(json.dumps(enrollment))
        for invalid in (None, [], {}, "", "invalid", "2026-12-16", "2026-12-16T00:00:00"):
            variants.append(json.dumps({**json.loads(saved), "registered_at": invalid}))
        enrollment = json.loads(saved)
        enrollment.pop("registered_at")
        variants.append(json.dumps(enrollment))
        for damaged in variants:
            with actor.factory.begin() as db:
                cron._registration_record(db, job, actor.context).preference_value = damaged
            assert scan() == 0
            with actor.factory.begin() as db:
                row = cron._registration_record(db, job, actor.context)
                assert row.preference_value == damaged
                assert db.get(AgentTaskExecutionRecord, run_id).result_notice_pending
                row.preference_value = saved
    if scenario == "history_recovery":
        from tests.application.test_employee_cron_failure_notice import check_notice_history

        check_notice_history(case, run_id, scan, result_ready=True)
    if scenario == "settlement_later":
        assert scan() == 0
        with actor.factory() as db:
            assert db.get(AgentTaskExecutionRecord, run_id).result_notice_pending
        # The original unsettled call is reconciled; the observer never reruns work.
        with case.repository.transaction() as db:
            book = SessionBook(db)
            history = book.get("agent", str(actor.tenant_id), run_id)
            history["effects"] = []
            book.put("agent", str(actor.tenant_id), run_id, history)
    if scenario.startswith("busy_"):
        check_busy_notice(case, job, run_id, scenario)
    if scenario == "rollback":

        def reject(mapper, connection, target):
            if target.event_type == "cron.execution.result_notice_queued":
                raise RuntimeError("original notice transaction interrupted")

        event.listen(NeuroEventLog, "before_insert", reject)
        try:
            with pytest.raises(RuntimeError, match="transaction interrupted"):
                scan()
        finally:
            event.remove(NeuroEventLog, "before_insert", reject)
        with actor.factory() as db:
            assert (
                db.query(MobileNotificationOutbox).filter_by(title="定时任务结果已就绪").count()
                == 0
            )
            assert db.get(AgentTaskExecutionRecord, run_id).result_notice_pending
    restarted = 0
    if scenario == "damaged_neighbors":
        with actor.factory.begin() as db:
            record = db.get(AgentRunRecord, run_id)
            for status, key in (("failed", "plan"), ("completed", "runtime_context")):
                damaged_id = f"!damaged-{status}"
                payload = json.loads(record.payload_json)
                payload.update(run_id=damaged_id, status=status)
                payload["metadata"][key] = ["invalid"]
                payload["metadata"]["cron_failure_notice_grant"] = {"grant": "invalid"}
                db.add(
                    AgentRunRecord(
                        run_id=damaged_id,
                        user_id=record.user_id,
                        status=status,
                        plan_id=record.plan_id,
                        message=record.message,
                        payload_json=json.dumps(payload),
                        created_at=record.created_at,
                        updated_at=record.updated_at,
                    )
                )
                if status == "completed":
                    db.add(
                        AgentTaskExecutionRecord(
                            run_id=damaged_id,
                            task_id="damaged-series",
                            user_id=record.user_id,
                            tenant_id=str(actor.tenant_id),
                            state="succeeded",
                            available_at=record.created_at,
                            created_at=record.created_at,
                            updated_at=record.updated_at,
                            result_notice_pending=True,
                        )
                    )
        assert scan() == 1
        with actor.factory() as db:
            assert db.get(AgentTaskExecutionRecord, "!damaged-completed").result_notice_pending
        restarted = 1
    if scenario == "large_history":
        from app.utils.time import utc_now_naive

        stamp = utc_now_naive().isoformat()
        with actor.factory.begin() as db:
            db.add_all(
                AgentTaskExecutionRecord(
                    run_id=f"!old-{n:05}",
                    task_id="old-series",
                    user_id=str(actor.user_id),
                    tenant_id=str(actor.tenant_id),
                    state="succeeded",
                    available_at=stamp,
                    created_at=stamp,
                    updated_at=stamp,
                    result_notice_pending=n < 8,
                )
                for n in range(2000)
            )
        observer_cursor = {}
        for expected in (0, 1):
            assert (
                reconcile_cron_failure_notices(
                    repository=case.repository,
                    stopped=lambda: False,
                    cursor=observer_cursor,
                )
                == expected
            )
        restarted = 1
    if scenario == "restart":
        import os
        import subprocess
        import sys

        child_env = os.environ.copy()
        with actor.factory() as db:
            child_env["DATABASE_URL"] = db.get_bind().url.render_as_string(hide_password=False)
        code = """
import os
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from app import db
from app.db import session
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.employee_runtime import scheduler
from app.application.employee_runtime.scheduler_failure_notice import reconcile_cron_failure_notices
from app.application.facades import session_facade
from app.domain.shared_services.session_service import SessionService
factory = sessionmaker(bind=create_engine(os.environ["DATABASE_URL"]))
db.HostSessionLocal = session.SessionLocal = factory
session_facade.get_session_service = SessionService
scheduler._discover_manifest_jobs = lambda: {}
scheduler.refresh_employee_scheduler_jobs()
scheduler._jobs["daily-orchestrator"].employee_id = "csv-generate-employee"
repo = SQLAlchemyAgentRunRepository(session_factory=factory)
count = reconcile_cron_failure_notices(repository=repo, stopped=lambda: False, cursor={})
assert count == int(os.environ["EXPECTED_NOTICE_COUNT"]), count
"""
        for expected in (1, 0):
            child_env["EXPECTED_NOTICE_COUNT"] = str(expected)
            subprocess.run(
                [sys.executable, "-c", code],
                env=child_env,
                check=True,
                timeout=40,
                capture_output=True,
                text=True,
            )
        restarted = 1
    if scenario == "tampered_grant" and actor.factory.kw["bind"].dialect.name == "postgresql":
        # Hold the real queue row in another transaction. A revoked notice must
        # defer its cleanup on NOWAIT contention, without losing its pending bit.
        with actor.factory.begin() as locked:
            row = locked.get(AgentTaskExecutionRecord, run_id, with_for_update=True)
            assert row.result_notice_pending
            assert scan() == 0
            assert row.result_notice_pending
        with actor.factory() as db:
            assert db.get(AgentTaskExecutionRecord, run_id).result_notice_pending
            assert (
                db.query(MobileNotificationOutbox).filter_by(title="定时任务结果已就绪").count()
                == 0
            )
    with ThreadPoolExecutor(max_workers=2) as workers:
        counts = list(workers.map(lambda _: scan(), range(2)))
    ready = scenario in {
        "ready",
        "busy_enrollment",
        "busy_owner",
        "busy_session",
        "busy_queue",
        "busy_history",
        "rollback",
        "restart",
        "settlement_later",
        "large_history",
        "damaged_neighbors",
        "history_recovery",
        "registration_recovery",
        "snapshot_occurrence",
        "snapshot_grant",
        "snapshot_generation",
        "snapshot_missing",
        "snapshot_concurrent",
        "next_slot",
    }
    assert sum(counts) + restarted == int(ready)
    assert scan() == 0
    with actor.factory() as db:
        assert db.query(MobileNotificationOutbox).filter_by(
            title="定时任务结果已就绪"
        ).count() == int(ready)
        assert db.query(NeuroEventLog).filter_by(
            event_type="cron.execution.result_notice_queued",
        ).count() == int(ready)
        if scenario in {"withdraw_reopen", "snapshot_withdrawn", "tampered_grant"}:
            assert not db.get(AgentTaskExecutionRecord, run_id).result_notice_pending
        if ready:
            notice = db.query(MobileNotificationOutbox).filter_by(title="定时任务结果已就绪").one()
            assert notice.user_id == actor.user_id
            assert notice.title == "定时任务结果已就绪"
            assert json.loads(notice.data_json) == {
                "task_id": case.queue.get(run_id).task_id,
                "run_id": run_id,
            }
            assert not db.get(AgentTaskExecutionRecord, run_id).result_notice_pending
    if ready:
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.fastapi_routes.mobile_extensions.routes_devices import (
            DeviceRoutes,
            DeviceRoutesPorts,
        )
        from app.infrastructure.auth.dependencies import resolve_session_user
        from app.utils.time import utc_now_naive

        app = FastAPI()
        app.include_router(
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
        notice_id = notice.id
        with TestClient(app) as client:
            pending = "/notifications/pending/ack-required"
            ack = f"/notifications/{notice_id}/delivered"
            for foreign in (
                case.create_actor(tenant_id=99),
                case.create_actor(tenant_id=actor.tenant_id),
            ):
                rows = client.get(pending, headers=foreign.headers).json()["data"]["notifications"]
                assert notice_id not in {row["id"] for row in rows}
                assert client.post(ack, headers=foreign.headers).status_code == 404
            rows = client.get(pending, headers=actor.headers).json()["data"]["notifications"]
            assert notice_id in {row["id"] for row in rows}
            for _ in range(2):
                assert client.post(ack, headers=actor.headers).json()["data"]["delivered"] is True
        assert scan() == 0
        with actor.factory() as db:
            saved = db.get(MobileNotificationOutbox, notice_id)
            assert saved.delivered and saved.read_at is None
    assert case.repository.get(run_id).to_dict() == original
    assert executions == [run_id]
    assert case.queue.get(run_id).execution_count == 1
    if scenario == "next_slot":
        from datetime import timedelta

        from app.fastapi_routes.domains.agent import artifact_routes

        clock.instant += timedelta(days=1)
        next_tick = scheduler.run_employee_cron_job(job.job_id, source="cron")
        assert next_tick["admitted"] == 1, next_tick
        old_run = case.repository.get(run_id)
        (artifact,) = old_run.artifacts
        task_id = case.queue.get(run_id).task_id
        app = FastAPI()
        app.include_router(artifact_routes.router)
        with TestClient(app) as client:
            response = client.get(f"/api/agent/tasks/{task_id}", headers=actor.headers)
            assert response.status_code == 200, response.text
            history = response.json()["data"]
            assert history["active_run_id"] != run_id
            assert len(history["runs"]) == 2
            (original_run,) = [r for r in history["runs"] if r["run_id"] == run_id]
            assert original_run["status"] == "completed"
            downloaded = client.get(artifact.uri, headers=actor.headers)
            assert downloaded.status_code == 200, downloaded.text
            assert downloaded.content == b"count\n1\n"
            assert downloaded.headers["x-artifact-sha256"] == artifact.metadata["sha256"]
            for foreign in (
                case.create_actor(tenant_id=99),
                case.create_actor(tenant_id=actor.tenant_id),
            ):
                assert client.get(artifact.uri, headers=foreign.headers).status_code in {403, 404}
            with actor.factory.begin() as db:
                db.delete(db.query(UserSession).filter_by(session_id=actor.session_id).one())
            assert client.get(artifact.uri, headers=actor.headers).status_code == 401
        assert executions == [run_id]
        assert case.queue.get(run_id).execution_count == 1
        assert scan() == 0


def test_result_notice_migration_keeps_history_off_and_reuses_queue(
    admission_sessions, monkeypatch
):
    import importlib.util
    from pathlib import Path

    import sqlalchemy as sa
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    path = Path(__file__).parents[2] / "alembic/versions/2026_12_12_employee_cron_result_notice.py"
    spec = importlib.util.spec_from_file_location("cron_result_notice_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    with admission_sessions() as db:
        engine = db.get_bind()
    # An actual pre-migration queue containing many old successful occurrences.
    metadata = sa.MetaData()
    legacy = sa.Table(
        "agent_task_executions",
        metadata,
        sa.Column("run_id", sa.String(128), primary_key=True),
        sa.Column("state", sa.String(32), nullable=False),
    )
    metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(
            legacy.insert(),
            [{"run_id": f"history-{n:05}", "state": "succeeded"} for n in range(2000)],
        )
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
        migration.upgrade()
        migration.upgrade()
        queue = sa.Table("agent_task_executions", sa.MetaData(), autoload_with=connection)
        assert (
            connection.scalar(
                sa.select(sa.func.count())
                .select_from(queue)
                .where(queue.c.result_notice_pending.is_(True))
            )
            == 0
        )
        connection.execute(
            queue.insert().values(
                run_id="new-opted-in", state="succeeded", result_notice_pending=True
            )
        )
        assert list(
            connection.scalars(
                sa.select(queue.c.run_id)
                .where(
                    queue.c.result_notice_pending.is_(True),
                    queue.c.state == "succeeded",
                )
                .order_by(queue.c.run_id)
                .limit(8)
            )
        ) == ["new-opted-in"]
        indices = sa.inspect(connection).get_indexes("agent_task_executions")
        assert next(i for i in indices if i["name"] == migration.INDEX)["column_names"] == [
            "result_notice_pending",
            "state",
            "run_id",
        ]
        if connection.dialect.name == "sqlite":
            plan = connection.exec_driver_sql(
                "EXPLAIN QUERY PLAN SELECT run_id FROM agent_task_executions "
                "WHERE result_notice_pending IS 1 AND state='succeeded' "
                "AND run_id > '' ORDER BY run_id LIMIT 8"
            ).all()
            assert migration.INDEX in str(plan)
        migration.downgrade()
        assert "result_notice_pending" not in {
            c["name"] for c in sa.inspect(connection).get_columns("agent_task_executions")
        }
        assert connection.scalar(sa.select(sa.func.count()).select_from(legacy)) == 2001
        migration.upgrade()
        assert (
            connection.scalar(
                sa.text(
                    "SELECT COUNT(*) FROM agent_task_executions WHERE result_notice_pending = true"
                )
            )
            == 0
        )


def test_result_and_failure_subscriptions_remain_independent_for_legacy_clients(
    canonical_cron,
    monkeypatch,
):
    from app.application.employee_runtime import scheduler_canonical as cron

    case = canonical_cron
    job, _ = enrolled(case, monkeypatch)

    def update(*, enabled=True, **choices):
        assert scheduler.set_employee_cron_registration(
            job.job_id,
            enabled=enabled,
            runtime_context=case.actor.context,
            **choices,
        )["success"]
        with case.repository.transaction(read_only=True) as db:
            saved = cron._registration_payload(
                cron._registration_record(db, job, case.actor.context)
            )
        return saved.get("failure_notice_grant"), saved.get("result_notice_grant")

    failure, result = update(notify_on_execution_failure=True)
    assert failure and result is None
    assert update(notify_on_result_ready=True)[0] == failure
    first = update()
    assert first[0] == failure and first[1]
    assert update() == first
    assert update(notify_on_result_ready=False) == (failure, None)
    reopened = update(notify_on_result_ready=True)
    assert reopened[0] == failure and reopened[1] and reopened[1] != first[1]
    assert update(notify_on_execution_failure=False) == (None, reopened[1])
    assert update(enabled=False) == (None, None)
    assert update() == (None, None)
    details = cron.registration_details(job, case.actor.context, case.repository)
    assert details["notify_on_execution_failure"] is details["notify_on_result_ready"] is False
    with case.actor.factory() as db:
        assert db.query(AgentRunRecord).count() == 0
        assert db.query(AgentTaskExecutionRecord).count() == 0
        assert db.query(MobileNotificationOutbox).count() == 0
