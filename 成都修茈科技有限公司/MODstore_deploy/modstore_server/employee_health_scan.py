# mypy: disable-error-code="assignment"
"""员工健康巡检 + 连续失败自动下架（断点 7）。

核心责任
========
1. 在最近 ``lookback_hours``（默认 24）的 ``EmployeeExecutionMetric`` 中
   找出失败次数 ≥ ``deactivate_threshold``（默认 8）的员工。
2. 把对应的 ``CatalogItem``（``artifact='employee_pack'`` + ``pkg_id``）
   ``is_active`` 置为 ``False``，并写入 ``EmployeeEvolutionRecord`` 留痕。
3. 给所有管理员发一条站内通知，附上失败次数与最近一条错误消息。
4. 失败但未达下架阈值的员工只发预警通知（每个员工每天至多一次，避免刷屏）。

启用方式
========
环境变量：
    MODSTORE_HEALTH_SCAN_ENABLED            = "1"  默认开
    MODSTORE_HEALTH_SCAN_LOOKBACK_HOURS     = "24"
    MODSTORE_HEALTH_SCAN_WARN_THRESHOLD     = "3"   连续失败 ≥ N 触发预警
    MODSTORE_HEALTH_SCAN_DEACTIVATE_THRESHOLD = "8" 连续失败 ≥ M 触发下架
    MODSTORE_HEALTH_SCAN_INTERVAL_MIN       = "30"  scheduler 周期（分钟）

调度入口由 ``workflow_scheduler.start_scheduler`` 注册，间隔通过上面的 INTERVAL_MIN 控制。
"""

from __future__ import annotations

import logging
import os
from datetime import UTC, datetime, timedelta
from typing import Any, Dict, List

from sqlalchemy import and_, func, or_

from modstore_server.llm_failure_classifier import (
    FAILURE_KIND_MODEL_UNSUPPORTED,
    FAILURE_KIND_QUOTA,
    FAILURE_KIND_ROLE_TIMEOUT,
    FAILURE_KIND_TRANSIENT,
)
from modstore_server.models import (
    CatalogItem,
    EmployeeEvolutionRecord,
    EmployeeExecutionMetric,
    Notification,
    User,
    get_session_factory,
)
from modstore_server.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)

_INFRA_FAILURE_KINDS = (
    FAILURE_KIND_QUOTA,
    FAILURE_KIND_TRANSIENT,
    FAILURE_KIND_ROLE_TIMEOUT,
    FAILURE_KIND_MODEL_UNSUPPORTED,
)
_INFRA_FAILURE_MARKERS = (
    "配额",
    "quota",
    "llm_calls",
    "429",
    "too many requests",
    "rate limit",
    "ratelimit",
    "limitation",
    "missing api key",
    "未配置",
    "para_api",
    "para api",
    "para_delegate",
    "blocked_no_online_para_device",
    "missing_para_api_base_or_device_id",
    "modstore_para_api_base",
    "modstore_para_device_id",
)
_LIFECYCLE_TASK_MARKERS = (
    "event=employee.evolution.",
    "event=employee.suggestion.",
    "event=employee.collab.",
    "event=employee.brief_todo.",
    "event=employee.execution.recovery",
    "employee_health",
)
_PARA_DELEGATE_EMPLOYEES = (
    "vibe-coding-maintainer",
    "change-request-auditor",
    "test-qa-runner",
)
_GENERIC_HANDLER_FAILURE = "one or more handlers returned ok=false"


