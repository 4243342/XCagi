"""Owner-issued appointment for reviewing committed inventory shortages."""

from __future__ import annotations

import json
import logging
from datetime import datetime
from uuid import uuid4

from sqlalchemy import select

from app.application.tenant_workspace_prefs import workspace_life_identity
from app.db.models import User, UserPreference
from app.db.models.ai_employee import AiEmployeeProfile
from app.db.models.tenant import Tenant
from app.db.session import get_host_db
from app.domain.shared_services.user_preference_service import _lock_preference_write
from app.infrastructure.auth.agent_mod_scope import _bound_actor
from app.utils.time import utc_now_naive

logger = logging.getLogger(__name__)
_KEY = "inventory_replenishment_review_duty"


def _storage_owner(tenant_id, mod_id):
    return f"identity:inventory-review:{tenant_id}:{mod_id}"


def _record(db, storage_owner, *, lock=False):
    query = select(UserPreference).where(
        UserPreference.user_id == storage_owner, UserPreference.preference_key == _KEY
    )
    return db.scalar(query.with_for_update() if lock else query)


def _recipient(db, employee_id, owner_id, mod_id):
    from app.application.im_employee_mixin import AI_EMPLOYEE_ROLE, AI_EMPLOYEE_USERNAME_PREFIX

    return db.scalar(
        select(AiEmployeeProfile)
        .join(User, User.id == AiEmployeeProfile.user_id)
        .where(
            AiEmployeeProfile.employee_id == employee_id,
            AiEmployeeProfile.owner_user_id == owner_id,
            AiEmployeeProfile.mod_id == mod_id,
            User.is_active.is_(True),
            User.role == AI_EMPLOYEE_ROLE,
            User.username == AI_EMPLOYEE_USERNAME_PREFIX + employee_id,
        )
    )


def _tenant_owner(db, context):
    actor = _bound_actor(context, session=db)
    row = db.scalar(
        select(Tenant)
        .where(
            Tenant.id == actor.tenant_id,
            Tenant.owner_user_id == actor.id,
            Tenant.is_active.is_(True),
        )
        .with_for_update()
    )
    if row is None or str(row.id) != str(context.get("tenant_id")) or actor.tier != "enterprise":
        raise PermissionError("inventory_duty_requires_enterprise_owner")
    return actor, row


def set_inventory_review_duty(context, *, employee_id, review_limit, previous_generation=None):
    """Set, replace or revoke the single scoped reviewer with an optimistic generation."""
    if "_credential_authorization" in context:
        raise PermissionError("inventory_duty_requires_owner_session")
    if review_limit and not _enabled_host():
        raise PermissionError("inventory_duty_requires_active_enterprise_host")
    with get_host_db() as db:
        actor, _ = _tenant_owner(db, context)
    mod_id = (context.get("_mod_authorization") or {}).get("mod_id", "")
    identity = workspace_life_identity(actor.id) if review_limit else None
    if type(review_limit) is not int or not 0 <= review_limit <= 2147483647:
        raise ValueError("invalid_inventory_review_limit")
    if review_limit and (not identity or str(identity["tenant_id"]) != str(actor.tenant_id)):
        raise PermissionError("inventory_duty_requires_tenant_life")
    storage = _storage_owner(actor.tenant_id, mod_id)
    with get_host_db() as db:
        _lock_preference_write(db, storage, _KEY)
        actor, tenant = _tenant_owner(db, context)
        row = _record(db, storage, lock=True)
        old = json.loads(row.preference_value) if row is not None else {}
        if (
            old
            and previous_generation == old.get("supersedes")
            and old.get("owner_id") == actor.id
            and old.get("employee_id") == employee_id
            and old.get("enabled") == bool(review_limit)
            and (
                not review_limit
                or (
                    review_limit == old.get("review_limit")
                    and old.get("session_row_id")
                    == context["_actor_authorization"]["session_row_id"]
                )
            )
        ):
            return _view(old)
        if previous_generation != old.get("generation"):
            raise ValueError("inventory_duty_generation_changed")
        if not review_limit:
            if not old or old.get("employee_id") != employee_id:
                raise ValueError("inventory_duty_missing")
            duty = {**old, "enabled": False, "generation": uuid4().hex}
        else:
            profile = _recipient(db, employee_id, actor.id, mod_id)
            if profile is None:
                raise PermissionError("inventory_duty_unknown_owned_employee")
            duty = {
                "tenant_id": tenant.id,
                "mod_id": mod_id,
                "owner_id": actor.id,
                "life_id": identity["life_id"],
                "employee_id": profile.employee_id,
                "profile_id": profile.id,
                "employee_user_id": profile.user_id,
                "review_limit": review_limit,
                "reviews_admitted": 0,
                "model_token_budget": 0,
                "purchase_budget": 0,
                "generation": uuid4().hex,
                "enabled": True,
                "granted_at": utc_now_naive().isoformat(),
                "session_row_id": context["_actor_authorization"]["session_row_id"],
            }
        duty["supersedes"] = previous_generation
        if row is None:
            row = UserPreference(user_id=storage, preference_key=_KEY)
            db.add(row)
        row.preference_value = json.dumps(duty, ensure_ascii=False)
        return _view(duty)


