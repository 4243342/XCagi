"""Rehydrate a deferred market occurrence without granting it execution authority."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy.exc import IntegrityError

from app.application.admin_control.duty_dispatch import management_dispatch_target
from app.mod_sdk.duty_roster import load_duty_roster_document
from app.utils.path_io.json_records import canonical_digest


def _scheduled_brief(contract: dict) -> str:
    # Wire format of MODstore contract_schedule. Any drift must fail the receipt digest.
    acceptance = [str(v).strip() for v in contract["acceptance"] if str(v).strip()]
    return (
        f"岗位任务：{contract['mission'].strip()}\n"
        f"执行模式：{str(contract.get('mode') or 'execute').strip()}；"
        f"风险级别：{contract['risk_level'].strip()}。\n"
        f"验收回执：{'；'.join(acceptance) or '写入员工执行指标并保留结果摘要'}。\n"
        "必须使用真实输入与工具结果；缺少数据时明确标记，不得用回显或虚构数据冒充完成。"
    )


def original_cron_order(detail: dict, record_id: int) -> dict[str, Any] | None:
    """Build the only permitted host request from the live source, never client fields."""
    from apscheduler.triggers.cron import CronTrigger

    try:
        source = detail["source_record"]
        (item,) = detail["tasks"]
        contract = item["work_contract"]
        owner = item["employee_id"]
        skill = item.get("management_skill_id") or ""
        brief = _scheduled_brief(contract)
        when = datetime.fromisoformat(source["scheduled_for"])
        zone = ZoneInfo(contract["timezone"])
        cron = contract["trigger"]["cron"].strip()
        trigger = CronTrigger.from_crontab(cron, timezone=zone)
        task_id = f"cron-{owner}-{skill or 'duty'}-{int(when.timestamp())}"
        expected = {
            "kind": "cron",
            "job_run_id": record_id,
            "job_id": f"employee_cron:{owner}" + (f":{skill}" if skill else ""),
            "scheduled_for": when.astimezone(zone).isoformat(),
            "cron": cron,
            "timezone": str(zone),
            "task_brief_sha256": canonical_digest(brief),
            "contract_sha256": canonical_digest(contract),
        }
        expected_digest = canonical_digest(expected)
        if (
            record_id <= 0
            or canonical_digest(source) != expected_digest
            or canonical_digest(item["source_record"]) != expected_digest
            or item["code"] != "management_dispatch_required"
            or item["status"] != "awaiting_host"
            or item["ok"] is not False
            or item.get("requires_reconciliation")
            or item["requires_approval"] is not False
            or contract["risk_level"] not in ("low", "medium")
            or not contract["mission"].strip()
            or contract["employee_id"] != owner
            or contract.get("management_skill_id", "") != skill
            or not management_dispatch_target(owner)
            or (
                skill and load_duty_roster_document()["management_skill_owners"].get(skill) != owner
            )
            or item["task_id"] != task_id
            or len(task_id) > 160
            or when.tzinfo is None
            or when > datetime.now(UTC)
            or trigger.get_next_fire_time(None, when) != when
        ):
            return None
    except (
        AttributeError,
        KeyError,
        TypeError,
        ValueError,
        OverflowError,
        RecursionError,
        ZoneInfoNotFoundError,
    ):
        return None
    return {
        "task_id": task_id,
        "tool_id": "employee",
        "action": "execute",
        "params": {
            "employee_id": owner,
            "task": brief,
            "input": {
                "management_source_ref": expected,
                **({"management_skill_id": skill} if skill else {}),
            },
        },
        "runtime_context": {"source": "admin_employee_workspace"},
    }


def duty_rehearsal(owner: str, day: str) -> dict:
    """Resolve a single deterministic read contract from the installed company release."""
    import json
    from pathlib import Path

    if not management_dispatch_target(owner):
        raise ValueError("未登记的编制岗位")
    layer = "mods" if owner == "user-customer-service-officer" else "mods_admin"
    directory = Path(__file__).resolve().parents[3] / layer / "_employees" / owner
    # The release officer's normal handlers deploy software. Only audit a candidate.
    skill = "mobile-ios-release-officer" if owner == "deploy-release-officer" else ""
    path = directory / "manifest.json"
    if skill:
        if load_duty_roster_document()["management_skill_owners"].get(skill) != owner:
            raise ValueError("发布核对技能未登记")
        path = directory / "management_skills" / skill / "contract.json"
    if path.resolve() != path:
        raise ValueError("非发布目录")
    manifest = json.loads(path.read_text(encoding="utf-8"))
    actions = manifest["employee_config_v2"]["actions"]
    direct = actions["direct_python"]
    fixture = direct["burn_in_fixture"]
    if (
        manifest["id"] != owner
        or actions["handlers"] != ["direct_python"]
        or direct["execution_mode"] != "deterministic"
        or not {"read_only", "side_effects", "evidence", "ok"}
        <= set(direct["output_schema"]["required"])
        or not isinstance(fixture, dict)
        or not fixture
    ):
        raise ValueError("无只读演练合同")
    ref = {"kind": "duty_burn_in", "day": day, "digest": canonical_digest(manifest)}
    inputs = {
        **fixture,
        **({"management_skill_id": skill} if skill else {}),
        "management_source_ref": ref,
        "handler": "direct_python",
        "burn_in": True,
        "burn_in_read_only": True,
        "suppress_employee_im": True,
        "suppress_handoff": True,
        "suppress_change_requests": True,
        "suppress_lifecycle_events": True,
        "suppress_human_questions": True,
    }
    return {
        "task_id": f"duty-proof-{day}-{owner}-{ref['digest'][:12]}",
        "tool_id": "employee",
        "action": "execute",
        "params": {
            "employee_id": owner,
            "input": inputs,
            "task": f"[duty-burn-in:{day}:{owner}] 从员工原合同执行只读演练 {direct['action']}，返回证据。禁止外联、转派或写入。",
        },
        "runtime_context": {"source": "admin_employee_workspace"},
    }


def claim_occurrence(order: dict, user_id: str, tenant_id: str = "") -> bool:
    """Only the original operator can retry a slot, even from another host worker."""
    from app.db import HostSessionLocal
    from app.db.models.agent import AgentTaskRecord
    from app.db.models.task_lifecycle import TaskLifecycleIdempotency as Claim

    key = ("management_cron", "", order["task_id"])
    from app.application.admin_control.cron_authority import occurrence_fingerprint

    fingerprint = occurrence_fingerprint(order, user_id, tenant_id)
    with HostSessionLocal() as db:
        prior = db.get(Claim, key)
        if prior is None:
            if db.query(AgentTaskRecord.id).filter_by(tenant_id=tenant_id, task_id=key[2]).first():
                return False
            db.add(
                Claim(
                    module=key[0],
                    tenant_id="",
                    idem_key=key[2],
                    task_id=key[2],
                    fingerprint=fingerprint,
                )
            )
            try:
                db.commit()
                return True
            except IntegrityError:
                db.rollback()
                prior = db.get(Claim, key)
        return prior is not None and prior.fingerprint == fingerprint and prior.task_id == key[2]
