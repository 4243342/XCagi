from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from uuid import UUID

import pytest

import modstore_server.maintenance_loop.config as _maintenance_config
import modstore_server.maintenance_loop.schedule as _maintenance_schedule
import modstore_server.maintenance_loop.store as _maintenance_store
import modstore_server.self_evolution_knowledge as _maintenance_self_evolution_knowledge
from modstore_server.maintenance_loop import dispatch
from modstore_server.maintenance_loop.runtime_dependencies import RuntimeExecution
from modstore_server.scheduler_runtime import public_error_code
from tests.test_self_maintenance_finalization_recovery import original as original


def _start(run_id: str, started_at: datetime) -> dict:
    return {
        "phase": "start",
        "run_id": run_id,
        "started_at": started_at.isoformat(),
        "status": "running",
        "triggered_by": "scheduler",
    }


@pytest.mark.parametrize("boundary", ["finalizing", "finalized", "recording_outcome"])
def test_restart_recovers_original_final_record_before_marking_orphans(original, boundary):
    harness, calls, *_ = original
    runtime = harness.runtime
    runtime.recovery = replace(
        runtime.recovery, stale_runs=_maintenance_schedule.reconcile_stale_self_maintenance_runs
    )
    write = runtime.state.write_memory

    def interrupt(memory):
        write(memory)
        if (memory.get("pending_execution") or {}).get("state") == boundary:
            raise KeyboardInterrupt("process stopped before the terminal append")

    runtime.state = replace(runtime.state, write_memory=interrupt, outcome_recoverable=True)
    runtime.policy = replace(runtime.policy, decide=lambda **_: {"action": "stop"})
    with pytest.raises(KeyboardInterrupt):
        runtime.run(triggered_by="scheduler")
    runtime.state = replace(runtime.state, write_memory=write)
    _maintenance_store._append_ledger(_start("other", runtime.now()))
    runtime.policy = replace(
        runtime.policy, admit=lambda **_: {"should_run": False, "reason": "cooldown"}
    )
    recovered = runtime.run(triggered_by="scheduler")
    if boundary == "finalizing":
        assert recovered["status"] == "waiting_reconciliation"
        recovered = runtime.run(triggered_by="scheduler")
        assert recovered["status"] == "completed_merged"
        assert calls["merge"] == 1
    else:
        assert recovered["status"] == "completed"
        assert calls["merge"] == 0
    assert recovered["run_id"] == "run-original-1"
    assert [item["step_name"] for item in harness.calls] == ["code", "review", "qa"]
    assert "pending_execution" not in _maintenance_store._load_loop_memory()
    completed = [
        (row["run_id"], row["status"])
        for row in _maintenance_store._read_ledger()
        if row["phase"] == "complete"
    ]
    assert completed == [
        ("other", "abandoned_interrupted"),
        ("run-original-1", recovered["status"]),
    ]


def test_daily_store_refusal_is_not_an_unknown_remote_execution(original, monkeypatch):
    harness, calls, *_ = original
    runtime = harness.runtime
    runtime.execution = RuntimeExecution.configured()
    monkeypatch.setattr(
        dispatch.para_client,
        "_wait_for_para_device_online",
        lambda: pytest.fail("management-only work must not wake a store device"),
    )
    for _ in range(2):
        final = runtime.run(triggered_by="scheduler")
        assert final["status"] == "failed"
        assert final["failed_step"] == "code"
        assert final["error"] == "management_dispatch_required"
        assert final["para_task_id"] is None
        (step,) = final["steps"]
        assert not step["ok"] and not step["requires_reconciliation"]
        handoff = step["para"]["management_dispatch"]
        assert handoff["employee_id"] == "top-architect"
        assert handoff["management_skill_id"] == "vibe-coding-maintainer"
        assert handoff["management_endpoint"] == "/api/agent/tasks"
        assert handoff["source_record"]["run_id"] == final["run_id"]
        assert UUID(handoff["source_record"]["request_id"]).version == 4
        assert "pending_execution" not in _maintenance_store._load_loop_memory()
        assert _maintenance_store._has_recorded_outcome(final)
        with pytest.raises(RuntimeError) as caught:
            _maintenance_schedule.raise_if_self_maintenance_scheduler_failed(final)
        assert public_error_code("self_maintenance_loop_daily", repr(caught.value)) == (
            "self_maintenance_loop_daily_failed:failed:management_dispatch_required"
        )
    assert calls["merge"] == 0 and calls["deploy"] == []


