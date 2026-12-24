"""Deliver employee event subscriptions through their original host receipt and Agent task."""

from __future__ import annotations

import json
import logging
from typing import Any
from uuid import uuid4

from app.application.employee_runtime.loader import (
    list_installed_pack_records,
    verify_direct_python_pack_trust,
)
from app.db.models.neuro_event_log import NeuroEventLog
from app.db.session import get_host_db
from app.domain.employee.events import (
    EVENT_COVERAGE_MISSED,
    EVENT_QUALITY_FAILED,
    EVENT_TASK_FAILED,
)
from app.domain.employee.trigger_binding import TriggerBinding
from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest as canonical_hash
from app.utils.operational_errors import BOUNDARY_ERRORS, RECOVERABLE_ERRORS
from app.utils.time import utc_now_naive

logger = logging.getLogger(__name__)

# employee_id -> list[(event_type, subscription)]

_ACTIVE_SUBSCRIPTIONS: dict[str, list[tuple[str, Any]]] = {}


def _event_recipient_matches(event_type: str, data: dict[str, Any], employee_id: str) -> bool:
    origin = str(data.get("origin_employee_id") or "").strip()
    target = str(data.get("employee_id") or data.get("target_employee") or "").strip()
    if event_type == EVENT_TASK_FAILED:
        if data.get("retryable") is False or origin == employee_id:
            return False
        # The internal failure publisher historically records the failed employee
        # in both fields. That is the source, not the remediation destination.
        explicit_target = str(data.get("target_employee") or "").strip()
        target = explicit_target or ("" if origin and target == origin else target)
    return not target or target == employee_id


def _event_matches_employee(event: Any, employee_id: str) -> bool:
    payload = getattr(event, "payload", None) or {}
    if not isinstance(payload, dict):
        return True
    return _event_recipient_matches(getattr(event, "event_type", ""), payload, employee_id)


_SOURCE = "employee_trigger"
EVENT_RECEIPT = "_employee_event_receipt"


def _eligible_binding(record: dict[str, Any]) -> TriggerBinding | None:
    from app.mod_sdk.product_plane import (
        automatic_employee_runtime_enabled,
        employee_pack_allowed_in_runtime,
    )

    manifest = record.get("manifest") or {}
    employee = str(record.get("pack_id") or manifest.get("id") or "").strip()
    binding = TriggerBinding.from_manifest(employee, manifest)
    if not employee or not binding.active or not employee_pack_allowed_in_runtime(employee, manifest):
        return None
    if not automatic_employee_runtime_enabled():
        # Never enable control-plane employees or schedules in the enterprise plane.
        if binding.required_autonomy_level is None:
            return None
        pack_dir = record.get("pack_dir")
        if not pack_dir or not verify_direct_python_pack_trust(pack_dir)[0]:
            return None
    return binding


def _trigger_recipient_bindings(
    event_type: str, data: dict[str, Any]
) -> dict[str, tuple[str, TriggerBinding]]:
    recipients = {}
    for record in list_installed_pack_records():
        manifest = record.get("manifest") or {}
        employee = str(record.get("pack_id") or manifest.get("id") or "").strip()
        if not _event_recipient_matches(event_type, data, employee):
            continue
        binding = _eligible_binding(record)
        if binding is not None and event_type in binding.event_types:
            recipients[employee] = (canonical_hash(manifest), binding)
    return recipients


def _event_life_id(context: dict[str, Any]) -> str | None:
    from app.application.tenant_workspace_prefs import workspace_life_identity

    try:
        identity = workspace_life_identity(int(context["user_id"]))
        if identity and str(identity["tenant_id"]) == str(context["tenant_id"]):
            return identity["life_id"]
    except RECOVERABLE_ERRORS as exc:
        logger.info("employee event identity unavailable (%s)", type(exc).__name__)
    return None


def _autonomy_event_allowed(
    context: dict[str, Any], level: int | None, original_life_id: str | None
) -> bool:
    if level is None:
        return True  # Existing management-plane triggers keep their original contract.
    from app.application.tenant_workspace_prefs import enforce_autonomy_for_actor

    if not original_life_id:
        return False
    try:
        actor_id = int(context["user_id"])
        enforce_autonomy_for_actor(
            actor_id, required_level=level, expected_scope=(str(context["tenant_id"]), original_life_id)
        )
    except RECOVERABLE_ERRORS as exc:
        logger.info("employee autonomy admission denied (%s)", type(exc).__name__)
        return False
    return True


