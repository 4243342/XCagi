"""Read-only management diagnostics for the existing XiaoC enterprise cycle."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from modstore_server.operational_errors import RECOVERABLE_ERRORS

ORIGIN = "management_operations"
MAINTENANCE = "self_maintenance_loop_daily"
STORAGE = "storage_pressure_self_heal"
COVERAGE = "employee_execution_coverage"
QUEUE = "xiaox_queue"
SYNC = "sync_backlog"
TITLES = {
    QUEUE: "核对小 X 阻塞及结果未知任务",
    SYNC: "核对双向同步积压和收件冲突",
    MAINTENANCE: "核对自维护原任务及缺失回执",
    STORAGE: "核对存储压力与回收效果",
    COVERAGE: "核对未取得真实履职回执的岗位",
}
TASKS = {
    QUEUE: "按原租户和任务权限核对原请求、审批、工具及业务回读。禁止重放未知操作或跨租户取数。",
    SYNC: "核对原节点配置、投递编号和对端应用回执。禁止猜测对端、重发、清队列或推进游标。",
    MAINTENANCE: "只读核对调度账本、原请求与执行回执。保留原任务身份，禁止重派、改写状态或用新任务顶替。",
    STORAGE: "只读核查原告警、实际空间与后续自维护结果。禁止删除文件、改动阈值或代写成功。",
    COVERAGE: "逐岗核对管理派工、子任务、业务效果与原结果。禁止代填证明或把演练计为实际交付。",
}


def _digest(data: Any) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _pending() -> dict[str, Any]:
    from modstore_server.maintenance_loop.store import _load_loop_memory

    memory = _load_loop_memory()
    pending = memory.get("pending_execution")
    if memory.get("execution_state_unavailable") or not isinstance(pending, dict):
        return {
            "checkpoint": "unavailable" if memory.get("execution_state_unavailable") else "absent"
        }
    step = pending.get("step")
    return {
        "checkpoint": (
            "awaiting_original_receipt" if not pending.get("task_id") else "original_task_bound"
        ),
        "step": step if step in ("code", "review", "qa") else "other",
        "binding_sha256": _digest(
            [pending.get(k) for k in ("user_id", "run_id", "request_id", "step")]
        ),
    }


def _scheduler(now: datetime) -> dict[str, dict[str, Any]]:
    from modstore_server.db.scheduler_ops import JobHealth, JobRun
    from modstore_server.models import get_session_factory

    result = {}
    with get_session_factory()() as db:
        rows = (
            db.query(JobHealth, JobRun)
            .join(JobRun, JobHealth.last_run_id == JobRun.id)
            .filter(JobHealth.job_id.in_((MAINTENANCE, STORAGE)))
            .all()
        )
        for job, run in rows:
            if (
                run.job_id != job.job_id
                or job.last_status != "failed"
                or run.status != "failed"
                or job.consecutive_failures < 1
                or not run.finished_at
                or job.last_started_at != run.started_at
                or not run.started_at
                or not now - timedelta(hours=26) <= run.started_at <= run.finished_at <= now
            ):
                continue
            data = {
                "job": job.job_id,
                "run_id": run.id,
                "failed_at": run.finished_at.replace(tzinfo=UTC).isoformat(),
                "consecutive_failures": job.consecutive_failures,
                "last_success": (
                    job.last_success_started_at.isoformat() if job.last_success_started_at else None
                ),
            }
            if job.job_id == MAINTENANCE and str(job.last_error_code).startswith(
                "self_maintenance_loop_daily_failed:waiting_reconciliation:"
            ):
                data.update(_pending(), reason="waiting_reconciliation")
            result[job.job_id] = data
    return result


def _coverage() -> dict[str, Any] | None:
    from modstore_server.db.scheduler_ops import JobHealth
    from modstore_server.duty_roster import all_planned_employee_ids
    from modstore_server.employee_execution_coverage import build_execution_coverage
    from modstore_server.models import get_session_factory

    # An empty database or an unconfigured employee scheduler isn't a measured gap.
    with get_session_factory()() as db:
        dispatch = db.get(JobHealth, "employee_autonomy_dispatch_loop")
        now = datetime.now(UTC).replace(tzinfo=None)
        if (
            not dispatch
            or not dispatch.last_success_started_at
            or not (now - timedelta(hours=1) <= dispatch.last_success_started_at <= now)
        ):
            return None
    planned = set(all_planned_employee_ids())
    if not planned:
        return None
    report = build_execution_coverage(
        planned=planned, assignment={}, window_hours=24, production_window_hours=24
    )
    missing = report["production_unproven_employee_ids"]
    if not missing or report["ok"] is not True:
        return None
    return {
        "job": COVERAGE,
        "planned": len(planned),
        "missing": sorted(missing),
        "window_hours": 24,
        "cutoff_utc": report["production_cutoff"],
        "source": "non_burn_in_metrics_only",
    }


def _project_fhd(data: dict[str, Any], sha: str | None, now: datetime) -> dict[str, dict[str, Any]]:
    if not sha or data.get("version") != 1 or data.get("source_sha") != sha:
        return {}
    stamp = datetime.fromisoformat(data["observed_at"])
    if not now - timedelta(minutes=10) <= stamp <= now:
        return {}
    counts = data["counts"]
    result = {}
    for kind, keys in ((QUEUE, ("unknown", "blocked")), (SYNC, ("pending", "failed", "conflicts"))):
        if not all(type(counts.get(k)) is int and 0 <= counts[k] < 2**63 for k in keys):
            return {}
        if any(counts[k] for k in keys):
            result[kind] = {
                "job": kind,
                "source_sha": sha,
                "observed_at": stamp.isoformat(),
                "counts": {k: counts[k] for k in keys},
            }
    return result


def _fhd() -> dict[str, dict[str, Any]]:
    from modstore_server.xiaoc_self_model import release_identity

    path = Path("/run/xcagi-operations/fhd.json")
    if not path.exists():
        return {}
    parent = path.parent.lstat()
    if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != 0 or parent.st_mode & 0o077:
        return {}
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)) as file:
        info = os.fstat(file.fileno())
        if (
            info.st_uid != 0
            or info.st_mode & 0o077
            or not stat.S_ISREG(info.st_mode)
            or info.st_size > 2048
        ):
            return {}
        data = json.loads(file.read(2049))
    return _project_fhd(data, release_identity()["git_sha"], datetime.now(UTC))


def observe() -> dict[str, dict[str, Any]]:
    # No external calls, raw ledger payloads, private errors or employee task text.
    try:
        observations = _scheduler(datetime.now(UTC).replace(tzinfo=None))
    except RECOVERABLE_ERRORS:
        observations = {}
    try:
        if coverage := _coverage():
            observations[COVERAGE] = coverage
    except RECOVERABLE_ERRORS:
        pass
    try:
        observations.update(_fhd())
    except RECOVERABLE_ERRORS:
        pass
    return observations


def _episode(item: dict[str, Any]) -> str:
    # Each outage is tracked once, not once per failed poll.
    return _digest(
        [
            item["job"],
            item.get("last_success"),
            item.get("binding_sha256"),
            item.get("missing"),
            item.get("source_sha"),
        ]
    )


def discover(
    state: dict[str, Any], observations: dict[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    if not observations or state.get("paused") or state.get("level", 0) < 4:
        return []
    existing = {goal["id"] for goal in state["goals"]}
    owner = state["owner_user_id"]
    goals: list[dict[str, Any]] = []
    for kind in TITLES:
        item = observations.get(kind)
        if not item or len(existing) + len(goals) >= 100:
            continue
        key = "xiaoc-ops-" + _digest([state["identity_id"], owner, _episode(item)])[:32]
        if key in existing:
            continue
        goals.append(
            {
                "id": key,
                "domain": "enterprise",
                "status": "proposed",
                "goal_kind": "diagnostic",
                "candidate_origin": ORIGIN,
                "candidate_owner_user_id": owner,
                "issue_key": kind,
                "title": TITLES[kind],
                "description": TASKS[kind],
                "observation": item,
                "evidence_refs": ["operations:" + _digest(item)],
                "blocked_reason": "awaiting_portfolio_approval",
            }
        )
    return goals


def still_current(
    goal: dict[str, Any], observations: dict[str, dict[str, Any]], owner: int
) -> bool:
    item = observations.get(goal["issue_key"])
    original = goal["observation"]
    return bool(
        item
        and goal.get("candidate_owner_user_id") == owner
        and _episode(item) == _episode(original)
        and item.get("counts") == original.get("counts")
        and item.get("checkpoint") == original.get("checkpoint")
        and item.get("reason") == original.get("reason")
        and goal.get("evidence_refs") == ["operations:" + _digest(original)]
        and item.get("run_id", 0) >= original.get("run_id", 0)
    )