@pytest.mark.parametrize(
    "step,employee", [("review", "change-request-auditor"), ("qa", "test-qa-runner")]
)
def test_existing_remote_identity_is_preserved_when_management_dispatch_is_required(
    monkeypatch, step, employee
):
    monkeypatch.setattr(
        dispatch.employee_executor, "execute_employee_task", lambda *_a, **_k: pytest.fail("replay")
    )
    (
        result,
        ok,
        error,
        meta,
        report,
        code_retries,
        marker_retries,
    ) = RuntimeExecution.configured().run_step(
        employee_id=employee,
        step_name=step,
        task_text="private task text",
        extra={"request_id": "a" * 32, "para_task_id": "accepted-task"},
        user_id=0,
        run_id="read-original",
    )
    assert not ok and error == "management_dispatch_required"
    assert result["requires_reconciliation"] is True
    assert meta["task_id"] == "accepted-task"
    assert (
        meta["management_dispatch"]["business_input_status"]
        == "original_task_requires_reconciliation"
    )
    assert meta["management_dispatch"]["employee_id"] == "test-qa-runner"
    assert meta["management_dispatch"].get("management_skill_id") == (
        employee if step == "review" else None
    )
    assert not report and code_retries == marker_retries == 0
    assert "private task text" not in str(meta)


def test_unreadable_checkpoint_cannot_authorize_an_abandoned_terminal(original):
    harness, *_ = original
    _maintenance_store._append_ledger(_start("pending", harness.runtime.now()))
    _maintenance_store.loop_memory_path().write_text('{"pending_execution":', encoding="utf-8")
    result = _maintenance_schedule.reconcile_stale_self_maintenance_runs(
        exclusive_lease_reacquired=True
    )
    assert result["reconciled"] == []
    assert [row["phase"] for row in _maintenance_store._read_ledger()] == ["start"]


def test_unmanaged_store_step_keeps_the_original_dispatch(monkeypatch):
    calls = []
    receipt = ({"ok": True}, True, "", {"task_id": "local"}, "", 0, 0)
    monkeypatch.setattr(
        dispatch, "_run_step_with_inner_retries", lambda **kwargs: calls.append(kwargs) or receipt
    )
    request = {
        "employee_id": "local-maintainer",
        "step_name": "code",
        "task_text": "inspect",
        "extra": {"request_id": "b" * 32},
        "user_id": 0,
        "run_id": "local",
    }
    assert RuntimeExecution.configured().run_step(**request) is receipt
    assert calls == [request]


def test_reacquired_lease_closes_recent_interrupted_run(monkeypatch) -> None:
    now = datetime(2026, 7, 23, 3, 30, tzinfo=timezone.utc)
    rows = [_start("recent-run", now - timedelta(minutes=5))]
    appended: list[dict] = []

    monkeypatch.setattr(_maintenance_store, "_read_ledger", lambda limit=300: rows[-limit:])
    monkeypatch.setattr(_maintenance_store, "_append_ledger", appended.append)
    monkeypatch.setattr(_maintenance_config, "_utc_now", lambda: now)

    result = _maintenance_schedule.reconcile_stale_self_maintenance_runs(
        exclusive_lease_reacquired=True
    )

    assert result["reconciled"] == ["recent-run"]
    assert result["exclusive_lease_reacquired"] is True
    assert appended == [
        {
            "completed_at": now.isoformat(),
            "error": (
                "previous process lost the exclusive loop lease before writing a terminal record"
            ),
            "phase": "complete",
            "policy_decision": {
                "action": "stop",
                "reason": "interrupted_run_after_lease_reacquired",
                "exclusive_lease_reacquired": True,
                "recovery_required": True,
                "stale_minutes": 180,
            },
            "recovery_required": True,
            "run_id": "recent-run",
            "started_at": (now - timedelta(minutes=5)).isoformat(),
            "status": "abandoned_interrupted",
            "triggered_by": "scheduler",
        }
    ]


def test_without_lease_recent_run_remains_open(monkeypatch) -> None:
    now = datetime(2026, 7, 23, 3, 30, tzinfo=timezone.utc)
    rows = [_start("active-run", now - timedelta(minutes=5))]
    appended: list[dict] = []

    monkeypatch.setattr(_maintenance_store, "_read_ledger", lambda limit=300: rows[-limit:])
    monkeypatch.setattr(_maintenance_store, "_append_ledger", appended.append)
    monkeypatch.setattr(_maintenance_config, "_utc_now", lambda: now)

    result = _maintenance_schedule.reconcile_stale_self_maintenance_runs()

    assert result["reconciled"] == []
    assert result["exclusive_lease_reacquired"] is False
    assert appended == []