def _view(duty):
    return {k: v for k, v in duty.items() if k not in {"session_row_id"}}


def read_inventory_review_duty(context):
    """Only the current enterprise owner can inspect or change a standing duty."""
    mod_id = (context.get("_mod_authorization") or {}).get("mod_id", "")
    with get_host_db() as db:
        _, tenant = _tenant_owner(db, context)
        row = _record(db, _storage_owner(tenant.id, mod_id))
        return _view(json.loads(row.preference_value)) if row else None


def _live_duty(db, context, marker, *, lock=False):
    actor, tenant = _tenant_owner(db, context)
    mod_id = (context.get("_mod_authorization") or {}).get("mod_id", "")
    row = _record(db, _storage_owner(tenant.id, mod_id), lock=lock)
    duty = json.loads(row.preference_value) if row else {}
    if (
        duty.get("enabled") is not True
        or duty.get("generation") != marker.get("generation")
        or duty.get("tenant_id") != tenant.id
        or duty.get("mod_id") != mod_id
        or duty.get("owner_id") != actor.id
        or duty.get("employee_id") != context.get("employee_id")
        or duty.get("life_id") != marker.get("life_id")
        or duty.get("session_row_id") != context["_actor_authorization"]["session_row_id"]
    ):
        raise PermissionError("inventory_duty_changed")
    profile = _recipient(db, duty["employee_id"], actor.id, mod_id)
    if profile is None or (profile.id, profile.user_id) != (
        duty["profile_id"],
        duty["employee_user_id"],
    ):
        raise PermissionError("inventory_employee_changed")
    return row, duty


def claim_inventory_review(db, run):
    """Charge one review in the transaction that publishes a previously absent task."""
    context = run.metadata["runtime_context"]
    marker = context["_inventory_review_duty"]
    step = run.steps[0]
    if not (
        len(run.steps) == 1
        and run.status == step.status == "waiting_user"
        and step.tool_id == "inventory"
        and step.action == "replenishment_suggest"
        and step.params == {"source_event_log_id": marker["source_event_log_id"]}
        and str(context.get("task_id"))
        == _task_id(context["tenant_id"], context.get("mod_id", ""), marker["source_event_log_id"])
    ):
        raise PermissionError("inventory_duty_review_only")
    row, duty = _live_duty(db, context, marker, lock=True)
    if duty["reviews_admitted"] >= duty["review_limit"]:
        raise PermissionError("inventory_duty_budget_exhausted")
    row.preference_value = json.dumps({**duty, "reviews_admitted": duty["reviews_admitted"] + 1})


def _task_id(tenant, mod_id, receipt_id):
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

    return "inventory_review_" + canonical_digest([str(tenant), mod_id, str(receipt_id)])


def check_queued_duty(context, receipt_id):
    from app.application.tenant_workspace_prefs import enforce_autonomy_for_actor

    marker = context.get("_inventory_review_duty")
    if (
        not _enabled_host()
        or not isinstance(marker, dict)
        or receipt_id != marker.get("source_event_log_id")
    ):
        raise PermissionError("inventory_duty_wrong_source")
    with get_host_db() as db:
        _, duty = _live_duty(db, context, marker)
    try:
        enforce_autonomy_for_actor(
            duty["owner_id"], expected_scope=(str(duty["tenant_id"]), duty["life_id"])
        )
    except ValueError as exc:
        raise PermissionError("inventory_duty_autonomy_not_granted") from exc


def _enabled_host():
    from app.mod_sdk.product_skus import resolve_product_sku
    from app.node_role import passive_node_enabled

    return resolve_product_sku() == "enterprise" and not passive_node_enabled()


