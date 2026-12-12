"""Employee evidence projection for the founder-autonomy live summary."""

from __future__ import annotations

from typing import Any, Mapping

from app.utils.scalars import coerce_float as _as_float
from app.utils.scalars import coerce_int as _as_int


def _distinct_ids(value: Any, count: int) -> set[str] | None:
    if not isinstance(value, list) or len(value) != count:
        return None
    if any(not isinstance(item, str) or not item or item.strip() != item for item in value):
        return None
    ids = set(value)
    return ids if len(ids) == count else None


def employee_workforce_gates(
    coverage: Mapping[str, Any], local_ids: Any
) -> tuple[bool, bool, bool]:
    """Cross-check MODstore staffing, capability and production flags against the same roster."""

    # Live responses include roster identities. Preserve historical aggregate-only snapshots.
    has_roster = local_ids is not None or "planned_employee_ids" in coverage
    planned = coverage.get("planned_count")
    shells = coverage.get("shell_count")
    invalid = coverage.get("invalid_handler_count", None if has_roster else 0)
    if (
        type(planned) is not int
        or planned <= 0
        or coverage.get("ok", not has_roster) is not True
        or coverage.get("success", True) is not True
        or coverage.get("error")
        or type(shells) is not int
        or shells != 0
        or type(invalid) is not int
        or invalid != 0
    ):
        return False, False, False

    roster = None
    if has_roster:
        roster = _distinct_ids(coverage.get("planned_employee_ids"), planned)
        if roster is None or (
            local_ids is not None and _distinct_ids(local_ids, planned) != roster
        ):
            return False, False, False

    def meets(count_key: str, ids_key: str, required_key: str, percent: int) -> bool:
        # Match the source's ceil thresholds, including 12 of 12 at 95%.
        minimum = (planned * percent + 99) // 100
        required = coverage.get(required_key, minimum)
        count = coverage.get(count_key)
        if (
            type(count) is not int
            or type(required) is not int
            or not minimum <= required <= count <= planned
        ):
            return False
        if roster is None:
            return True
        ids = _distinct_ids(coverage.get(ids_key), count)
        return ids is not None and ids <= roster

    assigned = meets("assigned_count", "assigned_employee_ids", "assignment_required_count", 95)
    capable = (
        assigned
        and coverage.get("workforce_ready") is True
        and meets("proven_count", "employee_ids", "proof_required_count", 80)
    )
    production = (
        assigned
        and coverage.get("production_workforce_ready") is True
        and meets(
            "production_proven_count",
            "production_employee_ids",
            "production_proof_required_count",
            80,
        )
    )
    return assigned, capable, production


def build_employee_live_summary(
    employee_capability: Mapping[str, Any],
    facts: Mapping[str, Any],
) -> dict[str, Any]:
    """Return capability, burn-in, and production-duty evidence without relabeling."""

    return {
        "planned_employees": _as_int(facts.get("planned")),
        "registered_employees": _as_int(facts.get("registered")),
        "assigned_employees": _as_int(facts.get("assigned_employees")),
        "proven_employees": _as_int(facts.get("proven_employees")),
        "burn_in_proven_employees": _as_int(facts.get("burn_in_proven_employees")),
        "production_proven_employees": _as_int(facts.get("production_proven_employees")),
        "shell_employees": _as_int(facts.get("shell_employees")),
        "employee_workforce_ready": bool(facts.get("workforce_ready")),
        "employee_production_workforce_ready": bool(facts.get("production_workforce_ready")),
        "employee_assignment_ratio": _as_float(employee_capability.get("assignment_ratio")),
        "employee_proof_ratio": _as_float(employee_capability.get("proof_ratio")),
        "employee_burn_in_proof_ratio": _as_float(employee_capability.get("burn_in_proof_ratio")),
        "employee_production_proof_ratio": _as_float(
            employee_capability.get("production_proof_ratio")
        ),
        "employee_production_window_hours": _as_int(
            employee_capability.get("production_window_hours")
        ),
        "platform_llm": (
            dict(employee_capability.get("platform_llm") or {})
            if isinstance(employee_capability.get("platform_llm"), dict)
            else {}
        ),
    }


__all__ = ["build_employee_live_summary", "employee_workforce_gates"]
