# mypy: disable-error-code="arg-type"
"""Employee receipt coverage with explicit capability/production semantics."""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func

from modstore_server.models import EmployeeExecutionMetric, get_session_factory

_BURN_IN_TASK_PREFIX = "[duty-burn-in:"
_SUCCESS_STATUSES = ("success", "completed")


def _roster_receipts(rows: list[tuple[Any, Any]], planned: set[str]) -> list[dict[str, str]]:
    receipts = [
        {"employee_id": str(employee_id), "latest_success_at": created_at.isoformat()}
        for employee_id, created_at in rows
        if str(employee_id or "") in planned and created_at is not None
    ]
    receipts.sort(key=lambda item: item["employee_id"])
    return receipts


def build_execution_coverage(
    *,
    planned: set[str],
    assignment: dict[str, Any],
    window_hours: int,
    production_window_hours: int,
) -> dict[str, Any]:
    """Separate safe burn-in capability from non-burn-in production duty."""

    now = datetime.now(UTC).replace(tzinfo=None)
    cutoff = now - timedelta(hours=window_hours)
    production_cutoff = now - timedelta(hours=production_window_hours)
    sf = get_session_factory()
    with sf() as session:
        # A metric defaults to success and an empty task. Only named work
        # supplies evidence. Normalize label padding before classifying a
        # burn-in so SQLite and PostgreSQL agree on production exclusions.
        padding = " \t\r\n\v\f\u00a0\u3000"
        trim = func.btrim if session.get_bind().dialect.name == "postgresql" else func.trim
        task = trim(EmployeeExecutionMetric.task, padding)
        is_burn_in = func.lower(task).like(f"{_BURN_IN_TASK_PREFIX}%")
        metric = EmployeeExecutionMetric
        named = (
            session.query(metric.employee_id, func.max(metric.created_at))
            .filter(
                metric.status.in_(_SUCCESS_STATUSES), task != "", metric.employee_id.in_(planned)
            )
            .group_by(metric.employee_id)
        )
        recent = named.filter(metric.created_at.between(cutoff, now))
        production = named.filter(metric.created_at.between(production_cutoff, now), ~is_burn_in)
        receipts = _roster_receipts(recent.all(), planned)
        burn_in_receipts = _roster_receipts(recent.filter(is_burn_in).all(), planned)
        production_receipts = _roster_receipts(production.all(), planned)

    receipt_ids = {item["employee_id"] for item in receipts}
    burn_in_receipt_ids = {item["employee_id"] for item in burn_in_receipts}
    production_receipt_ids = {item["employee_id"] for item in production_receipts}
    planned_count = len(planned)
    assigned_required = math.ceil(planned_count * 0.95) if planned_count else 0
    proven_required = math.ceil(planned_count * 0.80) if planned_count else 0

    def ratio(count: int) -> float:
        return round(count / planned_count, 4) if planned_count else 0.0

    def _ready(proven_count: int) -> bool:
        return bool(planned_count) and all(
            (
                int(assignment.get("assigned_count") or 0) >= assigned_required,
                proven_count >= proven_required,
                int(assignment.get("shell_count") or 0) == 0,
                int(assignment.get("invalid_handler_count") or 0) == 0,
            )
        )

    from modstore_server.services.llm import resolve_platform_bench_llm

    bench_provider, bench_model = resolve_platform_bench_llm()
    return {
        "ok": True,
        "window_hours": window_hours,
        "cutoff": cutoff.isoformat(),
        "production_window_hours": production_window_hours,
        "production_cutoff": production_cutoff.isoformat(),
        "planned_count": planned_count,
        **assignment,
        "proven_count": len(receipts),
        "burn_in_proven_count": len(burn_in_receipts),
        "production_proven_count": len(production_receipts),
        "assignment_required_count": assigned_required,
        "proof_required_count": proven_required,
        "production_proof_required_count": proven_required,
        "assignment_ratio": ratio(int(assignment.get("assigned_count") or 0)),
        "proof_ratio": ratio(len(receipts)),
        "burn_in_proof_ratio": ratio(len(burn_in_receipts)),
        "production_proof_ratio": ratio(len(production_receipts)),
        "workforce_ready": _ready(len(receipts)),
        "production_workforce_ready": _ready(len(production_receipts)),
        "receipt_policy": {
            "capability": "successful roster receipt within window_hours; may include burn-in",
            "burn_in": f"task starts with {_BURN_IN_TASK_PREFIX}",
            "production": "successful roster receipt excluding duty burn-in task markers",
        },
        "planned_employee_ids": sorted(planned),
        "unproven_employee_ids": sorted(planned - receipt_ids),
        "burn_in_unproven_employee_ids": sorted(planned - burn_in_receipt_ids),
        "production_unproven_employee_ids": sorted(planned - production_receipt_ids),
        "employee_ids": [item["employee_id"] for item in receipts],
        "receipts": receipts,
        "burn_in_employee_ids": [item["employee_id"] for item in burn_in_receipts],
        "burn_in_receipts": burn_in_receipts,
        "production_employee_ids": [item["employee_id"] for item in production_receipts],
        "production_receipts": production_receipts,
        "platform_llm": {
            "configured": bool(bench_provider and bench_model),
            "provider": bench_provider,
            "model": bench_model,
        },
    }


__all__ = ["build_execution_coverage"]