def _flag(name: str, default: str = "1") -> bool:
    return (os.environ.get(name, default) or "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)) or default)
    except ValueError:
        return default


def _get_admin_user_ids() -> List[int]:
    sf = get_session_factory()
    with sf() as session:
        rows = session.query(User.id).filter(User.is_admin.is_(True)).all()
        return [int(r[0]) for r in rows if r and r[0]]


def _notification_cooldown_hours() -> int:
    """Bound repeated alerts even when the scanner runs every few minutes."""

    return max(1, min(_int_env("MODSTORE_HEALTH_SCAN_NOTIFY_COOLDOWN_HOURS", 24), 168))


def _notify_admins(title: str, content: str, *, kind: str, payload: Dict[str, Any]) -> None:
    try:
        from modstore_server.notification_service import (
            NotificationType,
            create_notification,
        )

        notif_type = NotificationType.SYSTEM if kind != "deactivated" else NotificationType.SYSTEM
        admin_ids = _get_admin_user_ids()
        if not admin_ids:
            return

        # The scheduler runs every 30 minutes.  The old implementation emitted
        # the same alert for every admin on every scan even though the contract
        # says "once per employee per day".  Resolve all recent recipients in
        # one query, then write only missing rows.
        cutoff = datetime.now(UTC) - timedelta(hours=_notification_cooldown_hours())
        sf = get_session_factory()
        with sf() as session:
            recently_notified = {
                int(row[0])
                for row in session.query(Notification.user_id)
                .filter(
                    Notification.user_id.in_(admin_ids),
                    Notification.kind == notif_type.value,
                    Notification.title == title,
                    Notification.created_at >= cutoff,
                )
                .distinct()
                .all()
                if row and row[0]
            }

        for uid in admin_ids:
            if uid in recently_notified:
                continue
            try:
                create_notification(
                    user_id=int(uid),
                    notification_type=notif_type,
                    title=title,
                    content=content,
                    data=payload,
                )
            except RECOVERABLE_ERRORS:
                logger.debug("admin notify failed uid=%s", uid, exc_info=True)
    except RECOVERABLE_ERRORS:
        logger.debug("notification_service unavailable", exc_info=True)


def _deactivate_catalog_employee(employee_id: str) -> bool:
    """把 catalog 里 pkg_id == employee_id 的员工包置为不可用。

    当前 catalog schema 没有 ``is_active`` 字段；老逻辑直接访问该字段会让
    health scan 崩掉。这里兼容两种 schema：有 is_active 就置 False，否则用
    compliance_status/delist_reason 表达下架。
    """
    sf = get_session_factory()
    with sf() as session:
        # 只自动停用当前公开在售的员工；草稿/未上架包的测试失败不应改写下架状态
        query = session.query(CatalogItem).filter(
            CatalogItem.artifact == "employee_pack",
            CatalogItem.pkg_id == str(employee_id),
            CatalogItem.is_public.is_(True),
        )
        if hasattr(CatalogItem, "is_active"):
            query = query.filter(CatalogItem.is_active.is_(True))
        rows = query.all()
        if not rows:
            return False
        for r in rows:
            if hasattr(r, "is_active"):
                r.is_active = False
            if hasattr(r, "is_public"):
                r.is_public = False
            if hasattr(r, "compliance_status"):
                r.compliance_status = "delisted"
            if hasattr(r, "delist_reason"):
                r.delist_reason = "employee_health_auto_deactivated"
        session.commit()
        return True


def _record_runtime_policy(
    *,
    employee_id: str,
    fail_count: int,
    lookback_hours: int,
    severity: str,
) -> None:
    try:
        from modstore_server.employee_runtime_policy import record_employee_degradation

        record_employee_degradation(
            employee_id=employee_id,
            fail_count=fail_count,
            lookback_hours=lookback_hours,
            reason="employee_health_scan_failure_rate",
            severity=severity,
        )
    except RECOVERABLE_ERRORS:
        logger.debug("employee runtime policy update failed")


def _record_evolution(
    *,
    employee_id: str,
    fail_count: int,
    lookback_hours: int,
    status: str,
    explanation: str,
) -> bool:
    try:
        sf = get_session_factory()
        with sf() as session:
            cooldown_min = max(5, _int_env("MODSTORE_HEALTH_SCAN_EVOLUTION_COOLDOWN_MIN", 360))
            cutoff = datetime.now(UTC) - timedelta(minutes=cooldown_min)
            existing = (
                session.query(EmployeeEvolutionRecord.id)
                .filter(
                    EmployeeEvolutionRecord.employee_id == employee_id,
                    EmployeeEvolutionRecord.status == status,
                    EmployeeEvolutionRecord.triggered_by == "employee_health_scan",
                    EmployeeEvolutionRecord.created_at >= cutoff,
                )
                .first()
            )
            if existing is not None:
                return False
            session.add(
                EmployeeEvolutionRecord(
                    employee_id=employee_id,
                    failure_count=int(fail_count or 0),
                    lookback_hours=int(lookback_hours or 0),
                    status=status,
                    prompt_before="",
                    prompt_after="runtime_policy_override",
                    diff_explanation=explanation[:4000],
                    triggered_by="employee_health_scan",
                )
            )
            session.commit()
            return True
    except RECOVERABLE_ERRORS:
        logger.debug("employee evolution record failed")
        return False


def run_health_scan(
    *,
    lookback_hours: int = 0,
    warn_threshold: int = 0,
    deactivate_threshold: int = 0,
    notify: bool = True,
) -> Dict[str, Any]:
    """主入口：扫描最近窗口、统计失败次数、按阈值预警/下架。

    返回结构：
        {
          "ok": bool,
          "scanned": int,                    # 命中预警的员工数
          "warned": [...],                   # 仅预警的员工
          "deactivated": [...],              # 触发下架的员工
          "skipped_no_catalog": [...],
        }
    """
    if not _flag("MODSTORE_HEALTH_SCAN_ENABLED", "1"):
        return {"ok": True, "enabled": False, "scanned": 0}

    lookback_hours = (
        lookback_hours
        if lookback_hours > 0
        else _int_env("MODSTORE_HEALTH_SCAN_LOOKBACK_HOURS", 24)
    )
    warn_threshold = (
        warn_threshold if warn_threshold > 0 else _int_env("MODSTORE_HEALTH_SCAN_WARN_THRESHOLD", 3)
    )
    deactivate_threshold = (
        deactivate_threshold
        if deactivate_threshold > 0
        else _int_env("MODSTORE_HEALTH_SCAN_DEACTIVATE_THRESHOLD", 8)
    )
    if deactivate_threshold < warn_threshold:
        deactivate_threshold = warn_threshold + 1

    cutoff = datetime.now(UTC) - timedelta(hours=max(1, lookback_hours))
    sf = get_session_factory()
    with sf() as session:
        err_col = func.coalesce(EmployeeExecutionMetric.error, "")
        task_col = func.lower(func.coalesce(EmployeeExecutionMetric.task, ""))
        rows = session.query(
            EmployeeExecutionMetric.employee_id,
            func.count(EmployeeExecutionMetric.id).label("fail_count"),
            func.max(EmployeeExecutionMetric.created_at).label("last_at"),
        ).filter(
            EmployeeExecutionMetric.created_at >= cutoff,
            EmployeeExecutionMetric.status != "success",
            or_(
                EmployeeExecutionMetric.failure_kind.is_(None),
                ~EmployeeExecutionMetric.failure_kind.in_(_INFRA_FAILURE_KINDS),
            ),
        )
        for marker in _INFRA_FAILURE_MARKERS:
            rows = rows.filter(~err_col.ilike(f"%{marker}%"))
        for marker in _LIFECYCLE_TASK_MARKERS:
            rows = rows.filter(~task_col.like(f"%{marker}%"))
        rows = rows.filter(
            ~and_(
                EmployeeExecutionMetric.employee_id.in_(_PARA_DELEGATE_EMPLOYEES),
                func.lower(err_col) == _GENERIC_HANDLER_FAILURE,
            )
        )
        rows = (
            rows.group_by(EmployeeExecutionMetric.employee_id)
            .order_by(func.count(EmployeeExecutionMetric.id).desc())
            .all()
        )

    warned: List[Dict[str, Any]] = []
    deactivated: List[Dict[str, Any]] = []
    skipped_no_catalog: List[str] = []

    for r in rows:
        eid = str(r[0] or "").strip()
        fail_count = int(r[1] or 0)
        last_at = r[2]
        if not eid or fail_count < warn_threshold:
            continue
        last_iso = last_at.isoformat() if last_at else ""
        record = {
            "employee_id": eid,
            "fail_count": fail_count,
            "last_failure_at": last_iso,
        }

        if fail_count >= deactivate_threshold:
            ok_deact = _deactivate_catalog_employee(eid)
            _record_runtime_policy(
                employee_id=eid,
                fail_count=fail_count,
                lookback_hours=lookback_hours,
                severity="deactivate",
            )
            if not ok_deact:
                skipped_no_catalog.append(eid)
                logger.info(
                    "health_scan: employee %s exceeded threshold %d but no active catalog row",
                    eid,
                    deactivate_threshold,
                )
                continue
            _record_evolution(
                employee_id=eid,
                fail_count=fail_count,
                lookback_hours=lookback_hours,
                status="auto_degraded",
                explanation="Failure count reached deactivate threshold; catalog delisted and runtime policy forced conservative fallback.",
            )
            deactivated.append(record)
            if notify:
                _notify_admins(
                    title=f"AI 员工自动下架：{eid}",
                    content=(
                        f"员工 {eid} 在最近 {lookback_hours} 小时连续失败 {fail_count} 次，"
                        f"已自动置为不可用（is_active=False）。请检查 prompt / 工具配置后重新上架。"
                    ),
                    kind="deactivated",
                    payload={
                        "event": "employee_health.deactivated",
                        **record,
                        "deactivate_threshold": deactivate_threshold,
                        "lookback_hours": lookback_hours,
                    },
                )
        else:
            warned.append(record)
            _record_runtime_policy(
                employee_id=eid,
                fail_count=fail_count,
                lookback_hours=lookback_hours,
                severity="warn",
            )
            _record_evolution(
                employee_id=eid,
                fail_count=fail_count,
                lookback_hours=lookback_hours,
                status="auto_degraded",
                explanation="Failure count reached warning threshold; runtime policy lowered temperature and reduced max tokens.",
            )
            if notify:
                _notify_admins(
                    title=f"AI 员工失败预警：{eid}",
                    content=(
                        f"员工 {eid} 在最近 {lookback_hours} 小时失败 {fail_count} 次，"
                        f"未达下架阈值（{deactivate_threshold}）。建议核对最近的执行日志。"
                    ),
                    kind="warning",
                    payload={
                        "event": "employee_health.warning",
                        **record,
                        "warn_threshold": warn_threshold,
                        "deactivate_threshold": deactivate_threshold,
                        "lookback_hours": lookback_hours,
                    },
                )

    out = {
        "ok": True,
        "enabled": True,
        "scanned": len(warned) + len(deactivated),
        "warned": warned,
        "deactivated": deactivated,
        "skipped_no_catalog": skipped_no_catalog,
        "lookback_hours": lookback_hours,
        "warn_threshold": warn_threshold,
        "deactivate_threshold": deactivate_threshold,
    }
    logger.info(
        "health_scan: scanned=%d warned=%d deactivated=%d skipped=%d",
        out["scanned"],
        len(warned),
        len(deactivated),
        len(skipped_no_catalog),
    )
    return out


__all__ = ["run_health_scan"]
