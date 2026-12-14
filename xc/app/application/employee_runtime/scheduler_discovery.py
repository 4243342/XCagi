"""Manifest discovery and SQL candidate discovery for employee scheduler jobs."""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.utils.operational_errors import RECOVERABLE_ERRORS

if TYPE_CHECKING:
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.employee_runtime.scheduler import EmployeeCronJob
logger = logging.getLogger(__name__)


def _facade() -> Any:
    from app.application.employee_runtime import scheduler

    return scheduler


def _configured_jobs() -> dict[str, EmployeeCronJob]:
    """环境变量配置的 daily-orchestrator job（向后兼容）。"""
    from app.mod_sdk.product_plane import automatic_employee_runtime_enabled

    if not automatic_employee_runtime_enabled():
        return {}
    tz = _facade()._timezone()
    now = datetime.now(tz)
    automation_enabled = automatic_employee_runtime_enabled()
    auto_enabled = automation_enabled and _facade()._auto_cron_enabled()
    daily_enabled = automation_enabled and _facade()._truthy(
        os.environ.get("MODSTORE_DAILY_ORCHESTRATOR_ENABLED"), default=True
    )
    hour = _facade()._int_env("MODSTORE_DAILY_ORCHESTRATOR_HOUR", 8, minimum=0, maximum=23)
    minute = _facade()._int_env("MODSTORE_DAILY_ORCHESTRATOR_MINUTE", 15, minimum=0, maximum=59)
    max_retries = _facade()._int_env("MODSTORE_EMPLOYEE_CRON_MAX_RETRIES", 0, minimum=0, maximum=5)
    task = str(
        os.environ.get("MODSTORE_DAILY_ORCHESTRATOR_TASK")
        or "每日定时：在独立分支上做最小修复，并把写操作提交到审批队列。"
    )
    job = _facade().EmployeeCronJob(
        job_id="daily-orchestrator",
        employee_id="daily-orchestrator",
        task=task,
        schedule="daily",
        hour=hour,
        minute=minute,
        timezone=str(tz.key),
        enabled=auto_enabled and daily_enabled,
        max_retries=max_retries,
        source="env",
    )
    if job.enabled:
        job.next_run_at = _facade()._initial_daily_run(now, hour, minute)
    return {job.job_id: job}


def _employees_root() -> Path | None:
    """定位 _employees 目录：优先环境变量，其次 mod_manager，最后常见路径。"""
    env_root = os.environ.get("MODSTORE_EMPLOYEES_ROOT", "").strip()
    if env_root:
        p = Path(env_root)
        if p.is_dir():
            return p
    try:
        from app.infrastructure.mods.mod_manager import get_mod_manager

        mgr = get_mod_manager()
        roots: list[str] = []
        try:
            roots = list(mgr.all_mods_roots() or [])
        except RECOVERABLE_ERRORS:
            pass
        if not roots:
            primary = getattr(mgr, "mods_root", None)
            if primary:
                roots = [primary]
        for mods_root in roots:
            if not mods_root:
                continue
            cand = Path(mods_root) / "_employees"
            if cand.is_dir():
                return cand
    except RECOVERABLE_ERRORS:
        pass
    return None


def _parse_manifest_schedule(manifest: dict[str, Any]) -> dict[str, Any] | None:
    """解析 manifest 的 employee_config_v2.metadata.schedule 声明。

    schedule 格式::
        {"enabled": true, "hour": 9, "minute": 0,
         "task": "...", "max_retries": 2, "weekdays": [1, 2, 3, 4, 5],
         "timezone": "Asia/Tokyo"}

    可用 monthdays: [1, 15] 代替 weekdays，短月缺失的日期跳过。
    timezone 省略时沿用宿主时区，显式非法 IANA 名称拒绝该包。
    未声明 schedule 或 enabled=false 返回 None。
    """
    if not isinstance(manifest, dict):
        return None
    v2 = manifest.get("employee_config_v2")
    if not isinstance(v2, dict):
        return None
    metadata = v2.get("metadata")
    if not isinstance(metadata, dict):
        return None
    schedule = metadata.get("schedule")
    if not isinstance(schedule, dict):
        return None
    if not _facade()._truthy(schedule.get("enabled"), default=False):
        return None
    return schedule


