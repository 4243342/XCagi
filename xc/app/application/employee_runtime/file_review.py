"""Explicit desktop appointments for read-only review of new file index receipts."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from uuid import uuid4

from sqlalchemy import func, select

from app.application.employee_runtime.inventory_review import (
    _enabled_host,
    _recipient,
    _tenant_owner,
)
from app.application.tenant_workspace_prefs import (
    enforce_autonomy_for_actor,
    workspace_life_identity,
)
from app.db.models import NeuroEventLog, UserPreference
from app.db.models.local_file import LocalFileDocument, LocalFileGrant
from app.db.session import get_host_db
from app.domain.shared_services.user_preference_service import _lock_preference_write
from app.infrastructure.tenant_scope import owned_tenant_scope
from app.utils.time import utc_now_naive

_KEY = "local_file_review_duty"


def _storage(tenant, owner, grant):
    return f"identity:file-review:{tenant}:{owner}:{grant}"


def _record(db, storage, *, lock=False):
    query = select(UserPreference).where(
        UserPreference.user_id == storage, UserPreference.preference_key == _KEY
    )
    return db.scalar(query.with_for_update() if lock else query)


def _device():
    from app.utils.deployment import is_desktop_mode
    from app.utils.device_system.device_identity import get_stable_device_id

    return get_stable_device_id() if is_desktop_mode() and _enabled_host() else None


def _grant(db, owner, tenant, grant, *, lock=False):
    query = select(LocalFileGrant).where(
        LocalFileGrant.id == grant,
        LocalFileGrant.tenant_id == tenant,
        LocalFileGrant.owner_user_id == owner,
        LocalFileGrant.mode == "folder",
        LocalFileGrant.is_active.is_(True),
    )
    row = db.scalar(query.with_for_update() if lock else query)
    if not row or not row.device_id or row.device_id != _device():
        raise PermissionError("file_review_grant_unavailable")
    return row


def _owner(db, context):
    if (
        "_credential_authorization" in context
        or context.get("_mod_authorization")
        or context.get("mod_id")
    ):
        raise PermissionError("file_review_owner_required")
    return _tenant_owner(db, context)[0]


def _view(duty):
    return {
        key: duty[key]
        for key in (
            "grant_id",
            "employee_id",
            "generation",
            "enabled",
            "expires_at",
            "review_limit",
            "reviews_admitted",
        )
    }


def read_file_review_duty(context, grant_id):
    with get_host_db() as db:
        actor = _owner(db, context)
        row = _record(db, _storage(actor.tenant_id, actor.id, grant_id))
        return _view(json.loads(row.preference_value)) if row else None


def set_file_review_duty(
    context, grant_id, *, employee_id, review_limit, valid_minutes, previous_generation=None
):
    if type(review_limit) is not int or not 0 <= review_limit <= 2147483647:
        raise ValueError("invalid_review_limit")
    if review_limit and (type(valid_minutes) is not int or not 1 <= valid_minutes <= 525600):
        raise ValueError("invalid_review_period")
    with get_host_db() as db:
        actor = _owner(db, context)
    tenant, owner = actor.tenant_id, actor.id
    storage = _storage(tenant, owner, grant_id)
    if review_limit:
        from app.domain.shared_services.auth_service import get_auth_service

        if not get_auth_service().has_permission(actor, "dataset.read"):
            raise PermissionError("file_review_read_required")
        identity = workspace_life_identity(owner)
        if not identity or str(identity["tenant_id"]) != str(tenant):
            raise PermissionError("missing_workspace")
        enforce_autonomy_for_actor(owner, expected_scope=(str(tenant), identity["life_id"]))
    with owned_tenant_scope(tenant), get_host_db() as db:
        _lock_preference_write(db, storage, _KEY)
        current = _owner(db, context)
        if (current.tenant_id, current.id) != (tenant, owner):
            raise PermissionError("owner_changed")
        grant = _grant(db, owner, tenant, grant_id, lock=True) if review_limit else None
        row = _record(db, storage, lock=True)
        old = json.loads(row.preference_value) if row else {}
        if (
            old
            and old.get("supersedes") == previous_generation
            and old["employee_id"] == employee_id
            and (
                old["enabled"] == bool(review_limit)
                and (
                    not review_limit
                    or (
                        old["valid_minutes"] == valid_minutes
                        and old["review_limit"] == review_limit
                        and old["session_row_id"]
                        == context["_actor_authorization"]["session_row_id"]
                    )
                )
            )
        ):
            return _view(old)
        if previous_generation != old.get("generation"):
            raise ValueError("generation_changed")
        if not review_limit:
            if not old or old["employee_id"] != employee_id:
                raise ValueError("missing_file_duty")
            duty = {**old, "enabled": False}
        else:
            profile = _recipient(db, employee_id, owner, "")
            if not profile:
                raise PermissionError("unknown_employee")
            now = utc_now_naive()
            duty = {
                "enabled": True,
                "owner_id": owner,
                "tenant_id": tenant,
                "grant_id": grant_id,
                "life_id": identity["life_id"],
                "device_id": grant.device_id,
                "employee_id": employee_id,
                "profile_id": profile.id,
                "employee_user_id": profile.user_id,
                "review_limit": review_limit,
                "reviews_admitted": 0,
                "granted_at": now.isoformat(),
                "valid_minutes": valid_minutes,
                "expires_at": (now + timedelta(minutes=valid_minutes)).isoformat(),
                "session_row_id": context["_actor_authorization"]["session_row_id"],
            }
        duty.update(generation=uuid4().hex, supersedes=previous_generation)
        if row is None:
            row = UserPreference(user_id=storage, preference_key=_KEY)
            db.add(row)
        row.preference_value = json.dumps(duty)
        return _view(duty)


def revoke_file_review(db, grant):
    row = _record(db, _storage(grant.tenant_id, grant.owner_user_id, grant.id), lock=True)
    if row:
        try:
            duty = json.loads(row.preference_value)
            if not isinstance(duty, dict):
                return
        except (ValueError, TypeError, RecursionError):
            # Corrupt preferences cannot authorize work or prevent revocation.
            return
        row.preference_value = json.dumps({**duty, "enabled": False, "generation": uuid4().hex})


def _active_budget(duty):
    """An exhausted budget still allows review of already admitted tasks."""
    if not isinstance(duty, dict) or duty.get("enabled") is not True:
        return False
    limit = duty.get("review_limit")
    admitted = duty.get("reviews_admitted")
    return (
        type(limit) is int
        and type(admitted) is int
        and 1 <= limit <= 2147483647
        and 0 <= admitted <= limit
    )


def review_generation(db, grant):
    row = _record(db, _storage(grant.tenant_id, grant.owner_user_id, grant.id))
    if row:
        try:
            duty = json.loads(row.preference_value)
            if (
                _active_budget(duty)
                and duty["device_id"] == grant.device_id
                and duty["reviews_admitted"] < duty["review_limit"]
                and utc_now_naive() < datetime.fromisoformat(duty["expires_at"])
            ):
                return duty["generation"]
        except (KeyError, ValueError, TypeError, RecursionError):
            return None
    return None


def _task_id(generation, receipt_id):
    return f"file_review_{generation}_{receipt_id}"


def _source(db, receipt_id):
    event = db.get(NeuroEventLog, receipt_id)
    if (
        event is None
        or event.event_type != "observation.file_changed"
        or event.source != "local_file_index"
        or event.side_effect not in ("observation_pending", "observation_consumed")
    ):
        raise PermissionError("missing_file_source")
    data = json.loads(event.payload)
    envelope = data["observation"]
    if (
        envelope["sequence"] != receipt_id
        or envelope["protocol"] != "xcagi.observation.v1"
        or envelope["payload"]
        != {
            **{k: v for k, v in data.items() if k != "observation"},
            "evidence_scope": "local_file_index_row",
        }
        or data["status"] != "indexed"
        or not data["sha256"]
        or not data["document_id"]
        or not data.get("file_review_generation")
        or data["mod_id"] != ""
    ):
        raise PermissionError("file_source_not_indexed")
    return event, data


def _live(db, context, receipt_id, *, lock=False):
    actor = _owner(db, context)
    event, data = _source(db, receipt_id)
    grant_id = data["grant_id"]
    grant = _grant(db, actor.id, actor.tenant_id, grant_id, lock=lock)
    row = _record(db, _storage(actor.tenant_id, actor.id, grant_id), lock=lock)
    duty = json.loads(row.preference_value) if row else {}
    marker = context.get("_file_review_duty", {})
    if (
        not _active_budget(duty)
        or duty["generation"] != data["file_review_generation"]
        or marker
        != {
            "generation": duty["generation"],
            "source_event_log_id": receipt_id,
            "life_id": duty["life_id"],
        }
        or context.get("task_id") != _task_id(duty["generation"], receipt_id)
        or actor.id != data["owner_user_id"]
        or actor.tenant_id != data["tenant_id"]
        or duty["grant_id"] != grant_id
        or duty["owner_id"] != actor.id
        or duty["tenant_id"] != actor.tenant_id
        or duty["device_id"] != grant.device_id
        or duty["employee_id"] != context.get("employee_id")
        or duty["session_row_id"] != context["_actor_authorization"]["session_row_id"]
        or event.created_at < datetime.fromisoformat(duty["granted_at"])
        or utc_now_naive() >= datetime.fromisoformat(duty["expires_at"])
    ):
        raise PermissionError("file_review_changed")
    # A deletion or failed re-index before delivery cancels eligibility.
    document = db.scalar(
        select(LocalFileDocument.id).where(
            LocalFileDocument.id == int(data["entity_id"]),
            LocalFileDocument.owner_user_id == actor.id,
            LocalFileDocument.tenant_id == actor.tenant_id,
            LocalFileDocument.grant_id == grant_id,
            LocalFileDocument.status == "indexed",
            LocalFileDocument.document_id == data["document_id"],
        )
    )
    if document is None:
        raise PermissionError("file_source_unavailable")
    profile = _recipient(db, duty["employee_id"], actor.id, "")
    if not profile or (profile.id, profile.user_id) != (
        duty["profile_id"],
        duty["employee_user_id"],
    ):
        raise PermissionError("file_review_employee_changed")
    return row, duty


def claim_file_review(db, run):
    context = run.metadata["runtime_context"]
    receipt_id = context["_file_review_duty"]["source_event_log_id"]
    if not (
        len(run.steps) == 1
        and run.status == run.steps[0].status == "waiting_user"
        and run.steps[0].tool_id == "dataset_rag"
        and run.steps[0].action == "review_local_file"
        and run.steps[0].params == {"source_event_log_id": receipt_id}
    ):
        raise PermissionError("file_review_only")
    row, duty = _live(db, context, receipt_id, lock=True)
    if duty["reviews_admitted"] >= duty["review_limit"]:
        raise PermissionError("file_review_budget_exhausted")
    row.preference_value = json.dumps({**duty, "reviews_admitted": duty["reviews_admitted"] + 1})


def review_local_file(context, params) -> dict:
    """Approval confirms the immutable evidence reference, never imports a file."""
    from app.infrastructure.auth.agent_mod_scope import AgentModAuthorizationError

    try:
        receipt_id = params["source_event_log_id"]
        if set(params) != {"source_event_log_id"} or type(receipt_id) is not int:
            raise PermissionError("invalid_file_source")
        from app.application.agent_orchestrator.tool_permission import actor_tool_denial

        if actor_tool_denial("dataset_rag", "review_local_file", context, params):
            raise PermissionError("file_review_permission_denied")
        with owned_tenant_scope(int(context["tenant_id"])), get_host_db() as db:
            _, duty = _live(db, context, receipt_id)
        enforce_autonomy_for_actor(
            duty["owner_id"], expected_scope=(str(duty["tenant_id"]), duty["life_id"])
        )
        return {
            "success": True,
            "data": {"source_event_log_id": receipt_id, "grant_id": duty["grant_id"]},
            "message": "已核对文件索引来源，未读取文件内容或执行导入。",
        }
    except (
        PermissionError,
        AgentModAuthorizationError,
        ValueError,
        KeyError,
        TypeError,
        RecursionError,
    ):
        return {"success": False, "error_code": "file_review_unavailable"}


def consider_file_source(receipt_id, *, stopped=None):
    from app.application.agent_orchestrator import AgentOrchestrator, SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.unified_task import create_unified_task
    from app.db.models import AgentTaskRecord
    from app.db.models.user import Session as LoginSession
    from app.infrastructure.auth.agent_mod_scope import bind_agent_actor_scope

    with get_host_db() as db:
        _, data = _source(db, receipt_id)
        tenant, owner, grant = data["tenant_id"], data["owner_user_id"], data["grant_id"]
        row = _record(db, _storage(tenant, owner, grant))
        duty = json.loads(row.preference_value) if row else {}
        if (
            not _active_budget(duty)
            or duty["generation"] != data["file_review_generation"]
            or duty["reviews_admitted"] >= duty["review_limit"]
            or duty["device_id"] != _device()
            or utc_now_naive() >= datetime.fromisoformat(duty["expires_at"])
        ):
            return None
        if db.scalar(
            select(AgentTaskRecord.task_id).where(
                AgentTaskRecord.tenant_id == str(tenant),
                AgentTaskRecord.user_id == str(owner),
                AgentTaskRecord.task_id == _task_id(duty["generation"], receipt_id),
            )
        ):
            return None
        session = db.get(LoginSession, duty["session_row_id"])
        if not session:
            return None
        binding = bind_agent_actor_scope(
            session_id=session.session_id,
            user_id=str(owner),
            mod_id="",
            execution_tenant_id=str(tenant),
        )
    task = _task_id(duty["generation"], receipt_id)
    context = {
        "tenant_id": str(tenant),
        "user_id": str(owner),
        "mod_id": "",
        "_actor_authorization": binding,
        "source": "file_review",
        "task_type": "employee",
        "employee_id": duty["employee_id"],
        "chat_approval_mode": "manual",
        "task_id": task,
        "turn_id": task,
        "idempotency_key": task,
        "_file_review_duty": {
            "generation": duty["generation"],
            "life_id": duty["life_id"],
            "source_event_log_id": receipt_id,
        },
    }
    params = {"source_event_log_id": receipt_id}
    with owned_tenant_scope(tenant):
        if not review_local_file(context, params)["success"]:
            return None
        orchestrator = AgentOrchestrator()
        if not isinstance(orchestrator._repo, SQLAlchemyAgentRunRepository):
            raise PermissionError("file_review_requires_sql")
        # Actor and source checks may outlive the dispatcher recovery window.
        if stopped and stopped():
            return None
        return create_unified_task(
            orchestrator=orchestrator,
            user_id=str(owner),
            task_id=task,
            title=f"待核对文件变更 {receipt_id}",
            message=f"核对已登记的文件索引变更 {receipt_id}，不自动导入。",
            tool_id="dataset_rag",
            action="review_local_file",
            params=params,
            runtime_context=context,
            dispatch_ready=False,
        )


def replay_file_reviews(*, repository=None, cursor=None, stopped=None):
    from app.application.agent_orchestrator import SQLAlchemyAgentRunRepository
    from app.utils.operational_errors import BOUNDARY_ERRORS

    if not _device() or (
        repository is not None and not isinstance(repository, SQLAlchemyAgentRunRepository)
    ):
        return
    cursor = {} if cursor is None else cursor
    with get_host_db() as db:
        # Bound each pass so a steady stream cannot starve earlier failed deliveries.
        if "through" not in cursor:
            cursor["through"] = str(db.scalar(select(func.max(NeuroEventLog.id))) or 0)
        rows = db.scalars(
            select(NeuroEventLog.id)
            .where(
                NeuroEventLog.id > int(cursor.get("after", 0)),
                NeuroEventLog.id <= int(cursor["through"]),
                NeuroEventLog.event_type == "observation.file_changed",
                NeuroEventLog.source == "local_file_index",
                NeuroEventLog.side_effect.in_(("observation_consumed", "observation_pending")),
                NeuroEventLog.payload.contains('"file_review_generation"'),
            )
            .order_by(NeuroEventLog.id)
            .limit(16)
        ).all()
    for receipt_id in rows:
        if stopped and stopped():
            return
        try:
            consider_file_source(receipt_id, stopped=stopped)
        except BOUNDARY_ERRORS:
            import logging

            logging.getLogger(__name__).warning("File review deferred for receipt %s", receipt_id)
        if stopped and stopped():
            return
        cursor["after"] = str(receipt_id)
    if len(rows) < 16:
        cursor.clear()