def test_age_based_reconciliation_preserves_existing_contract(monkeypatch) -> None:
    now = datetime(2026, 7, 23, 3, 30, tzinfo=timezone.utc)
    rows = [_start("stale-run", now - timedelta(minutes=181))]
    appended: list[dict] = []

    monkeypatch.setattr(_maintenance_store, "_read_ledger", lambda limit=300: rows[-limit:])
    monkeypatch.setattr(_maintenance_store, "_append_ledger", appended.append)
    monkeypatch.setattr(_maintenance_config, "_utc_now", lambda: now)

    result = _maintenance_schedule.reconcile_stale_self_maintenance_runs()

    assert result["reconciled"] == ["stale-run"]
    assert appended[-1]["status"] == "abandoned_stale"
    assert appended[-1]["policy_decision"]["reason"] == "stale_interrupted_run"
    assert appended[-1]["recovery_required"] is False


def test_same_trigger_interruption_bypasses_cooldown_and_signal_threshold(
    monkeypatch,
) -> None:
    now = datetime(2026, 7, 23, 3, 30, tzinfo=timezone.utc)
    started_at = now - timedelta(minutes=5)
    rows = [
        {
            **_start("interrupted-run", started_at),
            "triggered_by": "automated_remediation",
        },
        {
            "completed_at": (now - timedelta(minutes=4)).isoformat(),
            "phase": "complete",
            "run_id": "interrupted-run",
            "status": "abandoned_interrupted",
            "triggered_by": "automated_remediation",
        },
    ]
    monkeypatch.setattr(_maintenance_store, "_read_ledger", lambda limit=300: rows[-limit:])
    monkeypatch.setattr(_maintenance_config, "_utc_now", lambda: now)
    monkeypatch.setattr(
        _maintenance_schedule,
        "evaluate_self_maintenance_need",
        lambda: {
            "runtime_provenance": {"ok": True},
            "signal_count": 0,
        },
    )
    monkeypatch.setattr(
        _maintenance_self_evolution_knowledge,
        "evolution_metrics_gate",
        lambda: {"pause": False},
    )

    gate = _maintenance_schedule.should_run_self_maintenance_loop(
        force=False,
        triggered_by="automated_remediation",
    )

    assert gate["should_run"] is True
    assert gate["reason"] == "interrupted_recovery"
    assert gate["interrupted_recovery"] == {
        "interrupted_at": (now - timedelta(minutes=4)).isoformat(),
        "run_id": "interrupted-run",
        "started_at": started_at.isoformat(),
        "triggered_by": "automated_remediation",
    }


def test_interruption_does_not_bypass_cooldown_for_another_trigger(monkeypatch) -> None:
    now = datetime(2026, 7, 23, 3, 30, tzinfo=timezone.utc)
    rows = [
        {
            **_start("interrupted-run", now - timedelta(minutes=5)),
            "triggered_by": "automated_remediation",
        },
        {
            "completed_at": (now - timedelta(minutes=4)).isoformat(),
            "phase": "complete",
            "run_id": "interrupted-run",
            "status": "abandoned_interrupted",
            "triggered_by": "automated_remediation",
        },
    ]
    monkeypatch.setattr(_maintenance_store, "_read_ledger", lambda limit=300: rows[-limit:])
    monkeypatch.setattr(_maintenance_config, "_utc_now", lambda: now)
    monkeypatch.setattr(
        _maintenance_schedule,
        "evaluate_self_maintenance_need",
        lambda: {
            "runtime_provenance": {"ok": True},
            "signal_count": 10,
        },
    )
    monkeypatch.setattr(
        _maintenance_self_evolution_knowledge,
        "evolution_metrics_gate",
        lambda: {"pause": False},
    )

    gate = _maintenance_schedule.should_run_self_maintenance_loop(
        force=False,
        triggered_by="scheduler",
    )

    assert gate["should_run"] is False
    assert gate["reason"] == "cooldown"


def test_interruption_recovery_does_not_bypass_evolution_pause(monkeypatch) -> None:
    now = datetime(2026, 7, 23, 3, 30, tzinfo=timezone.utc)
    rows = [
        {
            **_start("interrupted-run", now - timedelta(minutes=5)),
            "triggered_by": "automated_remediation",
        },
        {
            "completed_at": (now - timedelta(minutes=4)).isoformat(),
            "phase": "complete",
            "run_id": "interrupted-run",
            "status": "abandoned_interrupted",
            "triggered_by": "automated_remediation",
        },
    ]
    monkeypatch.setattr(_maintenance_store, "_read_ledger", lambda limit=300: rows[-limit:])
    monkeypatch.setattr(
        _maintenance_schedule,
        "evaluate_self_maintenance_need",
        lambda: {
            "runtime_provenance": {"ok": True},
            "signal_count": 10,
        },
    )
    monkeypatch.setattr(
        _maintenance_self_evolution_knowledge,
        "evolution_metrics_gate",
        lambda: {"pause": True, "reason": "verified_regression"},
    )

    gate = _maintenance_schedule.should_run_self_maintenance_loop(
        force=False,
        triggered_by="automated_remediation",
    )

    assert gate["should_run"] is False
    assert gate["reason"] == "evolution_metrics_pause"