def _job_from_manifest(
    employee_id: str, manifest: dict[str, Any], tz: ZoneInfo
) -> EmployeeCronJob | None:
    """从 manifest 构造 EmployeeCronJob，无 schedule 声明返回 None。"""
    schedule = _facade()._parse_manifest_schedule(manifest)
    if schedule is None:
        return None
    if "timezone" in schedule:
        name = schedule["timezone"]
        if not isinstance(name, str) or not name or len(name) > 128 or name != name.strip():
            raise ValueError("invalid employee schedule timezone")
        try:
            tz = ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError, UnicodeError) as exc:
            raise ValueError("invalid employee schedule timezone") from exc
    hour = int(schedule.get("hour", 8) if schedule.get("hour") is not None else 8)
    minute = int(schedule.get("minute", 0) if schedule.get("minute") is not None else 0)
    hour = max(0, min(23, hour))
    minute = max(0, min(59, minute))
    default_task = "每月定时执行" if "monthdays" in schedule else "每日定时执行"
    task = str(schedule.get("task") or manifest.get("description") or f"{default_task} {employee_id}")
    max_retries = max(0, min(5, int(schedule.get("max_retries") or 0)))
    depends_on_raw = manifest.get("depends_on")
    depends_on = (
        [str(x).strip() for x in depends_on_raw if str(x).strip()]
        if isinstance(depends_on_raw, list)
        else []
    )
    schedule_dependencies = schedule.get("depends_on", [])
    if not isinstance(schedule_dependencies, list) or any(
        not isinstance(item, str) or not item.strip() for item in schedule_dependencies
    ):
        raise ValueError("invalid scheduled employee dependencies")
    monthdays = schedule.get("monthdays", [])
    if "monthdays" in schedule and (
        "weekdays" in schedule or not isinstance(monthdays, list)
        or not 1 <= len(monthdays) <= 31
        or any(type(day) is not int or not 1 <= day <= 31 for day in monthdays)
        or len(set(monthdays)) != len(monthdays)
    ):
        raise ValueError("invalid employee schedule monthdays")
    weekdays = schedule.get("weekdays", list(_facade().DAILY_WEEKDAYS))
    if (
        not isinstance(weekdays, list)
        or not weekdays
        or any(type(day) is not int or not 1 <= day <= 7 for day in weekdays)
        or len(set(weekdays)) != len(weekdays)
    ):
        raise ValueError("invalid employee schedule weekdays")
    now = datetime.now(tz)
    job = _facade().EmployeeCronJob(
        job_id=employee_id,
        employee_id=employee_id,
        task=task,
        schedule="monthly" if monthdays else "daily",
        hour=hour,
        minute=minute,
        timezone=str(tz.key),
        enabled=True,
        max_retries=max_retries,
        source="manifest",
        depends_on=depends_on,
        schedule_depends_on=list(dict.fromkeys(item.strip() for item in schedule_dependencies)),
        weekdays=() if monthdays else tuple(sorted(weekdays)),
        monthdays=tuple(sorted(monthdays)),
        timezone_explicit="timezone" in schedule,
    )
    # Validate every plan digest inside the per-pack error boundary.
    _ = job.schedule_rule
    if monthdays:
        _ = job.monthly_rule
    job.next_run_at = _facade()._initial_scheduled_run(now, hour, minute, job.weekdays, job.monthdays)
    return cast("EmployeeCronJob", job)


def _discover_manifest_jobs() -> dict[str, EmployeeCronJob]:
    """扫描 _employees 目录，加载所有声明了 schedule 的员工 job。"""
    from app.mod_sdk.product_plane import (
        automatic_employee_runtime_enabled,
        employee_pack_allowed_in_runtime,
    )

    if not automatic_employee_runtime_enabled() or not _facade()._auto_cron_enabled():
        return {}
    root = _facade()._employees_root()
    if root is None:
        return {}
    tz = _facade()._timezone()
    jobs: dict[str, EmployeeCronJob] = {}
    for child in root.iterdir():
        if not child.is_dir():
            continue
        manifest_path = child / "manifest.json"
        if not manifest_path.is_file():
            continue
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            # JSONDecodeError and UnicodeError are ValueError subclasses.
            logger.warning("invalid employee manifest skipped pack=%s", child.name)
            continue
        if not isinstance(data, dict):
            continue
        employee_id = str(data.get("id") or child.name).strip()
        if not employee_id or not employee_pack_allowed_in_runtime(child.name, data):
            continue
        if employee_id == "daily-orchestrator":
            continue
        try:
            # JSON can decode lone surrogate code points from ASCII escapes.
            # Reject the invalid identity instead of normalizing it into another one.
            employee_id.encode("utf-8")
            per_emp_flag = os.environ.get(
                f"MODSTORE_EMPLOYEE_CRON_{employee_id.upper().replace('-', '_')}_ENABLED"
            )
        except UnicodeError:
            logger.warning("invalid employee identity skipped pack=%s", child.name)
            continue
        if per_emp_flag is not None and (not _facade()._truthy(per_emp_flag, default=True)):
            continue
        try:
            job = _facade()._job_from_manifest(employee_id, data, tz)
        except (TypeError, ValueError, OverflowError):
            logger.warning("invalid employee schedule skipped employee_id=%s", employee_id)
            continue
        if job is not None:
            jobs[employee_id] = job
    return jobs