def queued_employee_event_allowed(
    context: dict[str, Any], params: dict[str, Any] | None
) -> bool:
    """Recheck the original subscriber, manifest, budget and live autonomy."""
    from app.domain.employee.trigger_binding import event_repair_limits

    policy = context.get("_employee_event_binding")
    if not isinstance(policy, dict) or not isinstance(params, dict):
        return False
    employee = params.get("employee_id")
    event_type = policy.get("event_type")
    if (
        not isinstance(employee, str)
        or employee != policy.get("employee_id")
        or not isinstance(event_type, str)
    ):
        return False
    try:
        current = _trigger_recipient_bindings(event_type, {"employee_id": employee}).get(employee)
        if current is None or current[0] != policy.get("manifest_sha256"):
            return False
        binding = current[1]
        if (
            "required_autonomy_level" in policy
            and policy["required_autonomy_level"] != binding.required_autonomy_level
        ):
            return False
        if event_repair_limits(context) != (
            binding.max_patch_budget_tokens,
            binding.max_patch_steps,
            binding.escalate_to_human,
        ):
            return False
        return _autonomy_event_allowed(
            context, binding.required_autonomy_level, policy.get("life_id")
        )
    except RECOVERABLE_ERRORS:
        return False


def recheck_employee_event_admission(run: Any) -> bool:
    """Revalidate persisted event tasks, including their native descendants."""
    context = run.metadata.get("runtime_context") or {}
    policy = context.get("_employee_event_binding")
    task_id = str(context.get("task_id") or "")
    if policy is None:
        return not task_id.startswith("employee_event_") and context.get("source") != _SOURCE
    if not isinstance(policy, dict):
        return False
    from app.infrastructure.auth.agent_mod_scope import validate_actor_context

    if str(context.get("user_id")) != str(run.user_id) or validate_actor_context(context):
        return False
    return queued_employee_event_allowed(context, {"employee_id": policy.get("employee_id")})


def bind_employee_event(
    event_type: str, payload: dict[str, Any], runtime_context: dict[str, Any]
) -> dict[str, Any]:
    """Bind a host-authorized event to its original subscribers without recording a credential."""
    from app.infrastructure.auth.agent_mod_scope import (
        AgentModAuthorizationError,
        validate_actor_context,
    )

    data = {k: v for k, v in payload.items() if k != EVENT_RECEIPT}
    from app.application.admin_control.duty_dispatch import (
        management_dispatch_target,
        platform_employee_actor,
    )

    platform = platform_employee_actor(runtime_context) if not runtime_context.get("tenant_id") else False
    if (not runtime_context.get("tenant_id") and not platform) or validate_actor_context(runtime_context):
        raise AgentModAuthorizationError("员工事件需要有效的原租户与登录授权")
    bindings = _trigger_recipient_bindings(event_type, data)
    if platform:
        bindings = {owner: binding for owner, binding in bindings.items() if management_dispatch_target(owner)}
    if not bindings:
        return data
    # The existing event log holds references and the digest of the original sealed
    # authority. Session credentials and approval tokens must never travel on the bus or log.
    scope = {
        key: runtime_context[key]
        for key in (
            "user_id",
            "actor_id",
            "tenant_id",
            "mod_id",
            "active_mod_id",
            "employee_id",
            "employee_tool_allowlist",
            "mutation_policy",
            "workspace_id",
            "workspace_path",
            "service_source",
            "template_base_dir",
            "route_module",
        )
        if key in runtime_context
    }
    scope.setdefault("tenant_id", "")
    if any(binding.required_autonomy_level is not None for _, binding in bindings.values()):
        # Freeze the publisher's host-resolved identity before the bus can delay delivery.
        scope["life_id"] = _event_life_id(runtime_context)
    if origin := runtime_context.get("run_id"):
        scope["trigger_origin"] = {
            "run_id": str(origin),
            "task_id": str(runtime_context.get("task_id") or ""),
        }
    delegated = "_credential_authorization" in runtime_context
    if delegated and not origin:
        raise AgentModAuthorizationError("委托凭据需要可验证的原任务回执")
    sealed = {
        k: runtime_context[k]
        for k in ("_actor_authorization", "_mod_authorization", "_credential_authorization")
        if k in runtime_context
    }
    receipt = {
        "scope": scope,
        "session_row_id": sealed["_actor_authorization"]["session_row_id"],
        "authority_digest": canonical_hash({**scope, **sealed}),
        "delegated": delegated,
        "recipients": {employee: digest for employee, (digest, _) in bindings.items()},
        "event_digest": canonical_hash([event_type, data]),
    }
    locator = uuid4().hex
    with get_host_db() as db:
        db.add(
            NeuroEventLog(
                created_at=utc_now_naive(),
                event_type=event_type,
                source=_SOURCE,
                domain="employee",
                side_effect="authorized",
                correlation_id=locator,
                payload=json.dumps(receipt, allow_nan=False),
            )
        )
    return {**data, EVENT_RECEIPT: locator}