def test_same_trigger_transient_para_failure_bypasses_cooldown_and_threshold(
    monkeypatch,
) -> None:
    now = datetime(2026, 7, 29, 11, 30, tzinfo=timezone.utc)
    started_at = now - timedelta(minutes=8)
    failed_at = now - timedelta(minutes=1)
    rows = [
        {
            **_start("transient-run", started_at),
            "triggered_by": "automated_remediation",
        },
        {
            "completed_at": failed_at.isoformat(),
            "error": (
                "output_failed: handler=para_delegate error=设备 Mac 主设备 "
                "MODstore Bridge 未在线，请启动 排比 Para 本机代理"
            ),
            "phase": "complete",
            "run_id": "transient-run",
            "status": "failed",
            "triggered_by": "automated_remediation",
        },
    ]
    monkeypatch.setattr(_maintenance_store, "_read_ledger", lambda limit=300: rows[-limit:])
    monkeypatch.setattr(_maintenance_config, "_utc_now", lambda: now)
    monkeypatch.setattr(
        _maintenance_schedule,
        "evaluate_self_maintenance_need",
        lambda: {
            "runtime_provenance": {"ok": True},
            "signal_count": 0,
        },
    )
    monkeypatch.setattr(
        _maintenance_self_evolution_knowledge,
        "evolution_metrics_gate",
        lambda: {"pause": False},
    )

    gate = _maintenance_schedule.should_run_self_maintenance_loop(
        force=False,
        triggered_by="automated_remediation",
    )

    assert gate["should_run"] is True
    assert gate["reason"] == "transient_failure_recovery"
    assert gate["transient_failure_recovery"] == {
        "failed_at": failed_at.isoformat(),
        "failure_class": "para_transport_unavailable",
        "run_id": "transient-run",
        "started_at": started_at.isoformat(),
        "triggered_by": "automated_remediation",
    }


def test_non_infrastructure_failure_keeps_cooldown(monkeypatch) -> None:
    now = datetime(2026, 7, 29, 11, 30, tzinfo=timezone.utc)
    rows = [
        {
            **_start("code-failure", now - timedelta(minutes=8)),
            "triggered_by": "automated_remediation",
        },
        {
            "completed_at": (now - timedelta(minutes=1)).isoformat(),
            "error": "delivery_validation_failed: pytest exit=1",
            "phase": "complete",
            "run_id": "code-failure",
            "status": "failed",
            "triggered_by": "automated_remediation",
        },
    ]
    monkeypatch.setattr(_maintenance_store, "_read_ledger", lambda limit=300: rows[-limit:])
    monkeypatch.setattr(_maintenance_config, "_utc_now", lambda: now)
    monkeypatch.setattr(
        _maintenance_schedule,
        "evaluate_self_maintenance_need",
        lambda: {
            "runtime_provenance": {"ok": True},
            "signal_count": 10,
        },
    )
    monkeypatch.setattr(
        _maintenance_self_evolution_knowledge,
        "evolution_metrics_gate",
        lambda: {"pause": False},
    )

    gate = _maintenance_schedule.should_run_self_maintenance_loop(
        force=False,
        triggered_by="automated_remediation",
    )

    assert gate["should_run"] is False
    assert gate["reason"] == "cooldown"


def test_transient_failure_recovery_requires_same_trigger(monkeypatch) -> None:
    now = datetime(2026, 7, 29, 11, 30, tzinfo=timezone.utc)
    rows = [
        {
            **_start("transient-run", now - timedelta(minutes=8)),
            "triggered_by": "automated_remediation",
        },
        {
            "completed_at": (now - timedelta(minutes=1)).isoformat(),
            "error": (
                "output_failed: handler=para_delegate error="
                "Server disconnected without sending a response."
            ),
            "phase": "complete",
            "run_id": "transient-run",
            "status": "failed",
            "triggered_by": "automated_remediation",
        },
    ]
    monkeypatch.setattr(_maintenance_store, "_read_ledger", lambda limit=300: rows[-limit:])
    monkeypatch.setattr(_maintenance_config, "_utc_now", lambda: now)
    monkeypatch.setattr(
        _maintenance_schedule,
        "evaluate_self_maintenance_need",
        lambda: {
            "runtime_provenance": {"ok": True},
            "signal_count": 10,
        },
    )
    monkeypatch.setattr(
        _maintenance_self_evolution_knowledge,
        "evolution_metrics_gate",
        lambda: {"pause": False},
    )

    gate = _maintenance_schedule.should_run_self_maintenance_loop(
        force=False,
        triggered_by="scheduler",
    )

    assert gate["should_run"] is False
    assert gate["reason"] == "cooldown"