def consider_inventory_source(tenant, mod_id, receipt_id, transaction_id, *, stopped=None):
    """Recheck the committed source and named appointment before publishing a review-only task."""
    from app.application.agent_orchestrator import AgentOrchestrator, SQLAlchemyAgentRunRepository
    from app.application.agent_orchestrator.unified_task import create_unified_task
    from app.application.tools.workflow_tools.dispatch import execute_registered_workflow_tool
    from app.db.models import NeuroEventLog
    from app.db.models.user import Session as LoginSession
    from app.db.session import get_db
    from app.infrastructure.auth.agent_mod_scope import (
        agent_mod_execution_scope,
        bind_agent_actor_scope,
        bind_agent_mod_scope,
    )
    from app.infrastructure.tenant_scope import owned_tenant_scope

    if type(receipt_id) is not int or not 0 < receipt_id <= 2**63 - 1 or not _enabled_host():
        return None
    with get_host_db() as db:
        row = _record(db, _storage_owner(tenant, mod_id))
        if row is None:
            return None
        duty = json.loads(row.preference_value)
        if duty.get("enabled") is not True or duty["reviews_admitted"] >= duty["review_limit"]:
            return None
        session = db.get(LoginSession, duty["session_row_id"])
        if session is None:
            return None
        identity = {
            "session_id": session.session_id,
            "user_id": str(duty["owner_id"]),
            "mod_id": mod_id,
        }
    context = {
        "tenant_id": str(tenant),
        "user_id": identity["user_id"],
        "mod_id": mod_id,
        "_actor_authorization": bind_agent_actor_scope(**identity, execution_tenant_id=str(tenant)),
        "source": "inventory_review",
        "task_type": "employee",
        "employee_id": duty["employee_id"],
        "chat_approval_mode": "manual",
    }
    if mod_id:
        context["_mod_authorization"] = bind_agent_mod_scope(**identity)
    marker = {
        "generation": duty["generation"],
        "life_id": duty["life_id"],
        "source_event_log_id": receipt_id,
        "transaction_id": str(transaction_id),
    }
    context["_inventory_review_duty"] = marker
    with owned_tenant_scope(tenant), agent_mod_execution_scope(context.get("_mod_authorization")):
        with get_db() as db:
            created = db.scalar(
                select(NeuroEventLog.created_at).where(NeuroEventLog.id == receipt_id)
            )
        if created is None or created < datetime.fromisoformat(duty["granted_at"]):
            return None
        claim = execute_registered_workflow_tool(
            "inventory",
            "replenishment_suggest",
            {"source_event_log_id": receipt_id, "_runtime_context": context},
        )
        if (
            claim.get("success") is not True
            or not claim.get("data")
            or str(claim["source"]["transaction_id"]) != str(transaction_id)
        ):
            return None
        task = _task_id(tenant, mod_id, receipt_id)
        context.update(task_id=task, turn_id=task, idempotency_key=task)
        # Only the existing deterministic read is proposed; the owner's approval
        # cannot turn this appointment into a purchase, model call or ERP write.
        orchestrator = AgentOrchestrator()
        if not isinstance(orchestrator._repo, SQLAlchemyAgentRunRepository):
            raise PermissionError("inventory_duty_requires_shared_sql")
        # A slow stock read may have exhausted the recovery window.
        if stopped and stopped():
            return None
        return create_unified_task(
            orchestrator=orchestrator,
            user_id=context["user_id"],
            task_id=task,
            title=f"库存补货复核：流水 {transaction_id}",
            message=f"由 {duty['employee_id']} 复核已提交库存流水 {transaction_id} 的补货建议",
            tool_id="inventory",
            action="replenishment_suggest",
            params={"source_event_log_id": receipt_id},
            runtime_context=context,
            dispatch_ready=False,
        )


_DUTIES_PER_SCAN = 4
_SOURCES_PER_DUTY = 16


