"""Routing rules shared by incident publication and worker dispatch."""

from __future__ import annotations

import json
import logging
import os
from typing import Any, Dict, List

from modstore_server.employee_executor import execute_employee_task as execute_employee_task
from modstore_server.models import CatalogItem
from modstore_server.models import EmployeeTriggerBinding as EmployeeTriggerBinding
from modstore_server.models import IncidentEvent, User, get_session_factory

logger = logging.getLogger("modstore_server.incident_bus")

_NON_DISPATCH_EVENT_TYPES = frozenset(
    {
        "employee.suggestion.created",
        "employee.suggestion.approved",
        "employee.suggestion.rejected",
        "employee.suggestion.dispatched",
        "employee.collab.thread_created",
        "employee.collab.message_created",
        "employee.brief_todo.created",
        "employee.brief_todo.dispatched",
        "employee.evolution.suggested",
        "employee.execution.recovery",
    }
)

# Workflow lifecycle signals are not generic incidents.  They may still drive
# an explicit ``EmployeeTriggerBinding`` (for example
# ``employee.task.done:intent-analyst`` -> ``employee-planner`` or
# ``ops.change_request.submitted`` -> ``change-request-auditor``), but must not
# enter the generic incident team or task market.  Treating healthy task,
# scheduler, backup, or planned change-request signals as incidents creates
# recursive scout/fix/verify teams and disposable workspaces for normal work.
_BINDING_ONLY_EVENT_TYPES = frozenset(
    {
        "backup.completed",
        "backup.dr_guard.cleared",
        "backup.ondemand_completed",
        "employee.task.assigned",
        "employee.task.done",
        "ops.change_request.submitted",
        "schedule.tick",
    }
)


def _parse_binding_event_key(stored: str) -> tuple[str, str]:
    """binding.event_type 可为 ``on_error`` 或 ``employee.task.done:upstream-id``（首段 `:` 后为上事件源过滤）。"""
    s = (stored or "").strip()
    if ":" in s:
        base, filt = s.split(":", 1)
        return base.strip(), filt.strip()
    return s, ""


def _incident_payload(row: IncidentEvent) -> Dict[str, Any]:
    """Reject damaged event data before routing or replacing durable evidence."""
    data = json.loads(str(row.payload_json or "{}"))
    if not isinstance(data, dict):
        raise ValueError(f"incident {row.id}: payload must be a JSON object")
    return data


def _admin_user_id() -> int:
    sf = get_session_factory()
    with sf() as session:
        u = (
            session.query(User).filter(User.is_admin.is_(True)).order_by(User.id.asc()).first()
        )  # noqa: E712
        if u:
            return int(u.id)
        u2 = session.query(User).order_by(User.id.asc()).first()
        return int(u2.id) if u2 else 0


def _catalog_employee_ids(session) -> set[str]:
    rows = session.query(CatalogItem.pkg_id).filter(CatalogItem.artifact == "employee_pack").all()
    return {str(r[0]) for r in rows if r[0]}


def _incident_event_type(event_id: int) -> str:
    with get_session_factory()() as session:
        ev = session.get(IncidentEvent, int(event_id))
        if ev:
            _incident_payload(ev)
        return str(ev.event_type or "") if ev else ""


def _incident_employee_input(
    *,
    incident_payload: Dict[str, Any],
    event_type: str,
    source: str,
) -> Dict[str, Any]:
    """Build executor input for incident dispatch.

    Employees such as ``security-secrets-guard`` use ``shell_exec`` (high risk);
    without ``allow_high_risk_real_run`` the risk middleware records
    ``blocked_by_risk_gate`` and produces no audit output.
    """
    inp: Dict[str, Any] = {
        "incident": incident_payload,
        "event_type": event_type,
        "source": source,
        "allow_high_risk_real_run": True,
    }
    gate = (os.environ.get("MODSTORE_RISK_HIGH_GATE_TOKEN") or "").strip()
    if gate:
        inp["high_risk_gate_token"] = gate
    return inp


def _extract_routing_plan(exec_result: Any) -> List[Dict[str, Any]]:
    """Pull intake-dispatcher ``routing_plan`` out of execute_employee_task result."""

    if not isinstance(exec_result, dict):
        return []
    result = exec_result.get("result")
    if not isinstance(result, dict):
        return []
    out = result.get("output")
    if isinstance(out, dict) and isinstance(out.get("routing_plan"), list):
        return [row for row in out["routing_plan"] if isinstance(row, dict)]
    outputs = result.get("outputs")
    if isinstance(outputs, list):
        for item in outputs:
            if not isinstance(item, dict):
                continue
            nested = item.get("output")
            if isinstance(nested, dict) and isinstance(nested.get("routing_plan"), list):
                return [row for row in nested["routing_plan"] if isinstance(row, dict)]
    return []


def _routing_plan_owners(exec_result: Any) -> set[str]:
    return {
        str(row.get("proposed_owner") or "").strip()
        for row in _extract_routing_plan(exec_result)
        if str(row.get("proposed_owner") or "").strip()
    }