def _original_trigger_context(source: dict[str, Any], db) -> dict[str, Any] | None:
    """Rebuild current authority from the host session, and match its original sealed digest."""
    from app.db.models.user import Session
    from app.infrastructure.auth.agent_mod_scope import (
        AgentModAuthorizationError,
        bind_agent_actor_scope,
        bind_agent_mod_scope,
    )

    context = dict(source["scope"])
    session = db.get(Session, source["session_row_id"])
    if session is None:
        return None
    identity = {
        "session_id": session.session_id,
        "user_id": str(context["user_id"]),
        "mod_id": str(context.get("mod_id") or context.get("active_mod_id") or ""),
    }
    try:
        context["_actor_authorization"] = bind_agent_actor_scope(
            **identity, execution_tenant_id=str(context["tenant_id"])
        )
        if identity["mod_id"]:
            context["_mod_authorization"] = bind_agent_mod_scope(**identity)
    except AgentModAuthorizationError:
        return None
    if source["delegated"]:
        from app.application.agent_orchestrator.run_repository import get_agent_run_repository
        from app.application.agent_orchestrator.task_models import tenant_id_of_run

        parent = get_agent_run_repository().get(context["trigger_origin"]["run_id"])
        if (
            parent is None
            or parent.user_id != identity["user_id"]
            or tenant_id_of_run(parent) != str(context["tenant_id"])
        ):
            return None
        context["_credential_authorization"] = (parent.metadata.get("runtime_context") or {}).get(
            "_credential_authorization"
        )
    return context if canonical_hash(context) == source["authority_digest"] else None


def _make_handler(employee_id: str, binding: TriggerBinding):
    def handle(event: Any) -> None:
        from app.application.agent_orchestrator import AgentOrchestrator
        from app.application.agent_orchestrator.runtime_context import without_runtime_identity
        from app.application.agent_orchestrator.tool_permission import actor_tool_denial
        from app.application.agent_orchestrator.unified_task import create_unified_task
        from app.application.employee_runtime.metrics import record_employee_trigger
        from app.infrastructure.auth.agent_mod_scope import validate_actor_context
        from app.infrastructure.tenant_scope import tenant_scope
        from app.infrastructure.workspace import workspace_root
        event_type = getattr(event, "event_type", "")
        if (
            event_type not in binding.event_types
            or not _event_matches_employee(event, employee_id)
            or not isinstance(event.payload, dict)
        ):
            return
        payload = dict(event.payload)
        if event_type == EVENT_TASK_FAILED and (
            payload.get("origin_employee_id") == employee_id or payload.get("retryable") is False
        ):
            return
        locator = payload.pop(EVENT_RECEIPT, None)
        if not isinstance(locator, str) or len(locator) != 32:
            return
        with get_host_db() as db:
            row = (
                db.query(NeuroEventLog)
                .filter_by(
                    correlation_id=locator,
                    event_type=event_type,
                    source=_SOURCE,
                    domain="employee",
                    side_effect="authorized",
                )
                .one_or_none()
            )
            if row is None:
                return
            source = json.loads(row.payload)
            current = _trigger_recipient_bindings(event_type, payload).get(employee_id)
            if (
                source["event_digest"] != canonical_hash([event_type, payload])
                or employee_id not in source["recipients"]
                or current is None
                or current[0] != source["recipients"][employee_id]
            ):
                return
            context = _original_trigger_context(source, db)
        if context is None or validate_actor_context(context):
            return
        # Re-read the installed policy, not the stale subscription or payload.
        original_life_id = context.pop("life_id", None)
        if not _autonomy_event_allowed(context, current[1].required_autonomy_level, original_life_id):
            return
        task = str(
            payload.get("task") or payload.get("message") or f"事件触发 remediation：{event_type}"
        )
        inputs = without_runtime_identity(payload)
        for key in (
            "runtime_context",
            "_runtime_context",
            "agent_run_id",
            "run_id",
            "task_id",
            "call_id",
            "turn_id",
            "session_id",
            "idempotency_key",
            "approved_write",
            "allow_write",
            "write_token",
            "approval_token",
            "action_id",
            "chat_approval_mode",
        ):
            inputs.pop(key, None)
        inputs.update(employee_id=employee_id, trigger_event=event_type)
        params = {"employee_id": employee_id, "task": task, "input": inputs}
        identifier = "employee_event_" + canonical_hash([locator, employee_id])
        context["_employee_event_binding"] = {
            "employee_id": employee_id,
            "event_type": event_type,
            "manifest_sha256": current[0],
            "required_autonomy_level": current[1].required_autonomy_level,
            **current[1].repair_limits(),
        }
        if current[1].required_autonomy_level is not None:
            context["_employee_event_binding"]["life_id"] = original_life_id
        context.update(
            source=_SOURCE,
            task_type="employee",
            turn_id=identifier,
            idempotency_key=identifier,
            workspace_root=str(workspace_root()),
        )
        with tenant_scope(int(context["tenant_id"]) if context.get("tenant_id") else None):
            if actor_tool_denial("employee", "execute", context, params):
                return
            admission = create_unified_task(
                orchestrator=AgentOrchestrator(),
                user_id=str(context["user_id"]),
                task_id=identifier,
                title=task,
                message=task,
                tool_id="employee",
                action="execute",
                params=params,
                runtime_context=context,
                dispatch_ready=True,
            )
        if not admission.deduplicated:
            record_employee_trigger(employee_id, event_type)

    return handle