def _review_source_page(duty, *, after, high, stopped):
    from sqlalchemy import String, cast, func

    from app.application.tenant_workspace_prefs import enforce_autonomy_for_actor
    from app.db.models import AgentTaskRecord, InventoryTransaction, NeuroEventLog
    from app.db.models.user import Session as LoginSession
    from app.db.session import get_db
    from app.infrastructure.auth.agent_mod_scope import (
        agent_mod_execution_scope,
        bind_agent_mod_scope,
    )
    from app.infrastructure.tenant_scope import owned_tenant_scope
    from app.utils.operational_errors import BOUNDARY_ERRORS

    tenant, mod = duty["tenant_id"], duty["mod_id"]
    enforce_autonomy_for_actor(duty["owner_id"], expected_scope=(str(tenant), duty["life_id"]))
    binding = None
    if mod:
        with get_host_db() as db:
            session = db.get(LoginSession, duty["session_row_id"])
            if session is None:
                return 0, 0
            binding = bind_agent_mod_scope(
                session_id=session.session_id, user_id=str(duty["owner_id"]), mod_id=mod
            )
    with owned_tenant_scope(tenant), agent_mod_execution_scope(binding):
        with get_db() as db:
            # A busy ledger cannot postpone retrying a failed old source forever.
            if high == 0:
                high = db.scalar(select(func.max(NeuroEventLog.id))) or 0
            page = db.execute(
                select(NeuroEventLog.id, NeuroEventLog.correlation_id)
                .where(
                    NeuroEventLog.event_type == "enterprise.entity_changed",
                    NeuroEventLog.domain == "enterprise",
                    NeuroEventLog.source == "inventory_transactions",
                    NeuroEventLog.side_effect == "source_transaction_recorded",
                    NeuroEventLog.created_at >= datetime.fromisoformat(duty["granted_at"]),
                    NeuroEventLog.id > after,
                    NeuroEventLog.id <= high,
                    select(InventoryTransaction.id)
                    .where(
                        InventoryTransaction.tenant_id == tenant,
                        cast(InventoryTransaction.id, String) == NeuroEventLog.correlation_id,
                    )
                    .exists(),
                )
                .order_by(NeuroEventLog.id)
                .limit(_SOURCES_PER_DUTY)
            ).all()
        if not page:
            return 0, 0
        tasks = {receipt: _task_id(tenant, mod, receipt) for receipt, _ in page}
        with get_host_db() as db:
            existing = set(
                db.scalars(
                    select(AgentTaskRecord.task_id).where(
                        AgentTaskRecord.tenant_id == str(tenant),
                        AgentTaskRecord.user_id == str(duty["owner_id"]),
                        AgentTaskRecord.task_id.in_(tasks.values()),
                    )
                )
            )
        for receipt, transaction in page:
            if stopped and stopped():
                return after, high
            if tasks[receipt] not in existing:
                try:
                    consider_inventory_source(tenant, mod, receipt, transaction, stopped=stopped)
                except BOUNDARY_ERRORS:
                    # Isolate this committed source. A later scan retries it against live authority.
                    logger.warning(
                        "Inventory review unavailable for source %s", receipt, exc_info=True
                    )
                if stopped and stopped():
                    return after, high
            after = receipt
        return (after, high) if len(page) == _SOURCES_PER_DUTY and after < high else (0, 0)


def replay_inventory_reviews(*, repository=None, cursor=None, stopped=None):
    """Bound one dispatcher's scan. Durable authority remains in the source and task ledgers."""
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.utils.operational_errors import BOUNDARY_ERRORS

    if (
        not _enabled_host()
        or repository is not None
        and not isinstance(repository, SQLAlchemyAgentRunRepository)
    ):
        return
    cursor = {} if cursor is None else cursor
    with get_host_db() as db:
        registrations = db.execute(
            select(UserPreference.id, UserPreference.preference_value)
            .where(
                UserPreference.user_id.startswith("identity:inventory-review:"),
                UserPreference.preference_key == _KEY,
                UserPreference.id > int(cursor.get("appointment", 0)),
            )
            .order_by(UserPreference.id)
            .limit(_DUTIES_PER_SCAN)
        ).all()
    for row_id, value in registrations:
        if stopped and stopped():
            return
        key = str(row_id)
        try:
            duty = json.loads(value)
            if duty.get("enabled") is True and duty["reviews_admitted"] < duty["review_limit"]:
                generation, _, position = cursor.get(key, "").partition(":")
                after, high = (
                    map(int, position.split(":")) if generation == duty["generation"] else (0, 0)
                )
                after, high = _review_source_page(duty, after=after, high=high, stopped=stopped)
                if after:
                    cursor[key] = f"{duty['generation']}:{after}:{high}"
                else:
                    cursor.pop(key, None)
            else:
                cursor.pop(key, None)
        except BOUNDARY_ERRORS:
            logger.warning("Inventory review unavailable for appointment %s", row_id, exc_info=True)
        if stopped and stopped():
            return
        cursor["appointment"] = str(row_id)
    if len(registrations) < _DUTIES_PER_SCAN:
        cursor.pop("appointment", None)
