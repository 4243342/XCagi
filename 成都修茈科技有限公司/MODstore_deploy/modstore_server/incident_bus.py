# mypy: disable-error-code="assignment"
"""incident-bus：事件入队并按 EmployeeTriggerBinding 派发员工任务。"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
from pathlib import Path
from typing import Any, Dict

from modstore_server.customer_issue_intake import _persist_incident
from modstore_server.incident_dispatch import (
    _dispatch_incident_body as _dispatch_incident_body,
)
from modstore_server.incident_dispatch import (
    _dispatch_intake_routing_plan as _dispatch_intake_routing_plan,
)
from modstore_server.incident_routing import (
    _BINDING_ONLY_EVENT_TYPES as _BINDING_ONLY_EVENT_TYPES,
)
from modstore_server.incident_routing import (
    _NON_DISPATCH_EVENT_TYPES as _NON_DISPATCH_EVENT_TYPES,
)
from modstore_server.incident_routing import (
    _admin_user_id as _admin_user_id,
)
from modstore_server.incident_routing import (
    _catalog_employee_ids as _catalog_employee_ids,
)
from modstore_server.incident_routing import (
    _extract_routing_plan as _extract_routing_plan,
)
from modstore_server.incident_routing import (
    _incident_employee_input as _incident_employee_input,
)
from modstore_server.incident_routing import (
    _incident_event_type as _incident_event_type,
)
from modstore_server.incident_routing import (
    _incident_payload as _incident_payload,
)
from modstore_server.incident_routing import (
    _parse_binding_event_key as _parse_binding_event_key,
)
from modstore_server.incident_routing import (
    _routing_plan_owners as _routing_plan_owners,
)
from modstore_server.integrations.ops_action_handlers import EVENT_TYPES
from modstore_server.models import (
    EmployeeTriggerBinding,
    IncidentClaim,
    IncidentEvent,
    get_session_factory,
)
from modstore_server.operational_errors import BOUNDARY_ERRORS, RECOVERABLE_ERRORS
from modstore_server.platform_llm_scope import platform_llm_scoped

logger = logging.getLogger(__name__)

def _fingerprint(payload: Dict[str, Any], source: str) -> str:
    raw = json.dumps({"s": source, "p": payload}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:64]


def _publish_stream_shadow(
    event_type: str,
    payload: Dict[str, Any],
    *,
    source: str,
    incident_id: int,
    event_fingerprint: str,
) -> None:
    """Best-effort dual-write into Redis Streams (for real-time subscribers)."""
    try:
        from modstore_server.eventing.redis_stream_bus import (
            publish_event as publish_stream_event,
        )

        out = publish_stream_event(
            event_type=event_type,
            payload=payload if isinstance(payload, dict) else {},
            source=source or "system",
            incident_id=int(incident_id or 0),
            fingerprint=event_fingerprint or "",
        )
        if not out.get("ok"):
            reason = str(out.get("reason") or out.get("error") or "").strip().lower()
            if reason and "disabled" not in reason and "unavailable" not in reason:
                logger.warning(
                    "incident_bus: redis stream publish failed event=%s incident_id=%s reason=%s",
                    event_type,
                    incident_id,
                    reason[:200],
                )
    except RECOVERABLE_ERRORS:
        logger.exception(
            "incident_bus: redis stream shadow publish crashed event=%s incident_id=%s",
            event_type,
            incident_id,
        )


def publish(
    event_type: str,
    payload: Dict[str, Any],
    *,
    source: str,
    fingerprint: str | None = None,
    dedupe_minutes: int = 10,
    inbox_key: str = "",
) -> bool:
    """发布事件；在指定分钟窗口内按 fingerprint 去重。返回是否新写入并派发。

    2026-05 起：未注册的 ``event_type`` 不再被静默丢弃，而是被记入
    ``incident.unknown``（并在 payload 中保留原始 ``event_type``），从而让
    监控/调度可以追溯并补登记。
    """
    raw_event_type = event_type
    if event_type not in EVENT_TYPES:
        logger.warning(
            "incident_bus: unknown event_type=%s (recording as incident.unknown for triage)",
            event_type,
        )
        payload = {**(payload or {}), "_unregistered_event_type": raw_event_type}
        event_type = "incident.unknown"
    fp = fingerprint or _fingerprint(payload, source)
    eid, created = _persist_incident(event_type, payload, source, fp, dedupe_minutes, inbox_key)
    if not created:
        if inbox_key:
            _schedule_incident(eid)  # Recover a crash between SQL commit and initial scheduling.
        return False
    _publish_stream_shadow(
        event_type,
        payload if isinstance(payload, dict) else {},
        source=source,
        incident_id=eid,
        event_fingerprint=fp,
    )
    if event_type == "employee.suggestion.created":
        try:
            from modstore_server.employee_autonomy_service import (
                ingest_suggestion_event_payload,
            )

            ingest_suggestion_event_payload(
                source_employee_id=source,
                payload=payload if isinstance(payload, dict) else {},
                auto_dispatch=True,
            )
        except RECOVERABLE_ERRORS:
            logger.exception("employee suggestion ingest failed")
    if event_type == "consistency_check.completed":
        try:
            if not bool((payload or {}).get("autofix_triggered")):
                from modstore_server.employee_autonomy_service import (
                    trigger_doc_autofix_from_report,
                )

                report = payload.get("report") if isinstance(payload.get("report"), dict) else None
                if not isinstance(report, dict):
                    report = payload if isinstance(payload, dict) else {}
                trigger_doc_autofix_from_report(
                    report,
                    source=source or "consistency_checker",
                    source_ref=str((payload or {}).get("source_ref") or "")[:128],
                )
        except RECOVERABLE_ERRORS:
            logger.exception("consistency_check.completed autofix trigger failed")
    _schedule_incident(eid)
    return True


def _schedule_incident(event_id: int) -> None:
    def run():
        try:
            _dispatch_incident(event_id)
        except BOUNDARY_ERRORS:  # noqa: BLE001
            logger.exception("dispatch incident id=%s failed", event_id)

    if (os.environ.get("MODSTORE_INCIDENT_SYNC_DISPATCH") or "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }:
        run()
    else:
        threading.Thread(target=run, daemon=True, name=f"incident-dispatch-{event_id}").start()


def publish_unified_incident(
    *,
    scope: str,
    summary: str,
    source: str,
    event_type: str = "on_error",
    payload: Dict[str, Any] | None = None,
    priority: int | None = None,
    fingerprint: str | None = None,
) -> bool:
    """Standard cross-repo incident entrypoint.

    FHD, MODstore and the public website should all publish here instead of
    creating separate loops. The payload keeps scope/priority so the employee
    task market can arbitrate one shared queue.
    """

    normalized_scope = (scope or "global").strip().lower() or "global"
    body = dict(payload or {})
    body.update(
        {
            "priority": priority,
            "scope": normalized_scope,
            "summary": str(summary or body.get("summary") or "")[:1000],
            "unified_incident_bus": True,
        }
    )
    if body.get("priority") is None:
        body.pop("priority", None)
    return publish(
        event_type,
        body,
        source=(source or normalized_scope or "unified_incident")[:64],
        fingerprint=fingerprint,
    )


@platform_llm_scoped
def _dispatch_incident(event_id: int) -> None:
    from modstore_server.node_coordinator import (
        IncidentClaimLost,
        assert_incident_claim,
        incident_claim_scope,
    )

    try:
        with incident_claim_scope(event_id):
            with get_session_factory()() as session:
                assert_incident_claim(event_id, session=session)
                row = session.get(IncidentClaim, int(event_id), populate_existing=True)
                if row is None:
                    raise IncidentClaimLost("claim row unavailable")
                if row.dispatch_state == "awaiting_host":
                    # Explicit local subscribers were already dispatched in the original attempt.
                    return
                handoffs = []
                reconcile = str(row.dispatch_state) in {
                    "dispatching",
                    "unknown",
                    "completed",
                }
                if not reconcile:
                    event = session.get(IncidentEvent, int(event_id))
                    if event is not None and event.event_type == "ops.intake.customer_ticket":
                        from modstore_server.incident_team_escalation_contract import (
                            active_context,
                        )

                        _, blocked = active_context(session, event)
                        if blocked:
                            row.dispatch_state, row.last_error = "completed", blocked
                            session.commit()
                            return
                    if event is not None:
                        from modstore_server.incident_dispatch import (
                            management_event_handoffs,
                        )
                        from modstore_server.incident_team_execution import (
                            _write_payload,
                        )

                        handoffs = management_event_handoffs(
                            session, event_id, str(event.event_type), str(event.source)
                        )
                        payload = _incident_payload(event)
                        # The sender cannot declare a successful handoff, a host run, or a new owner.
                        if handoffs or "_management_handoffs" in payload:
                            payload.pop("_management_handoffs", None)
                            if handoffs:
                                from modstore_server.services.employee import (
                                    handoff_digest,
                                )

                                original_sha = handoff_digest(
                                    {k: v for k, v in payload.items() if not k.startswith("_")}
                                )
                                for handoff in handoffs:
                                    handoff["original_business_payload_sha256"] = original_sha
                                payload["_management_handoffs"] = handoffs
                            _write_payload(session, event, payload)
                if str(row.dispatch_state) in {"dispatching", "unknown"}:
                    row.dispatch_state = "unknown"
                    row.last_error = (
                        "interrupted dispatch; reconcile original execution before any replay"
                    )
                elif not reconcile:
                    row.dispatch_state = "dispatching"
                session.commit()
            if reconcile:
                from modstore_server.incident_team_completion import (
                    reconcile_pending_teams,
                )

                reconcile_pending_teams(event_id=int(event_id))
                return
            try:
                _dispatch_incident_body(event_id)
            except BOUNDARY_ERRORS:  # noqa: BLE001
                with get_session_factory()() as session:
                    assert_incident_claim(event_id, session=session)
                    row = session.get(IncidentClaim, int(event_id), populate_existing=True)
                    if row is None:
                        raise IncidentClaimLost("claim row unavailable")
                    row.dispatch_state, row.last_error = (
                        "unknown",
                        "dispatch raised; original attempt requires reconciliation",
                    )
                    session.commit()
                raise
            with get_session_factory()() as session:
                assert_incident_claim(event_id, session=session)
                row = session.get(IncidentClaim, int(event_id), populate_existing=True)
                if row is None:
                    raise IncidentClaimLost("claim row unavailable")
                if handoffs:
                    row.dispatch_state = "awaiting_host"
                    row.last_error = "management_dispatch_required"
                else:
                    row.dispatch_state, row.last_error = "completed", ""
                session.commit()
    except IncidentClaimLost:
        logger.info("incident_bus: no live claim event_id=%s; dispatch stopped", event_id)


def sync_employee_trigger_bindings_from_yuangon(yuangon_dir: Path) -> int:
    """扫描 ``yuangon/**/employee.yaml``，按 ``triggers`` upsert :class:`EmployeeTriggerBinding`。"""
    try:
        import yaml
    except ImportError:
        return 0

    ydir = Path(yuangon_dir).resolve()
    if not ydir.is_dir():
        return 0
    yaml_keys = ("on_error", "on_quality_fail", "on_coverage_miss")
    n = 0
    sf = get_session_factory()
    with sf() as session:
        for f in sorted(ydir.glob("**/employee.yaml")):
            try:
                data = yaml.safe_load(f.read_text(encoding="utf-8"))
            except BOUNDARY_ERRORS:  # noqa: BLE001
                continue
            if not isinstance(data, dict):
                continue
            pack_id = str(data.get("id") or "").strip()
            if not pack_id:
                continue
            trig = data.get("triggers")
            if not isinstance(trig, dict):
                continue
            for yk in yaml_keys:
                if yk not in EVENT_TYPES:
                    continue
                if not bool(trig.get(yk)):
                    continue
                row = (
                    session.query(EmployeeTriggerBinding)
                    .filter(
                        EmployeeTriggerBinding.employee_id == pack_id,
                        EmployeeTriggerBinding.event_type == yk,
                    )
                    .first()
                )
                if row:
                    row.is_active = True
                else:
                    session.add(
                        EmployeeTriggerBinding(
                            employee_id=pack_id,
                            event_type=yk,
                            is_active=True,
                        )
                    )
                n += 1

            subs = trig.get("subscribes")
            if isinstance(subs, list):
                for raw in subs:
                    ev_key = str(raw or "").strip()
                    if not ev_key:
                        continue
                    base, _f = _parse_binding_event_key(ev_key)
                    if base not in EVENT_TYPES:
                        continue
                    row = (
                        session.query(EmployeeTriggerBinding)
                        .filter(
                            EmployeeTriggerBinding.employee_id == pack_id,
                            EmployeeTriggerBinding.event_type == ev_key,
                        )
                        .first()
                    )
                    if row:
                        row.is_active = True
                    else:
                        session.add(
                            EmployeeTriggerBinding(
                                employee_id=pack_id,
                                event_type=ev_key,
                                is_active=True,
                            )
                        )
                    n += 1
        session.commit()
    return n
