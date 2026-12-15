"""Read-only administrator projection of management work held on its original records."""

from __future__ import annotations

import json
from typing import cast

from fastapi import APIRouter, Depends, HTTPException, Query

from modstore_server.api.deps import require_admin
from modstore_server.db.scheduler_ops import JobRun
from modstore_server.duty_workforce_contracts import workforce_contract_map
from modstore_server.models import IncidentClaim, IncidentEvent, get_session_factory
from modstore_server.services.employee import handoff_digest

router = APIRouter(dependencies=[Depends(require_admin)])


def _contract(owner: str, skill: str) -> dict:
    row = workforce_contract_map().get(owner, {})
    return (
        row.get("skills", {}).get(skill, {})
        if skill
        else {k: v for k, v in row.items() if k != "skills"}
    )


def _task_fields(item: dict, source: dict) -> dict:
    owner, skill = str(item["employee_id"]), str(item.get("management_skill_id") or "")
    contract = _contract(owner, skill)
    return {
        **item,
        "source_record": source,
        "work_contract": contract,
        "business_input_status": "review_source_before_submit",
        "current_contract_sha256": handoff_digest(contract),
        "host_task_fields": {
            "task_id": item["task_id"],
            "tool_id": "employee",
            "action": "execute",
            "params": {
                "employee_id": owner,
                "task": str(contract.get("mission") or ""),
                "input": {
                    "management_source_ref": source,
                    **({"management_skill_id": skill} if skill else {}),
                },
            },
            "runtime_context": {"source": "admin_employee_workspace"},
        },
    }


@router.get("/duty-graph/handoffs")
def list_handoffs(
    kind: str,
    before_id: int | None = Query(None, ge=1),
    limit: int = Query(30, ge=1, le=100),
    employee_id: str | None = Query(None, pattern=r"^[a-z0-9-]{1,100}$"),
):
    """List the newest original incident or scheduler receipts for admin inspection."""
    with get_session_factory()() as db:
        if kind == "incident":
            query = db.query(IncidentClaim.event_id).filter(
                IncidentClaim.dispatch_state == "awaiting_host"
            )
            ordinal = IncidentClaim.event_id
        elif kind == "cron":
            query = db.query(JobRun.id).filter(
                JobRun.status == "deferred",
                JobRun.job_id.startswith("employee_cron:"),
                JobRun.error.contains('"management_dispatch_required"'),
            )
            if employee_id:
                job = f"employee_cron:{employee_id}"
                query = query.filter((JobRun.job_id == job) | JobRun.job_id.startswith(job + ":"))
            ordinal = JobRun.id
        else:
            raise HTTPException(400, "kind 必须为 incident 或 cron")
        if before_id is not None:
            query = query.filter(ordinal < before_id)
        return {
            "kind": kind,
            "records": [row[0] for row in query.order_by(ordinal.desc()).limit(limit)],
        }


@router.get("/duty-graph/handoffs/{kind}/{record_id}")
def get_handoff(kind: str, record_id: int):
    with get_session_factory()() as db:
        if kind == "incident":
            event = db.get(IncidentEvent, record_id)
            claim = db.get(IncidentClaim, record_id)
            if event is None or claim is None or claim.dispatch_state != "awaiting_host":
                raise HTTPException(404, "待交接事件不存在")
            # Legacy ORM columns expose their descriptor type to static readers.
            payload = json.loads(cast(str, event.payload_json))
            items = payload.pop("_management_handoffs", [])
            source = {
                "kind": "incident",
                "incident_id": record_id,
                "event_type": event.event_type,
                "source": event.source,
                "fingerprint": event.fingerprint,
            }
            # Internal claim state is not business input or execution authority.
            public_payload = {k: v for k, v in payload.items() if not k.startswith("_")}
            source["business_payload_sha256"] = handoff_digest(public_payload)
            return {
                "source_record": source,
                "business_payload": public_payload,
                "tasks": [_task_fields(item, source) for item in items],
            }
        if kind != "cron":
            raise HTTPException(400, "kind 必须为 incident 或 cron")
        run = db.get(JobRun, record_id)
        if run is None or run.status != "deferred" or not run.job_id.startswith("employee_cron:"):
            raise HTTPException(404, "待交接时段不存在")
        try:
            item = json.loads(cast(str, run.error))
        except (ValueError, TypeError):
            item = None
        if not isinstance(item, dict) or item.get("code") != "management_dispatch_required":
            raise HTTPException(404, "待交接时段不存在")
        source = {
            "kind": "cron",
            "job_run_id": record_id,
            "job_id": run.job_id,
            "scheduled_for": item.get("scheduled_for"),
            "cron": item.get("cron"),
            "timezone": item.get("timezone"),
            "task_brief_sha256": item.get("task_brief_sha256"),
            "contract_sha256": item.get("contract_sha256"),
        }
        # Older deferred receipts did not retain the four contract fields.
        # Preserve the original record for inspection without inventing a
        # historical digest or offering a submission that cannot be verified.
        missing = [
            field
            for field in (
                "scheduled_for",
                "cron",
                "timezone",
                "task_brief_sha256",
                "contract_sha256",
            )
            if not source[field]
        ]
        if missing:
            source["missing_historical_fields"] = missing
            return {
                "source_record": source,
                "tasks": [
                    {
                        **item,
                        "source_record": source,
                        "business_input_status": "historical_contract_unverified",
                        "requires_reconciliation": True,
                    }
                ],
            }
        return {"source_record": source, "tasks": [_task_fields(item, source)]}