@dataclass
class CronDiscoveryCandidates:
    repository: SQLAlchemyAgentRunRepository
    registrations: list[int] = field(default_factory=list)
    tasks: list[int] = field(default_factory=list)


def discover_due_candidates(job_ids, repository) -> dict[str, CronDiscoveryCandidates]:
    """Scan the batch once. Retain SQL row IDs only; reload and authorize at admission."""
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.employee_runtime.scheduler_canonical import (
        _REGISTRATION_KEY,
        SOURCE,
        _registration_payload,
    )
    from app.db.cron_discovery_index import indexed_due_candidates
    from app.db.models import UserPreference
    from app.db.models.agent import AgentRunRecord, AgentTaskRecord

    if len(job_ids) < 2 or not isinstance(repository, SQLAlchemyAgentRunRepository):
        return {}
    due = {job_id: CronDiscoveryCandidates(repository) for job_id in job_ids}
    with repository.transaction(read_only=True) as db:
        registrations = db.query(UserPreference).filter_by(preference_key=_REGISTRATION_KEY)
        for row in registrations.yield_per(100):
            key = _registration_payload(row).get("job_id")
            if isinstance(key, str) and key in due:
                due[key].registrations.append(row.id)

        source = AgentRunRecord.payload_json
        records = (
            db.query(AgentTaskRecord.id)
            .join(AgentRunRecord, AgentRunRecord.run_id == AgentTaskRecord.active_run_id)
            .filter(AgentTaskRecord.source == SOURCE)
        )
        projection = indexed_due_candidates(db, due)
        if projection is None:
            projection = _candidate_job_keys(db, records, source)
        for task_pk, value in projection:
            if value is None:
                # Unknown or old encodings use the same full decoder as a single job.
                for candidates in due.values():
                    candidates.tasks.append(task_pk)
            elif isinstance(value, str) and value in due:
                due[value].tasks.append(task_pk)
    return due


def _candidate_job_keys(db, records, source):
    from sqlalchemy import case, cast, func, select
    from sqlalchemy.dialects.postgresql import JSON
    from sqlalchemy.exc import DataError

    dialect = db.get_bind().dialect.name
    if dialect == "sqlite":
        value = case((func.json_valid(source) == 1, source), else_="{}")
        for key in ("metadata", "cron_occurrence", "job_id"):
            entries = func.json_each(value).table_valued("key", "value", "type", "id")
            member = entries.c.value if key == "job_id" else case(
                (entries.c.type == "object", entries.c.value), else_="{}"
            )
            # json.loads uses the last duplicate member. json_extract chooses the first.
            value = (select(member).where(entries.c.key == key).order_by(entries.c.id.desc())
                     .limit(1).correlate(source.class_).scalar_subquery())
        yield from records.add_columns(value).yield_per(100)
        return
    if dialect == "postgresql":
        value = cast(source, JSON)[("metadata", "cron_occurrence", "job_id")].astext
        try:
            # Buffer only projection IDs until parsing succeeds. If a legacy row
            # is not valid PostgreSQL JSON, roll back this statement and reread normally.
            with db.begin_nested():
                projected = records.add_columns(value).all()
        except DataError:
            pass
        else:
            yield from projected
            return
    for task_pk, payload in records.add_columns(source).yield_per(100):
        try:
            data = json.loads(payload)
            metadata = data.get("metadata") if isinstance(data, dict) else None
            occurrence = metadata.get("cron_occurrence") if isinstance(metadata, dict) else None
            value = occurrence.get("job_id") if isinstance(occurrence, dict) else None
        except (TypeError, ValueError, OverflowError, RecursionError):
            value = None
        yield task_pk, value


def _candidate_rows(query, column, ids):
    if ids is None:
        yield from query.yield_per(100)
        return
    for start in range(0, len(ids), 400):
        chunk = ids[start:start + 400]
        matched = query.filter(column.in_(chunk))
        # A small, already bounded lookup fits one fetch. On PostgreSQL a
        # server-side cursor adds declaration/fetch/close round trips per job.
        yield from matched.all() if len(chunk) <= 100 else matched.yield_per(100)