def _unsubscribe_employee(bus: Any, employee_id: str) -> None:
    for _event_type, sub in _ACTIVE_SUBSCRIPTIONS.pop(employee_id, []):
        try:
            bus.unsubscribe(sub)
        except RECOVERABLE_ERRORS:
            logger.debug("unsubscribe employee trigger failed", exc_info=True)


def refresh_employee_triggers(pack_id: str | None = None) -> dict[str, Any]:
    """扫描已安装员工包并（重新）注册 NeuroBus 触发订阅。"""
    from app.mod_sdk.product_plane import automatic_employee_runtime_enabled

    enterprise_plane = not automatic_employee_runtime_enabled()
    try:
        from app.neuro_bus.bus import get_neuro_bus

        bus = get_neuro_bus()
    except RECOVERABLE_ERRORS:
        logger.debug("refresh_employee_triggers: NeuroBus unavailable", exc_info=True)
        return {"registered": [], "error": "NeuroBus unavailable"}

    pid_filter = str(pack_id or "").strip()
    registered: list[dict[str, Any]] = []
    active: set[str] = set()

    for pack in list_installed_pack_records():
        manifest = pack.get("manifest") or {}
        eid = str(pack.get("pack_id") or manifest.get("id") or "").strip()
        if not eid:
            continue
        if pid_filter and eid != pid_filter:
            continue

        _unsubscribe_employee(bus, eid)
        binding = _eligible_binding(pack)
        if binding is None:
            continue

        subs: list[tuple[str, Any]] = []
        for event_type in binding.event_types:
            handler = _make_handler(eid, binding)

            def employee_filter(event: Any, employee_id: str = eid) -> bool:
                return _event_matches_employee(event, employee_id)

            sub = bus.subscribe(
                event_type,
                handler,
                priority=5,
                is_async=False,
                filter_fn=employee_filter,
            )
            subs.append((event_type, sub))
            registered.append({"employee_id": eid, "event_type": event_type})

        if subs:
            _ACTIVE_SUBSCRIPTIONS[eid] = subs
            active.add(eid)
            logger.info("employee triggers registered (event_count=%d)", len(subs))

    for eid in list(_ACTIVE_SUBSCRIPTIONS):
        if (not pid_filter or eid == pid_filter) and eid not in active:
            _unsubscribe_employee(bus, eid)
    result = {
        "registered": registered,
        "active_employees": list(_ACTIVE_SUBSCRIPTIONS.keys()),
        "event_types": sorted({e for subs in _ACTIVE_SUBSCRIPTIONS.values() for e, _ in subs}),
    }
    if enterprise_plane:
        result["disabled_by_product_plane"] = not bool(_ACTIVE_SUBSCRIPTIONS)
    return result


def publish_employee_task_failed(
    employee_id: str,
    *,
    task: str = "",
    message: str = "",
    extra: dict[str, Any] | None = None,
    runtime_context: dict[str, Any] | None = None,
) -> bool:
    """辅助：发布员工任务失败事件（供 executor / 外部调用）。"""
    try:
        from app.neuro_bus.bus import get_neuro_bus
        from app.neuro_bus.events.events_base import NeuroEvent

        payload = dict(extra or {})
        payload["origin_employee_id"] = employee_id
        payload.update(
            {
                "employee_id": employee_id,
                "task": task,
                "message": message,
            }
        )
        payload.pop(EVENT_RECEIPT, None)
        if runtime_context:
            payload = bind_employee_event(EVENT_TASK_FAILED, payload, runtime_context)
        event = NeuroEvent(EVENT_TASK_FAILED, payload)
        try:
            published = get_neuro_bus().publish(event)
        except BOUNDARY_ERRORS:
            logger.debug("publish_employee_task_failed skipped", exc_info=True)
            return False
        return bool(published)
    except RECOVERABLE_ERRORS:
        logger.debug("publish_employee_task_failed skipped", exc_info=True)
        return False


__all__ = [
    "EVENT_COVERAGE_MISSED",
    "EVENT_QUALITY_FAILED",
    "EVENT_TASK_FAILED",
    "publish_employee_task_failed",
    "refresh_employee_triggers",
]
