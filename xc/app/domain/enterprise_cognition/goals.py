"""Comparable operating metrics and their binding errors; no persistence or execution."""

from decimal import Decimal, InvalidOperation
from typing import Any

from app.utils.path_io.json_records import canonical_digest


class GoalBindingError(ValueError):
    """A goal lacks a comparable source or conflicts with an immutable binding."""


class GoalDispatchReceiptError(RuntimeError):
    """Dispatch outcome cannot be verified against the original task ledger."""


def metric_value(projection: dict[str, Any], metric: str, unit: str) -> Decimal:
    """Only compare a direct, finite authoritative value with an explicit unit."""
    if projection.get("freshness") != "fresh" or not projection.get("source_version"):
        raise GoalBindingError("entity_state_unavailable")
    state = projection.get("state")
    if not isinstance(state, dict):
        raise GoalBindingError("entity_state_unavailable")
    value = state.get(metric)
    if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)):
        raise GoalBindingError("metric_not_numeric")
    try:
        number = Decimal(str(value))
    except InvalidOperation as exc:
        raise GoalBindingError("metric_not_numeric") from exc
    if not number.is_finite():
        raise GoalBindingError("metric_not_finite")
    units = state.get("metric_units")
    declared = units.get(metric) if isinstance(units, dict) else None
    if metric.endswith("quantity"):
        declared = state.get("quantity_unit")
    elif metric.endswith("amount"):
        declared = state.get("currency")
    if not declared or declared != unit:
        raise GoalBindingError("metric_unit_unknown_or_mismatched")
    return number


def plan_identity(goal, request_id, message, context, prior_outcome_run_id, ai_cost_budget_units):
    """Preserve the original request digest for plans without optional inputs."""
    scope = [goal["tenant_id"], goal["actor_id"], goal["mod_id"], request_id]
    task_id = "enterprise_" + canonical_digest(scope)[:40]
    request = {
        "goal": goal["binding_sha256"],
        "message": message,
        "task_id": task_id,
        "parent_run_id": context.get("parent_run_id"),
        "parent_task_id": context.get("parent_task_id"),
    }
    if prior_outcome_run_id is not None:
        request["prior_outcome_run_id"] = prior_outcome_run_id
    if ai_cost_budget_units is not None:
        request["ai_cost_budget_units"] = ai_cost_budget_units
    return task_id, canonical_digest(request)


def write_denial(binding: dict) -> str | None:
    """A prior outcome can prompt review, never a second write against a met target."""
    goal = binding.get("goal") or {}
    if (goal.get("source") or {}).get("operating_signal"):
        return "operating_signal_review_is_read_only"
    if binding.get("prior_outcome"):
        current = metric_value(binding["baseline"], goal["metric"], goal["unit"])
        target = Decimal(str(goal["target"]))
        if current >= target if goal["direction"] == "increase" else current <= target:
            return "target_met_review_is_read_only"
    return None
