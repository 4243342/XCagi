"""SQLAlchemy persistence for Agent runs, tasks, events, and controls."""

from __future__ import annotations

import copy
import json
import threading
from collections.abc import Callable, Hashable, Iterator
from contextlib import ExitStack, closing, contextmanager
from dataclasses import asdict
from typing import Any, cast

from sqlalchemy import JSON, String, Table, and_, case, func, literal, or_, select, text
from sqlalchemy import cast as sql_cast
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.application.agent_orchestrator import run_terminal_metrics
from app.application.agent_orchestrator.run_events import events_after, sequence_run_events
from app.application.agent_orchestrator.run_models import (
    AgentRun,
    LLMCall,
    RunContextScope,
    RunEvent,
    utc_now_iso,
)
from app.application.agent_orchestrator.run_record_mapping import (
    _command_record_to_model,
    _record_to_run,
    _task_record_to_model,
)
from app.application.agent_orchestrator.run_state_dimensions import (
    _run_evidence_snapshot as _run_evidence_snapshot,
)
from app.application.agent_orchestrator.run_state_dimensions import assert_no_active_success
from app.application.agent_orchestrator.run_state_dimensions import (
    valid_control_update as valid_control_update,
)
from app.application.agent_orchestrator.run_state_dimensions import (
    valid_stream_interruption_update as valid_stream_interruption_update,
)
from app.application.agent_orchestrator.run_state_dimensions import (
    valid_stream_tool_audit_update as valid_stream_tool_audit_update,
)
from app.application.agent_orchestrator.task_context import task_id_of_run
from app.application.agent_orchestrator.task_models import (
    AgentTask,
    TaskControlAction,
    TaskControlCommand,
    _project_task,
    acknowledge_task_projection,
    assert_backfill_run_authority,
    control_stops_execution,
    mod_id_of_run,
    task_from_run,
    tenant_id_of_run,
)
from app.domain.task_lifecycle.adapters import (
    AGENT_TERMINAL_STATES,
    LegacyTransitionError,
    assert_legacy_transition,
    canonicalize,
)
from app.infrastructure.persistence.agent_run_scope_projection import (
    postgres_recent_task_refs,
    postgres_run_scopes,
)

_TENANT_PATH = "$.metadata.runtime_context.tenant_id"
_MOD_PATH = "$.metadata.runtime_context._mod_authorization.mod_id"


def _validate_run_status(status: str) -> None:
    if not isinstance(status, str) or status != status.strip().lower():
        raise LegacyTransitionError(f"AgentRun 状态必须使用标准拼写: {status!r}")
    canonicalize("agent", status)


def _sqlite_identity_columns(column, *paths: str):
    strict_json = func.json_valid(column) == 1
    # Multi-path JSON1 extraction preserves scalar types. Non-strict rows use
    # the existing mapper, which accepts Python JSON values such as NaN.
    return (
        case((strict_json, func.json_extract(column, *paths))).label("identity_json"),
        case((~strict_json, column)).label("payload_json"),
    )


def _sqlite_identity_candidates(column, path: str, expected: str):
    # Only reject definite mismatches in SQL. The mapper compares uncommon
    # non-string identities using the same conversion as existing task records.
    return case(
        (
            func.json_valid(column) == 1,
            or_(
                func.coalesce(func.json_extract(column, path), "") == expected,
                func.json_type(column, path).not_in(("text", "null")),
            ),
        ),
        else_=True,
    )


def _postgres_task_candidates(column, task_ids: set[str]):
    """Filter unrelated runs before decoding payloads for both scope and detail reads."""
    valid = func.pg_input_is_valid(column, "jsonb")
    # Keep casts within the guarded CASE, not separate WHERE
    # conditions that a planner may reorder. JSONB validity also
    # leaves unsupported Unicode/numbers to the original mapper.
    document = sql_cast(column, JSON)
    path = ("metadata", "task_context", "task_id")
    value = func.json_extract_path_text(document, *path)
    kind = func.json_typeof(func.json_extract_path(document, *path))
    # PostgreSQL text parameters cannot encode these identities.
    # Such JSON strings fail JSONB validity and use the fallback.
    text_ids = [
        task_id
        for task_id in sorted(task_ids)
        if "\x00" not in task_id
        and not any("\ud800" <= character <= "\udfff" for character in task_id)
    ]
    return case(
        (valid, or_(func.coalesce(value, "").in_(text_ids), kind.not_in(("string", "null")))),
        else_=True,
    )


def _runtime_scope_candidates(column, scope: RunContextScope, dialect: str, query):
    """Prefilter by owner and scope. Retain legacy and ambiguous rows for RunContextScope.matches."""
    if dialect == "sqlite":
        valid = func.json_valid(column) == 1
        sqlite_payload = case((valid, column), else_="{}")

        def field(key):
            path = f"$.metadata.runtime_context.{key}"
            value = func.json_extract(sqlite_payload, path)
            kind = func.json_type(sqlite_payload, path)
            kind = case(
                (and_(kind == "integer", func.typeof(value) != "integer"), "real"),
                else_=kind,
            )
            return value, kind

        revision = field("_conversation_revision")[0] == scope.revision
    elif dialect == "postgresql":
        from sqlalchemy.dialects.postgresql import JSONB

        from app.db.models.agent import AgentRunRecord

        # Parse the owner-filtered payload once. SQL NULL retains malformed legacy
        # rows for the mapper. JSON preserves the original numeric spelling.
        context = func.json_extract_path(sql_cast(column, JSON), "metadata", "runtime_context")
        scoped = query.with_entities(
            AgentRunRecord.run_id,
            case(
                (func.pg_input_is_valid(column, "jsonb"), func.coalesce(context, sql_cast(literal("{}"), JSON)))
            ).label("ctx"),
        ).cte().prefix_with("MATERIALIZED", dialect="postgresql")
        valid = scoped.c.ctx.is_not(None)

        def field(key):
            value = func.json_extract_path_text(scoped.c.ctx, key)
            kind = func.json_typeof(func.json_extract_path(scoped.c.ctx, key))
            return value, case(
                (kind == "string", "text"),
                (
                    and_(kind == "number", value.op("~")(r"^(0|-?[1-9][0-9]*)$")),
                    "integer",
                ),
                (kind == "boolean", value),
                else_=kind,
            )

        saved = sql_cast(func.json_extract_path(scoped.c.ctx, "_conversation_revision"), JSONB)
        revision = saved == sql_cast(literal(str(int(scope.revision))), JSONB)
        if scope.revision in (0, 1):
            revision = or_(revision, saved == sql_cast(literal("true" if scope.revision else "false"), JSONB))
    else:
        return True

    predicates = [revision]
    for keys, expected in (
        (("tenant_id",), scope.tenant_id),
        (("mod_id", "active_mod_id"), scope.mod_id),
        (("session_id", "conversation_id"), scope.session_id),
    ):
        fields = [field(key) for key in keys]
        values = [
            case(
                (kind == "text", func.nullif(value, "")),
                (kind == "integer", func.nullif(sql_cast(value, String), "0")),
                (kind == "true", "True"),
            )
            for value, kind in fields
        ]
        if keys == ("tenant_id",):
            # Continuation uses str(saved.get("tenant_id")), without the
            # truthy fallback used by Mod/session aliases and active views.
            value, kind = fields[0]
            values = [
                case(
                    (kind == "text", value),
                    (kind == "integer", sql_cast(value, String)),
                    (kind == "true", "True"),
                    (kind == "false", "False"),
                    else_="None",
                )
            ]
        predicates.append(
            or_(
                func.coalesce(*values, "") == expected,
                *(kind.not_in(("text", "integer", "true", "false", "null")) for _, kind in fields),
            )
        )
    matches = case((valid, and_(*predicates)), else_=True)
    if dialect == "postgresql":
        return AgentRunRecord.run_id.in_(select(scoped.c.run_id).where(matches))
    return matches


def _use_total_cost_cursor_plan(db: Session) -> None:
    """Use the total-cost plan for filtered, server-cursor run scans."""
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SET LOCAL cursor_tuple_fraction = 1.0"))


def _explicit_task_id(run: AgentRun) -> str:
    context = run.metadata.get("task_context")
    return str(context.get("task_id") or "") if isinstance(context, dict) else ""


def same_run_generation(run: AgentRun, previous: AgentRun) -> bool:
    def context(value):
        return {
            key: item
            for key, item in (value.metadata.get("runtime_context") or {}).items()
            # Tool observations are appended while registered child runs write
            # their original parent links. They do not create a new authority
            # generation or authorize discarding those concurrent receipts.
            if key not in {"run_id", "agent_run_id", "untrusted_sources", "context_summary"}
        }

    return (run.run_id, run.user_id, run.created_at, context(run)) == (
        previous.run_id,
        previous.user_id,
        previous.created_at,
        context(previous),
    )


def _planning_generation(run: AgentRun) -> str:
    context = run.metadata.get("runtime_context") or {}
    return str(context.get("_planning_clarification_snapshot") or "") or next(
        (
            event.event_id
            for event in reversed(run.events)
            if event.event_type == "run.clarification_resumed"
            and event.data.get("kind") == "planning_scope"
        ),
        "",
    )


def _valid_planning_replacement(run: AgentRun, previous: AgentRun) -> bool:
    from app.application.agent_orchestrator.clarification import (
        find_waiting_step,
        is_planning_clarification,
    )
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest as canonical_hash

    waiting = find_waiting_step(previous)
    event = run.events[-1] if run.events else None
    return bool(
        waiting is not None
        and is_planning_clarification(previous, waiting)
        and run.plan_id == previous.plan_id
        and not run.tool_calls
        and (run.metadata.get("runtime_context") or {}).get("_planning_clarification_snapshot")
        == canonical_hash(previous.to_dict())
        and event is not None
        and event.event_type == "run.clarification_resumed"
        and event.data.get("kind") == "planning_scope"
        and event.data.get("step_id") == waiting.step_id
    )


def _preserve_llm_receipts(run: AgentRun, previous: AgentRun | None) -> None:
    from app.application.agent_orchestrator.run_model_support import (
        merge_llm_call,
        refresh_llm_totals,
    )
    from app.domain.task_lifecycle.budget import refresh_ai_budget_metadata

    snapshots = [run, *([previous] if previous else [])]
    total_floor = max(
        int(snapshot.metadata.get("ai_cost_units_total") or 0) for snapshot in snapshots
    )
    non_model_cost = max(
        int(snapshot.metadata.get("ai_cost_units_total") or 0)
        - sum(
            int(call.cost_units or 0)
            for call in {call.call_id: call for call in snapshot.llm_calls}.values()
        )
        for snapshot in snapshots
    )
    calls: dict[str, LLMCall] = {}
    for call in [*(previous.llm_calls if previous else []), *run.llm_calls]:
        prior = calls.get(call.call_id)
        calls[call.call_id] = merge_llm_call(prior, call) if prior else copy.deepcopy(call)
    run.llm_calls = list(calls.values())
    if run.llm_calls:
        # Child accounting can precede display projections of its tool calls.
        # Retain that original amount while adding newly observed model costs.
        run.metadata["cost_units_total"] = max(
            sum(int(call.cost_units or 0) for call in run.tool_calls),
            *(int(snapshot.metadata.get("cost_units_total") or 0) for snapshot in snapshots),
        )
        refresh_llm_totals(run)
        run.metadata["ai_cost_units_total"] = max(
            total_floor,
            run.metadata["ai_cost_units_total"],
            non_model_cost + run.metadata["llm_cost_units_total"],
        )
        refresh_ai_budget_metadata(run)
        # Refresh projections after terminal-output preservation. They are
        # derived from the retained receipts, never independent state writers.
        previous_output = previous.final_output if previous is not None else {}
        if "llm_calls" in run.final_output or "llm_calls" in previous_output:
            run.final_output["llm_calls"] = [call.to_dict() for call in run.llm_calls]
        for key in ("llm_token_total", "llm_cost_units_total", "ai_cost_units_total"):
            if key in run.final_output or key in previous_output:
                run.final_output[key] = run.metadata[key]


def _preserve_hierarchy_evidence(run: AgentRun, previous: AgentRun | None, *, cas: bool) -> None:
    """A hierarchy is an original-run plan, not a replaceable display projection."""
    from app.domain.task_lifecycle.replanning import preserve_replanning_evidence

    preserve_replanning_evidence(run, previous, cas=cas)
    key, event_type = "runtime_hierarchy", "runtime.hierarchy.revised"
    prior = previous.metadata.get(key) if previous else None
    current = run.metadata.get(key)
    old_events = {
        event.event_id: event
        for event in (previous.events if previous else [])
        if event.event_type == event_type
    }
    incoming = [event for event in run.events if event.event_type == event_type]
    owner_key, owner_event = "runtime_hierarchy_owner_run_id", "runtime.hierarchy.owner"
    old_owner = previous.metadata.get(owner_key) if previous else None
    owner_events = {
        event.event_id: event
        for event in (previous.events if previous else [])
        if event.event_type == owner_event
    }
    if not cas:
        if old_owner is None:
            run.metadata.pop(owner_key, None)
        else:
            run.metadata[owner_key] = old_owner
        if prior is None:
            run.metadata.pop(key, None)
        else:
            run.metadata[key] = copy.deepcopy(prior)
        if previous is not None and (prior is not None or old_owner is not None):
            # All hierarchy actions publish through the binding CAS; ordinary
            # stale saves cannot erase their calls or free their reservations.
            previous_runtime = previous.metadata.get("xiaox_runtime") or {}
            runtime = run.metadata.setdefault("xiaox_runtime", {})
            runtime["calls"] = copy.deepcopy(previous_runtime.get("calls") or {})
            run.metadata["reserved_cost_units"] = previous.metadata.get("reserved_cost_units", 0)
        run.events = [
            event
            for event in run.events
            if (event.event_type != event_type or event.event_id in old_events)
            and (event.event_type != owner_event or event.event_id in owner_events)
        ]
        return
    new_owner = run.metadata.get(owner_key)
    new_owner_events = [
        event
        for event in run.events
        if event.event_type == owner_event and event.event_id not in owner_events
    ]
    for event in run.events:
        if (
            event.event_id in owner_events
            and event.to_dict() != owner_events[event.event_id].to_dict()
        ):
            raise ValueError("persisted hierarchy owner event cannot change")
    if old_owner is not None and new_owner != old_owner:
        raise ValueError("original hierarchy owner cannot change")
    if new_owner != old_owner:
        if len(new_owner_events) != 1 or any(
            new_owner_events[0].data.get(field) != expected
            for field, expected in (("root_run_id", run.run_id), ("owner_run_id", new_owner))
        ):
            raise ValueError("hierarchy owner requires original root SQL event")
    elif new_owner_events:
        raise ValueError("duplicate hierarchy owner event")
    for event in incoming:
        if event.event_id in old_events and event.to_dict() != old_events[event.event_id].to_dict():
            raise ValueError("persisted hierarchy revision cannot change")
    new_events = [event for event in incoming if event.event_id not in old_events]
    if previous and prior:
        calls = (run.metadata.get("xiaox_runtime") or {}).get("calls") or {}
        for call_id, original in (
            (previous.metadata.get("xiaox_runtime") or {}).get("calls", {}).items()
        ):
            if original.get("goal_node_id") and any(
                calls.get(call_id, {}).get(field) != original.get(field)
                for field in (
                    "goal_node_id",
                    "hierarchy_plan_version",
                    "hierarchy_parent_node_id",
                    "narrowed_allowed_actions",
                    "context_keys",
                    "repair_source_node_ids",
                    "fingerprint",
                    "child_task_id",
                )
            ):
                raise ValueError("issued hierarchy action identity cannot change")
    if current == prior:
        if new_events:
            raise ValueError("hierarchy revision event requires a committed plan change")
        return
    if previous is None or current is None or len(new_events) != 1:
        raise ValueError("hierarchy revision requires the original snapshot CAS and event")
    from app.domain.task_lifecycle.agent_runtime_contract import (
        canonical_digest,
        validate_runtime_goal,
    )
    from app.domain.task_lifecycle.hierarchy import revise_hierarchy
    from app.domain.task_lifecycle.replanning_outcomes import original_obligations

    validate_runtime_goal(previous)
    event = new_events[0]
    contract = previous.metadata["runtime_goal_contract"]
    runtime = previous.metadata.get("xiaox_runtime") or {}
    proposal = event.data.get("proposal")
    if not isinstance(proposal, dict):
        raise ValueError("hierarchy revision requires the original proposal")
    expected = revise_hierarchy(
        prior,
        proposal,
        original_goal=contract["request"]["text"],
        calls=runtime.get("calls") or {},
        allowed_actions=runtime.get("allowed_actions"),
        budget_units=previous.metadata.get("ai_cost_budget_units"),
        original_obligations=original_obligations(previous),
    )
    expected.update(
        owner_run_id=previous.run_id,
        root_run_id=(previous.metadata.get("task_context") or {}).get("root_run_id")
        or (previous.metadata.get("runtime_context") or {}).get("root_run_id")
        or previous.run_id,
        goal_contract_digest=contract["digest"],
    )
    if (
        expected != current
        or event.run_id != run.run_id
        or event.data.get("version") != expected["version"]
        or event.data.get("previous_digest") != canonical_digest(prior)
        or event.data.get("plan_digest") != canonical_digest(expected)
    ):
        raise ValueError("hierarchy plan must derive from its original revision and goal")


def _preserve_task_complexity(run: AgentRun, previous: AgentRun, *, cas: bool) -> None:
    """Keep classification history on the original run; only its CAS advances it."""
    from app.domain.task_lifecycle.agent_runtime_contract import (
        canonical_digest,
        validate_runtime_goal,
    )
    from app.domain.task_lifecycle.task_complexity import TASK_COMPLEXITY_PROTOCOL

    keys = (
        "task_complexity",
        "task_complexity_config",
        "task_complexity_feedback",
        "task_complexity_reassessment",
    )
    old_events = {
        event.event_id: event
        for event in previous.events
        if event.event_type.startswith("runtime.complexity.")
    }
    incoming_events = [
        event for event in run.events if event.event_type.startswith("runtime.complexity.")
    ]
    for event in run.events:
        prior = old_events.get(event.event_id)
        if prior is not None and event.to_dict() != prior.to_dict():
            raise ValueError("task complexity history cannot change")
    added = [event for event in incoming_events if event.event_id not in old_events]
    if not cas:
        if added:
            raise ValueError("task complexity observations require the original run CAS")
        for key in keys:
            if key in previous.metadata:
                run.metadata[key] = copy.deepcopy(previous.metadata[key])
            else:
                run.metadata.pop(key, None)
        return
    config = run.metadata.get("task_complexity_config")
    old_config = previous.metadata.get("task_complexity_config")
    if config != old_config and (
        old_config is not None
        or not isinstance(config, dict)
        or set(config) - {"enabled", "protocol", "model_capacities"}
        or type(config.get("enabled")) is not bool
        or config.get("protocol") != TASK_COMPLEXITY_PROTOCOL
        or not isinstance(config.get("model_capacities", {}), dict)
        or any(
            key not in {"context_window", "max_output_tokens"}
            or type(value) is not int
            or not 0 < value <= 10_000_000
            for key, value in (config.get("model_capacities") or {}).items()
        )
    ):
        raise ValueError("task complexity configuration is frozen")
    current, old = run.metadata.get("task_complexity"), previous.metadata.get("task_complexity")
    assessments = [event for event in added if event.event_type == "runtime.complexity.assessed"]
    if current != old:
        revision = current.get("revision") if isinstance(current, dict) else None
        old_revision = old.get("revision", 0) if isinstance(old, dict) else 0
        goal_digest = validate_runtime_goal(run)
        if (
            not isinstance(current, dict)
            or current.get("protocol") != TASK_COMPLEXITY_PROTOCOL
            or current.get("run_id") != run.run_id
            or current.get("goal_digest") != goal_digest
            or (
                previous.metadata.get("runtime_goal_contract") is not None
                and validate_runtime_goal(previous) != goal_digest
            )
            or type(revision) is not int
            or type(old_revision) is not int
            or not isinstance(config, dict)
            or config.get("enabled") is not True
        ):
            raise ValueError("task complexity assessment identity is invalid")
        initial = (
            old is None
            and revision == 0
            and current.get("status") == "unknown"
            and current.get("level") is None
            and current.get("source") == "awaiting_sdk_semantics"
            and "assessment_id" not in current
            and not assessments
        )
        if not initial and (
            revision != old_revision + 1
            or not 1 <= revision <= 32
            or len(assessments) != 1
            or assessments[0].run_id != run.run_id
            or assessments[0].data.get("assessment") != current
            or current.get("assessment_id")
            != canonical_digest(
                [
                    run.run_id,
                    current["goal_digest"],
                    revision,
                    {key: value for key, value in current.items() if key != "assessment_id"},
                ]
            )
        ):
            raise ValueError("task complexity revision requires its original assessment event")
    elif assessments:
        raise ValueError("task complexity event has no new assessment")
    feedback_events = [
        event for event in added if event.event_type == "runtime.complexity.feedback"
    ]
    feedback = run.metadata.get("task_complexity_feedback")
    if feedback != previous.metadata.get("task_complexity_feedback"):
        if (
            not isinstance(feedback, dict)
            or not isinstance(current, dict)
            or feedback.get("status") != "observed"
            or feedback.get("exported") is not True
            or any(
                feedback.get(key) != current.get(key)
                for key in (
                    "run_id",
                    "goal_digest",
                    "assessment_id",
                )
            )
            or len(feedback_events) != 1
            or feedback_events[0].run_id != run.run_id
            or feedback_events[0].data.get("sample_id") != feedback.get("sample_id")
            or feedback_events[0].data.get("evidence_digest")
            != canonical_digest(
                {key: value for key, value in feedback.items() if key != "exported"}
            )
        ):
            raise ValueError("task complexity feedback requires its original evidence event")
    elif feedback_events:
        raise ValueError("task complexity event has no new feedback")
    if len(added) != len(assessments) + len(feedback_events):
        raise ValueError("unknown task complexity observation")


def preserve_run_evidence(
    run: AgentRun,
    previous: AgentRun | None,
    *,
    allow_safe_retry: bool = False,
    allow_planning_replacement: bool = False,
    allow_verified_xiaox_recovery: bool = False,
    allow_checkpoint_recovery: bool = False,
    allow_plan_revision: bool = False,
) -> None:
    """Keep receipts across mutable context updates; only a verified CAS replaces a plan."""
    from app.application.agent_orchestrator.run_state_dimensions import preserve_phase_evidence
    from app.application.agent_runtime.verification_budget import preserve_time_budget

    submitted_approval = run.metadata.get("approval_receipt")
    # Validate original time authority against the submitted data before phase
    # preservation can restore or hide any removed fields.
    preserve_time_budget(run, previous)
    if previous is not None:
        preserve_phase_evidence(
            run, previous, cas=allow_planning_replacement or allow_verified_xiaox_recovery
        )
    _validate_run_status(run.status)
    _preserve_hierarchy_evidence(run, previous, cas=allow_planning_replacement)
    from app.infrastructure.xiaox.plan_migrations import preserve_migration_evidence

    preserve_migration_evidence(run, previous, cas=allow_planning_replacement)
    if previous is None:
        if allow_verified_xiaox_recovery or allow_checkpoint_recovery:
            raise ValueError("恢复投影必须绑定已存在的原任务")
        _preserve_llm_receipts(run, None)
        return
    _validate_run_status(previous.status)
    events_after(previous.run_id, previous.events)
    _preserve_task_complexity(run, previous, cas=allow_planning_replacement)
    old = previous.metadata
    settled_xiaox = bool(
        allow_verified_xiaox_recovery
        and previous.metadata.get("runtime_type") == "xiaox"
        and previous.status in {"running", "waiting_user", "unknown"}
        and (old.get("recovery") or {}).get("state") == "manual_reconciliation_required"
        and not old.get("stream_interruption")
        and not run.metadata.get("recovery")
        and not run.metadata.get("non_retryable")
        and (run.final_output.get("xiaox_result") or {}).get("exit_status")
        == "continuation_pending"
        and any(event.event_type == "runtime.reconciliation.verified" for event in run.events)
    )
    projected_xiaox = False
    if allow_verified_xiaox_recovery:
        from app.infrastructure.xiaox.receipt_projection import valid_receipt_projection_update

        # The paired SQL boundary has fenced the original queue and child rows.
        # Recompute its precise projection before any receipt merge changes it.
        projected_xiaox = valid_receipt_projection_update(
            run, previous, verified_child_recovery=settled_xiaox
        )
        if not projected_xiaox:
            raise LegacyTransitionError(
                "Xiaox recovery requires the verified original receipt projection"
            )
    from app.application.agent_orchestrator.verification_integrity import (
        preserve_verification_receipts,
        unchanged_receipt_observation,
        verified_pending_settlement,
    )

    preserve_verification_receipts(run, previous, submitted_approval=submitted_approval)
    if (run.run_id, run.user_id, run.created_at, tenant_id_of_run(run), mod_id_of_run(run)) != (
        previous.run_id,
        previous.user_id,
        previous.created_at,
        tenant_id_of_run(previous),
        mod_id_of_run(previous),
    ):
        raise ValueError("run identity cannot change")
    if (task_id := _explicit_task_id(previous)) and _explicit_task_id(run) != task_id:
        raise LegacyTransitionError("run task identity cannot change")
    from app.application.agent_orchestrator.run_model_support import preserve_model_requests

    preserve_model_requests(run, previous, compare_and_swap=allow_planning_replacement)
    from app.infrastructure.xiaox.lifecycle import preserve_lifecycle_evidence

    preserve_lifecycle_evidence(run, previous, cas=allow_planning_replacement)
    from app.application.agent_orchestrator.plan_revision_storage import preserve_revision_evidence

    preserve_revision_evidence(
        run,
        previous,
        allow_revision=allow_plan_revision,
        allow_cas=allow_planning_replacement,
    )
    generation, prior_generation = _planning_generation(run), _planning_generation(previous)
    if generation or prior_generation:
        if generation != prior_generation:
            if not allow_planning_replacement or not _valid_planning_replacement(run, previous):
                raise ValueError(
                    "planning generation replacement requires the original snapshot CAS"
                )
            assert_legacy_transition("agent", previous.status, run.status)
            _preserve_llm_receipts(run, previous)
            return
    from app.application.super_employee.para_recovery import can_settle

    settled_para = allow_planning_replacement and can_settle(run, previous)
    settled_pending = allow_planning_replacement and verified_pending_settlement(run, previous)
    if old.get("non_retryable") and not (
        settled_pending or settled_para or settled_xiaox or allow_plan_revision
    ):
        run.metadata["non_retryable"] = True
    recovery = {
        **(
            {}
            if settled_pending or settled_para or settled_xiaox
            else copy.deepcopy(old.get("recovery") or {})
        ),
        **(run.metadata.get("recovery") or {}),
    }
    if (old.get("recovery") or {}).get("state") == "manual_reconciliation_required" and not (
        settled_para or settled_xiaox
    ):
        recovery["state"] = "manual_reconciliation_required"
    if recovery:
        run.metadata["recovery"] = recovery
    interruption = old.get("stream_interruption")
    if interruption:
        incoming = run.metadata.get("stream_interruption") or interruption
        state = copy.deepcopy(interruption if not interruption.get("worker_pending") else incoming)
        state.update(business_outcome="unknown", replay_allowed=False)
        run.metadata["stream_interruption"] = state
        run.metadata["non_retryable"] = True
        run.metadata.setdefault("recovery", {}).update(
            state="manual_reconciliation_required", stream_interruption=copy.deepcopy(state)
        )
        run.final_output["stream_interruption"] = copy.deepcopy(state)
    audit = {item["sequence"]: copy.deepcopy(item) for item in old.get("stream_tool_audit", [])}
    for item in run.metadata.get("stream_tool_audit", []):
        if item["sequence"] in audit and audit[item["sequence"]] != item:
            raise ValueError("stream tool receipt sequence already has different evidence")
        audit[item["sequence"]] = item
    if audit:
        run.metadata["stream_tool_audit"] = [audit[key] for key in sorted(audit)]
    if "receipt" in previous.final_output:
        run.final_output.setdefault("receipt", copy.deepcopy(previous.final_output["receipt"]))
    originals = old.get("child_results") or {}
    children = {}
    tenant = tenant_id_of_run(run)
    terminal = AGENT_TERMINAL_STATES
    for child_id, receipt in (run.metadata.get("child_results") or {}).items():
        if (
            not isinstance(receipt, dict)
            or receipt.get("parent_run_id") != run.run_id
            or receipt.get("tenant_id") != tenant
        ):
            raise ValueError("child result does not belong to this parent run")
        prior = originals.get(child_id)
        if prior is not None:
            if any(
                prior.get(key) != receipt.get(key)
                for key in ("parent_task_id", "parent_run_id", "tenant_id", "employee_id")
            ):
                raise ValueError("child result identity cannot change")
            if prior.get("status") in terminal:
                if receipt.get("status") not in terminal:
                    continue
                if prior != receipt:
                    raise ValueError("terminal child result cannot change")
        children[child_id] = receipt
    if originals and children:
        # Keep SQL order and shared references, copying only retained evidence.
        merged = {**originals, **children}
        memo = {id(originals): merged}
        for key, value in originals.items():
            if key not in children:
                merged[key] = copy.deepcopy(value, memo)
        children = merged
    if originals or children:
        run.metadata["child_results"] = children or copy.deepcopy(originals)
    if not allow_safe_retry and previous.status in terminal and "control" in old:
        # A delayed whole-run save may contribute receipts, but it cannot erase
        # or replace the command that permanently stopped the original run.
        run.metadata["control"] = copy.deepcopy(old["control"])
    from app.application.agent_orchestrator.result_verification import (
        preview_continuation_params,
    )

    # Keep the last call, including a later non-preview attempt on the same step.
    latest = {c.step_id: c for c in previous.tool_calls if isinstance(c.step_id, Hashable)}
    for field, identity in (("steps", "step_id"), ("tool_calls", "call_id")):
        incoming = {getattr(item, identity): item for item in getattr(run, field)}
        combined = {}
        for item in getattr(previous, field):
            key = getattr(item, identity)
            replacement = incoming.pop(key, None)
            resolved_approval = item.output.get("pending_approval") is True and any(
                event.event_type == "approval.resolved"
                and event.data.get("approval_request_id")
                in (item.output.get("approval") or {}).get("approval_request_ids", [])
                for event in run.events
            )
            preview_call = latest.get(key) if field == "steps" else None
            preview_pause = bool(
                preview_call is not None
                and replacement is not None
                and replacement.status == "waiting_user"
                and replacement.output == preview_call.output
                and replacement.params == preview_continuation_params(previous, item, preview_call)
            )
            if replacement is None:
                replacement = copy.deepcopy(item)
            elif (
                (
                    item.status == "failed"
                    and not (settled_para and field == "steps")
                    and not allow_plan_revision
                    and (
                        old.get("non_retryable")
                        or (old.get("recovery") or {}).get("state")
                        == "manual_reconciliation_required"
                        or item.output.get("outcome") == "unknown"
                        or item.output.get("reconciliation_required")
                    )
                )
                or (
                    (
                        item.status == "completed"
                        or (field == "tool_calls" and item.status == "failed")
                    )
                    and replacement.status != item.status
                    and not resolved_approval
                    and not preview_pause
                )
            ) and getattr(replacement, "attempt_count", 0) <= getattr(item, "attempt_count", 0):
                # Keep the executor's step/call object alive: repair and result
                # processing retain this reference across repository checkpoints.
                observation = (
                    unchanged_receipt_observation(item, replacement)
                    if field == "tool_calls"
                    else None
                )
                replacement.__dict__.update(copy.deepcopy(item.__dict__))
                if observation is not None:
                    replacement.metadata["verification"] = observation
            combined[key] = replacement
        combined.update(incoming)
        setattr(run, field, list(combined.values()))
    events = {event.event_id: copy.deepcopy(event) for event in previous.events}
    for event in run.events:
        if event.event_id not in events:
            # Only the locked SQL history assigns committed order. A new
            # local event may carry a provisional sequence from a failed
            # transaction or a stale concurrent snapshot; it has no SQL slot.
            event.sequence = 0
            events[event.event_id] = event
    run.events = list(events.values())
    if not (allow_safe_retry or settled_xiaox or allow_plan_revision) and (
        (previous.status in terminal and run.status != previous.status)
        or (previous.status == "unknown" and run.status != previous.status)
        or (
            previous.status in {"paused", "blocked"}
            and run.status in {"queued", "planning", "running", "retrying"}
            and (
                old.get("stream_interruption")
                or old.get("non_retryable")
                or (old.get("recovery") or {}).get("state") == "manual_reconciliation_required"
            )
        )
    ):
        run.status, run.error = previous.status, previous.error
        run.final_output = {**run.final_output, **copy.deepcopy(previous.final_output)}
    if run.status == "cancelled" and (
        run.metadata.get("non_retryable")
        or recovery.get("state") == "manual_reconciliation_required"
    ):
        run.error = "任务已停止继续执行；已有调用结果仍需人工核对"
    if any(call.metadata.get("verification_contract") for call in run.tool_calls):
        from app.application.agent_orchestrator.result_verification import project_verification

        # The visible verdict follows the receipts actually retained above,
        # including rejected attempts to rewrite an unknown execution.
        project_verification(run)
    if allow_checkpoint_recovery:
        if canonicalize("agent", previous.status) != "running" or run.status != "queued":
            raise LegacyTransitionError("安全检查点恢复仅允许原在途任务重新入队")
    elif not (
        projected_xiaox
        or (
            settled_pending
            and previous.status == "blocked"
            and canonicalize("agent", run.status) == "succeeded"
        )
    ):
        assert_legacy_transition(
            "agent", previous.status, run.status, retryable=allow_safe_retry or allow_plan_revision
        )
    _preserve_llm_receipts(run, previous)


def _run_schema_tables() -> tuple[Table, ...]:
    from app.db.models.agent import AgentRunRecord, AgentTaskCommandRecord, AgentTaskRecord

    return (
        cast(Table, AgentRunRecord.__table__),
        cast(Table, AgentTaskRecord.__table__),
        cast(Table, AgentTaskCommandRecord.__table__),
    )


def _sqlite_writer(db, model):
    """Only reuse the physical SQLite transaction on the same static mapper bind."""
    if (
        getattr(db.get_bind, "__func__", None) is Session.get_bind
        and db.bind is db.get_bind(mapper=model)
        and db.bind.dialect.name == "sqlite"
    ):
        conn = db.connection()
        if getattr(conn.connection.driver_connection, "in_transaction", False):
            return conn.get_nested_transaction() or conn.get_transaction()


class SQLAlchemyAgentRunRepository:
    def __init__(
        self,
        *,
        session_factory: Callable[[], Session] | None = None,
        auto_create: bool = True,
    ) -> None:
        self._session_factory = session_factory
        self._auto_create = auto_create
        self._schema_ready = False
        self._schema_bind: object | None = None
        self._schema_lock = threading.RLock()

    @property
    def allows_schema_setup(self) -> bool:
        """Native checkpoints share the repository's explicit provisioning policy."""
        return self._auto_create

    def save(self, run: AgentRun) -> AgentRun:
        self._ensure_schema()
        with self._session_scope() as db:
            self.save_in_session(db, run)
        return self.get(run.run_id) or copy.deepcopy(run)

    def get_for_execution(self, run_id: str) -> AgentRun | None:
        """Adopt pristine legacy children only before their original execution starts."""
        run = self.get(run_id)
        if (
            run is not None
            and run.status in {"queued", "waiting_user"}
            and (run.metadata.get("runtime_context") or {}).get("parent_run_id")
            and not run.metadata.get("subtask_contract")
        ):
            from app.application.agent_orchestrator.subtask_contract_migration import (
                migrate_unstarted_subtask,
            )

            return migrate_unstarted_subtask(self, run_id)
        return run

    def create_task_run(
        self, run: AgentRun, *, initial_only: bool = True, queue: Any = None
    ) -> tuple[AgentRun, bool]:
        """Publish once; False admits an exact attempt/child under its existing task."""
        from app.application.agent_orchestrator.subtask_contract_sql import lock_subtask_parent
        from app.application.agent_orchestrator.subtask_contracts import prepare_subtask_contract

        if queue is not None:
            from app.application.agent_orchestrator.worker_repository import (
                assert_shared_task_storage,
            )

            assert_shared_task_storage(self, queue)
            if run.status != "queued":
                raise ValueError("只有已准入且尚未执行的原任务可以首次入队")
        if self.get(run.run_id) is None:
            prepare_subtask_contract(run, self.get, initial_admission=True)
        if not initial_only:
            from app.db.models.agent import AgentRunRecord

            try:
                with self.transaction() as db:
                    lock_subtask_parent(db, run)
                    self._lock_task_record(db, task_from_run(run))
                    record = db.get(AgentRunRecord, run.run_id)
                    if record is not None:
                        current = self._record_to_run(record)
                        # The run may already belong to another task. Do not leave
                        # an admission-only task row or save a losing snapshot.
                        db.rollback()
                        if current is None:
                            raise ValueError("任务账本缺少执行记录")
                        return current, False
                    self.save_in_session(db, run)
                    if queue is not None:
                        queue.enqueue_in_session(
                            db, run, requested_by=run.user_id, require_new=True
                        )
            except IntegrityError:
                # Distinct task scopes can race on the same deterministic run ID.
                # The unique run row wins; the losing transaction creates nothing.
                current = self.get(run.run_id)
                if current is None:
                    raise
                return current, False
            return copy.deepcopy(run), True
        with self.transaction() as db:
            lock_subtask_parent(db, run)
            created = self._insert_task_record(db, task_from_run(run))
            if not created:
                from app.db.models.agent import AgentRunRecord

                task = self._task_query(db, run.user_id, task_id_of_run(run)).filter_by(
                    tenant_id=tenant_id_of_run(run)
                ).one()
                record = db.get(AgentRunRecord, task.active_run_id) if task.active_run_id else None
                current = self._record_to_run(record) if record is not None else None
                if current is None:
                    raise ValueError("任务账本缺少执行记录")
                return current, False
            if "_file_review_duty" in (run.metadata.get("runtime_context") or {}):
                from app.application.employee_runtime.file_review import claim_file_review

                claim_file_review(db, run)
            if "_inventory_review_duty" in (run.metadata.get("runtime_context") or {}):
                from app.application.employee_runtime.inventory_review import claim_inventory_review

                claim_inventory_review(db, run)
            self.save_in_session(db, run)
            if queue is not None:
                queue.enqueue_in_session(db, run, requested_by=run.user_id, require_new=True)
        return copy.deepcopy(run), True

    def save_stream_interruption_if_unchanged(self, run: AgentRun, previous: AgentRun) -> bool:
        return valid_stream_interruption_update(run, previous) and self.save_if_unchanged(
            run, previous
        )

    def save_if_unchanged(
        self,
        run: AgentRun,
        previous: AgentRun,
        *,
        allow_safe_retry: bool = False,
        skip_unchanged: bool = False,
        require_uncontrolled: bool = False,
        require_unleased: bool = False,
    ) -> bool:
        """CAS the complete snapshot, retaining the row lock through task persistence."""
        with self.transaction() as db:
            if require_unleased:
                from app.application.agent_orchestrator.task_execution_sql_repository import (
                    fence_unleased_observation,
                )

                if not fence_unleased_observation(db, run.run_id):
                    return False
            return self.save_if_unchanged_in_session(
                db, run, previous, allow_safe_retry=allow_safe_retry,
                skip_unchanged=skip_unchanged, require_uncontrolled=require_uncontrolled,
            )

    def commit_plan_revision(
        self,
        run: AgentRun,
        previous: AgentRun,
        *,
        parent: AgentRun | None = None,
        parent_previous: AgentRun | None = None,
    ) -> bool:
        """Publish original parent/child/queue together, fencing the old worker."""
        from app.application.agent_orchestrator.plan_revision_storage import (
            RevisionConflict,
            settle_revision_no_effects,
            validate_revision_parent,
            validate_revision_update,
        )
        from app.application.agent_orchestrator.resume_transaction import unresolved_effects
        from app.application.agent_orchestrator.task_execution_sql_repository import (
            SQLAlchemyTaskExecutionRepository,
        )
        from app.db.models.agent import AgentTaskCommandRecord, AgentTaskExecutionRecord
        from app.domain.task_lifecycle.adapters import execution_requeue_allowed
        from app.domain.task_lifecycle.control import SessionBook, TaskLifecycleError, remember

        validate_revision_parent(previous, parent, parent_previous)
        validate_revision_update(run, previous)
        queue = SQLAlchemyTaskExecutionRepository(
            session_factory=self._session_factory, auto_create=self._auto_create
        )
        queue._ensure_schema()
        try:
            with self.transaction() as db:
                # Workers/recovery always lock the queue before run snapshots.
                # Child evidence precedes the parent snapshot, matching original
                # receipt reconciliation and avoiding opposite lock order.
                record = (
                    db.query(AgentTaskExecutionRecord)
                    .filter_by(run_id=previous.run_id)
                    .with_for_update()
                    .one_or_none()
                )
                if record is None:
                    # Arbitrate the absent row before locking either run. A
                    # racing enqueue must reject this complete transaction.
                    try:
                        queue.enqueue_in_session(
                            db, run, requested_by=run.user_id, require_new=True
                        )
                    except TaskLifecycleError as exc:
                        raise RevisionConflict(
                            "original execution queue was created concurrently"
                        ) from exc
                else:
                    no_effect_reconciliation = (
                        record.state == "unknown" and record.last_error_code == "needs_verification"
                    )
                    if (
                        not (
                            execution_requeue_allowed(str(record.state), retryable=True)
                            or no_effect_reconciliation
                        )
                        or record.lease_owner
                        or record.lease_expires_at
                    ):
                        raise RevisionConflict("original queue is not stopped and replay-safe")
                    matched = (
                        db.query(AgentTaskExecutionRecord)
                        .filter(
                            AgentTaskExecutionRecord.run_id == previous.run_id,
                            AgentTaskExecutionRecord.state == record.state,
                            AgentTaskExecutionRecord.execution_count == record.execution_count,
                            AgentTaskExecutionRecord.lease_owner == record.lease_owner,
                            AgentTaskExecutionRecord.lease_expires_at == record.lease_expires_at,
                        )
                        .update(
                            {AgentTaskExecutionRecord.updated_at: record.updated_at},
                            synchronize_session=False,
                        )
                    )
                    if matched != 1:
                        raise RevisionConflict("original execution lease changed")
                settled = settle_revision_no_effects(db, previous, run)
                if record is not None and record.state == "unknown" and not settled:
                    raise RevisionConflict("unknown queue requires original no-effect proof")
                if unresolved_effects(db, previous):
                    raise RevisionConflict("original effects have not been independently settled")
                validate_revision_parent(previous, parent, parent_previous)
                if not self.save_if_unchanged_in_session(
                    db, run, previous, allow_plan_revision=True
                ):
                    raise RevisionConflict("original plan or progress changed")
                if parent is not None and parent_previous is not None:
                    if not self.save_if_unchanged_in_session(db, parent, parent_previous):
                        raise RevisionConflict("parent changed before plan publication")
                run_ids = [previous.run_id]
                if parent_previous is not None:
                    run_ids.append(parent_previous.run_id)
                # Control requests use the same run-row lock. Check after the
                # CAS acquired it so a pre-existing human stop always wins.
                if (
                    db.query(AgentTaskCommandRecord)
                    .filter(
                        AgentTaskCommandRecord.run_id.in_(run_ids),
                        AgentTaskCommandRecord.status == "requested",
                        AgentTaskCommandRecord.action.in_(("pause", "cancel")),
                    )
                    .first()
                    is not None
                ):
                    raise RevisionConflict("original task has a pending human stop")
                now = utc_now_iso()
                if record is not None:
                    book = SessionBook(db)
                    body = book.get("agent", tenant_id_of_run(run), run.run_id)
                    remember(
                        body,
                        at=now,
                        source=str(record.state),
                        target="queued",
                        code="plan_revision_committed",
                        actor=run.user_id,
                    )
                    book.put("agent", tenant_id_of_run(run), run.run_id, body)
                    record.state = "queued"
                    record.lease_owner = None
                    record.lease_expires_at = None
                    record.heartbeat_at = None
                    record.finished_at = None
                    record.last_error_code = None
                    record.available_at = now
                    record.updated_at = now
        except (RevisionConflict, IntegrityError):
            return False
        return True

    def save_control_if_unchanged(self, run: AgentRun, previous: AgentRun) -> bool:
        if not valid_control_update(run, previous):
            return False
        from sqlalchemy import inspect

        from app.application.agent_orchestrator.run_state_dimensions import control_command_matches
        from app.application.agent_orchestrator.task_dispatcher import (
            current_worker_execution_repository,
        )
        from app.application.agent_orchestrator.task_execution_models import (
            require_execution_identity,
        )
        from app.db.models.agent import (
            AgentRunRecord,
            AgentTaskExecutionRecord,
        )

        with self.transaction() as db:
            # Dispatch/recovery take the queue fence before the run. Historical runs
            # may predate the queue schema or have no execution row.
            has_queue = inspect(db.connection()).has_table(AgentTaskExecutionRecord.__tablename__)
            if has_queue:
                db.query(AgentTaskExecutionRecord).filter_by(run_id=run.run_id).update(
                    {AgentTaskExecutionRecord.updated_at: AgentTaskExecutionRecord.updated_at},
                    synchronize_session=False,
                )
                require_execution_identity(run, db.get(AgentTaskExecutionRecord, run.run_id))
            # Command publication takes this same fence. A newer pause/resume
            # must not be overwritten by an earlier cancellation observation.
            db.query(AgentRunRecord).filter_by(run_id=run.run_id).update(
                {AgentRunRecord.status: AgentRunRecord.status}, synchronize_session=False
            )
            command = self._latest_control_record(db, run.run_id)
            if not control_command_matches(run, previous, command):
                return False
            saved = self.save_if_unchanged_in_session(db, run, previous, skip_unchanged=True)
            if saved and has_queue:
                from app.application.agent_orchestrator.worker_repository import (
                    execution_queue_for_runs,
                )

                queue = execution_queue_for_runs(self)
                if run.status == "paused":
                    queue.park_unclaimed_in_session(db, run.run_id)
                elif current_worker_execution_repository() is None:
                    queue._transition(
                        run.run_id,
                        "cancelled",
                        error_code="cancelled",
                        session=db,
                        expected_run=run,
                    )
            if saved and command is not None and command.status == "requested":
                command.status = "applied"
                command.applied_at = utc_now_iso()
            return saved

    def save_stream_tool_audit_if_unchanged(self, run: AgentRun, previous: AgentRun) -> bool:
        return valid_stream_tool_audit_update(run, previous) and self.save_if_unchanged(
            run, previous
        )

    def save_if_unchanged_in_session(
        self,
        db: Session,
        run: AgentRun,
        previous: AgentRun,
        *,
        allow_safe_retry: bool = False,
        allow_verified_xiaox_recovery: bool = False,
        checkpoint_recovery_at: str | None = None,
        allow_plan_revision: bool = False,
        skip_unchanged: bool = False,
        require_uncontrolled: bool = False,
    ) -> bool:
        if run.run_id != previous.run_id:
            return False
        # An unchanged poll still validates the entire read set but does not publish.
        if skip_unchanged and (run is previous or run.to_dict() == previous.to_dict()):
            return self._lock_expected(db, run, previous, require_uncontrolled) is not None
        try:
            self.save_in_session(
                db,
                run,
                allow_safe_retry=allow_safe_retry,
                allow_planning_replacement=True,
                allow_verified_xiaox_recovery=allow_verified_xiaox_recovery,
                checkpoint_recovery_at=checkpoint_recovery_at,
                allow_plan_revision=allow_plan_revision,
                require_requested_status=True,
                expected=previous,
                require_uncontrolled=require_uncontrolled,
            )
        except LegacyTransitionError:
            return False
        return True

    def _lock_expected(
        self, db: Session, run: AgentRun, expected: AgentRun, require_uncontrolled: bool
    ):
        """Lock once, in queue/child/parent order, through the same transaction's task write."""
        from app.application.agent_orchestrator.subtask_contract_sql import lock_subtask_parent
        from app.application.agent_runtime.verification_budget import fence_time_observations

        db.flush()  # A prior CAS can still be pending in this transaction.
        if run.run_id != expected.run_id or not fence_time_observations(db, run):
            return None
        if run.metadata.get("subtask_contract") != expected.metadata.get("subtask_contract"):
            lock_subtask_parent(db, run)
        record = self._lock_run_record(db, run.run_id)
        current = self._record_to_run(record) if record is not None else None
        if current is None or current.to_dict() != expected.to_dict():
            return None
        if require_uncontrolled and control_stops_execution(self._latest_control_record(db, run.run_id)):
            return None
        return record, current

    def save_in_session(
        self,
        db: Session,
        run: AgentRun,
        *,
        allow_safe_retry: bool = False,
        allow_planning_replacement: bool = False,
        allow_verified_xiaox_recovery: bool = False,
        checkpoint_recovery_at: str | None = None,
        require_requested_status: bool = False,
        expected: AgentRun | None = None,
        require_uncontrolled: bool = False,
        allow_plan_revision: bool = False,
    ) -> None:
        """Lock then persist in the caller's transaction, preserving concurrent receipts."""
        from app.application.agent_orchestrator.business_harness import (
            ensure_terminal_business_result,
        )
        from app.application.agent_orchestrator.subtask_contract_sql import (
            bind_new_subtask,
            preserve_subtask_contract,
            publish_subtask_revision,
        )
        from app.application.agent_runtime.verification_budget import fence_time_observations
        from app.db.models.agent import AgentRunRecord

        if expected is not None:
            locked = self._lock_expected(db, run, expected, require_uncontrolled)
            if locked is None:
                raise LegacyTransitionError("原任务或计时证据已变化")
            record, previous = locked
        else:
            context = run.metadata.get("runtime_context") or {}
            if (
                not isinstance(context, dict)
                or context.get("parent_run_id")
                or str(run.status).strip() in AGENT_TERMINAL_STATES
            ) and db.scalar(select(AgentRunRecord.run_id).filter_by(run_id=run.run_id)) is None:
                # 终态业务结果属于子任务最终回执的一部分，必须先于父回执快照生成。
                ensure_terminal_business_result(run)
                bind_new_subtask(db, self, run)

            if not fence_time_observations(db, run):
                raise ValueError("original activity evidence changed before SQL commit")
            record = self._lock_run_record(db, run.run_id)
            previous = self._record_to_run(record) if record is not None else None
        writer = _sqlite_writer(db, AgentRunRecord) if record is not None else None
        if (
            run.status == "waiting_user"
            or previous
            and previous.status in {"waiting_user", "blocked"}
        ):
            from app.application.agent_orchestrator.clarification import ClarificationAnswerError
            from app.application.agent_orchestrator.clarification_deadlines import (
                guard_answer,
                publish_deadline,
            )

            if previous is not None:
                if (
                    previous.final_output.get("error_code") == "input_expired"
                    and run.status not in {"blocked", "cancelled"}
                    and not allow_plan_revision
                ):
                    raise ClarificationAnswerError("原补答已到期，请重新发起或核对原任务")
                if guard_answer(db, previous, run, now=utc_now_iso()) and control_stops_execution(
                    self._latest_control_record(db, previous.run_id)
                ):
                    raise ClarificationAnswerError("原任务已请求暂停或取消")
            publish_deadline(db, run, previous)
        if preserve_subtask_contract(run, previous, allow_revision=allow_planning_replacement):
            publish_subtask_revision(db, self, run, previous)
        if checkpoint_recovery_at is not None:
            from app.application.agent_orchestrator.stale_run_reconciler import (
                validate_checkpoint_recovery,
            )

            if previous is None:
                raise ValueError("原任务不存在，不能恢复检查点")
            validate_checkpoint_recovery(db, run, previous, now=checkpoint_recovery_at)
        if allow_safe_retry:
            from app.application.agent_orchestrator.run_lifecycle import validate_safe_retry_update

            if previous is None:
                raise ValueError("原任务不存在，不能续跑")
            if previous.metadata.get("runtime_type") == "xiaox":
                from app.infrastructure.xiaox.receipt_projection import (
                    validate_failed_retry_update,
                )

                validate_failed_retry_update(db, run, previous)
            else:
                validate_safe_retry_update(run, previous)
        from app.application.agent_orchestrator.catalog_authority_retention import (
            preserve_catalog_run_authority,
        )

        requested_status = run.status
        _validate_run_status(requested_status)
        catalog_fenced = preserve_catalog_run_authority(db, run, previous)
        incoming_limit = (
            (run.metadata.get("xiaox_runtime") or {}).get("runtime_config") or {}
        ).get("max_active_seconds")
        preserve_run_evidence(
            run,
            previous,
            allow_safe_retry=allow_safe_retry,
            allow_planning_replacement=allow_planning_replacement,
            allow_verified_xiaox_recovery=allow_verified_xiaox_recovery,
            allow_checkpoint_recovery=checkpoint_recovery_at is not None,
            allow_plan_revision=allow_plan_revision,
        )
        if incoming_limit is not None and "xiaox_runtime" in run.metadata:
            # 显式收窄的原任务活动时长必须保留，宿主在准入时按原事实判定耗尽。
            run.metadata["xiaox_runtime"].setdefault("runtime_config", {})["max_active_seconds"] = (
                incoming_limit
            )
        if catalog_fenced:
            # A signed permanent dispatch fence supersedes a previous failure;
            # the generic terminal-state guard still retains its original receipt.
            run.status = "cancelled"
        original_output = copy.deepcopy(run.final_output)
        preserved_status = run.status
        ensure_terminal_business_result(run)
        assert_no_active_success(run)
        if previous is not None and run.status != preserved_status:
            assert_legacy_transition("agent", previous.status, run.status)
        if require_requested_status and run.status != requested_status:
            raise LegacyTransitionError("权威回执未接受请求的任务状态")
        run_terminal_metrics.record_state_transition(
            run,
            previous,
            requested_status=requested_status,
            session=db,
            original_output=original_output,
        )
        run_terminal_metrics.record_terminal_transition(run, previous, db)
        sequence_run_events(run)
        run.touch()
        from app.domain.task_lifecycle.results import STATE_DIMENSION_FIELDS

        snapshot = run.to_dict()
        # Share only this save's fresh phase facts, never metadata from a caller or prior row.
        phases = {key: snapshot[key] for key in ("state_protocol", *STATE_DIMENSION_FIELDS)}
        if record is None:
            record = AgentRunRecord(run_id=run.run_id)
            db.add(record)
        record.user_id = run.user_id
        record.status = run.status
        record.intent = run.intent or None
        record.plan_id = run.plan_id or None
        record.message = run.message
        record.payload_json = json.dumps(snapshot, ensure_ascii=False, default=str)
        record.created_at = run.created_at
        record.updated_at = run.updated_at
        # Lock the shared task after the run. Re-read the winner before merging attempts.
        locked = self._lock_task_record(db, _project_task(run, None, dimensions=phases), writer=writer)
        existing = self._task_record_to_model(locked)
        self._save_task_record(locked, _project_task(run, existing, dimensions=phases))

    def get(self, run_id: str) -> AgentRun | None:
        self._ensure_schema()
        with self._session_scope(read_only=True) as db:
            from app.db.models.agent import AgentRunRecord

            record = db.get(AgentRunRecord, str(run_id or ""))
            return self._record_to_run(record) if record is not None else None

    def get_many(
        self, run_ids: list[str], *, observed: dict[str, str] | None = None, _decode=None
    ) -> dict[str, AgentRun]:
        """Read fresh identity and payload together, even when reusing a private timing decode."""
        from app.db.models.agent import AgentRunRecord as Row

        ids = list(dict.fromkeys(run_ids))
        if not ids:
            return {}
        self._ensure_schema()
        with self._session_scope(read_only=True) as db:
            runs = {}
            read = self._record_to_run
            query = db.query(Row.run_id, Row.payload_json)
            for offset in range(0, len(ids), 200):
                for row in query.filter(Row.run_id.in_(ids[offset : offset + 200])):
                    runs[row.run_id] = _decode(read, row) if _decode else read(row)
                    if observed is not None:
                        observed[row.run_id] = row.payload_json
            return runs

    def list_recent(
        self,
        *,
        user_id: str | None = None,
        limit: int = 50,
        tenant_id: str | None = None,
        mod_id: str | None = None,
        matches: Callable[[AgentRun], bool] | None = None,
        runtime_scope: RunContextScope | None = None,
        status: str | None = None,
    ) -> list[AgentRun]:
        self._ensure_schema()
        with self._session_scope(read_only=True) as db:
            from app.db.models.agent import AgentRunRecord

            query = db.query(AgentRunRecord)
            if user_id is not None:
                query = query.filter(AgentRunRecord.user_id == str(user_id))
            if status is not None:
                query = query.filter(AgentRunRecord.status == status)
            if runtime_scope is not None:
                query = query.filter(
                    _runtime_scope_candidates(
                        AgentRunRecord.payload_json, runtime_scope, db.get_bind().dialect.name, query
                    )
                )
            query = query.order_by(AgentRunRecord.updated_at.desc())
            if tenant_id is None and mod_id is None and matches is None and runtime_scope is None:
                records = query.limit(max(0, int(limit))).all()
                return [
                    run for record in records if (run := self._record_to_run(record)) is not None
                ]
            result: list[AgentRun] = []
            if limit <= 0:
                return result
            _use_total_cost_cursor_plan(db)
            # Older rows store tenant only in their JSON payload. Filter before
            # applying the public limit, without loading all rows at once.
            for record in query.yield_per(100):
                run = self._record_to_run(record)
                if (
                    run is not None
                    and (tenant_id is None or tenant_id_of_run(run) == tenant_id)
                    and (mod_id is None or mod_id_of_run(run) == mod_id)
                    and (runtime_scope is None or runtime_scope.matches(run))
                    and (matches is None or matches(run))
                ):
                    result.append(run)
                    if len(result) >= limit:
                        break
            return result

    def list_task_runs(self, *, user_id: str, task_id: str) -> list[AgentRun]:
        """Resolve a durable task without relying on a recent-run window.

        ``task_id`` currently lives in the versioned AgentRun payload. Both SQL
        backends preselect candidates before the mapper compares task identities.
        """
        self._ensure_schema()
        with self._session_scope(read_only=True) as db:
            return self._list_task_runs_in_session(db, user_id=user_id, task_id=task_id)

    def _list_task_runs_in_session(
        self, db: Session, *, user_id: str, task_id: str, include_legacy_identity: bool = False
    ) -> list[AgentRun]:
        from app.db.models.agent import AgentRunRecord, sqlite_task_candidates

        wanted_task = str(task_id or "")
        query = db.query(AgentRunRecord).filter(AgentRunRecord.user_id == str(user_id or ""))
        if db.get_bind().dialect.name == "sqlite":
            identity = sqlite_task_candidates({wanted_task})
            if include_legacy_identity:
                identity = or_(identity, AgentRunRecord.run_id == wanted_task)
            query = query.filter(identity)
        elif not include_legacy_identity and db.get_bind().dialect.name == "postgresql":
            query = query.filter(_postgres_task_candidates(AgentRunRecord.payload_json, {wanted_task}))
        records = query.order_by(AgentRunRecord.created_at.asc(), AgentRunRecord.run_id.asc()).all()
        runs: list[AgentRun] = []
        for record in records:
            run = self._record_to_run(record)
            if run is None:
                continue
            context = run.metadata.get("task_context")
            if include_legacy_identity:
                matches = task_id_of_run(run) == wanted_task
            else:
                matches = (
                    isinstance(context, dict) and str(context.get("task_id") or "") == wanted_task
                )
            if matches:
                runs.append(run)
        return runs

    def storage_identity(self) -> object:
        """Bind view caches to the actual database, including desktop DB switches."""
        with self._session_scope(read_only=True) as db:
            return db.get_bind()

    def list_run_scopes(
        self, *, user_id: str, task_ids: set[str] | None = None
    ) -> dict[str, list[tuple[str, str, str]]]:
        """Read authorization scopes, including all attempts of each requested task."""
        if task_ids is not None and not task_ids:
            return {}
        user_id = str(user_id or "")
        self._ensure_schema()
        scopes: dict[str, list[tuple[str, str, str]]] = {}
        with self._session_scope(read_only=True) as db:
            from app.db.models.agent import TASK_ID_PATH, AgentRunRecord, sqlite_task_candidates

            if db.get_bind().dialect.name == "sqlite":
                # 只解析任务归属字段，避免构建每条运行的完整对象。
                column = AgentRunRecord.payload_json
                query = db.query(
                    AgentRunRecord.run_id,
                    *_sqlite_identity_columns(
                        column, "$.user_id", TASK_ID_PATH, _TENANT_PATH, _MOD_PATH
                    ),
                ).filter(AgentRunRecord.user_id == user_id)
                if task_ids is not None:
                    query = query.filter(sqlite_task_candidates(task_ids))
                for row in query.yield_per(100):
                    if row.identity_json is None:
                        run = self._record_to_run(row)
                        if run is None or not (task_id := _explicit_task_id(run)):
                            continue
                        scope = (run.user_id, tenant_id_of_run(run), mod_id_of_run(run))
                    else:
                        raw_user, raw_task, raw_tenant, raw_mod = json.loads(row.identity_json)
                        task_id = str(raw_task or "")
                        scope = (str(raw_user or ""), str(raw_tenant or ""), str(raw_mod or ""))
                    if task_id and (task_ids is None or task_id in task_ids):
                        scopes.setdefault(task_id, []).append(scope)
                return scopes
            if db.get_bind().dialect.name == "postgresql":
                return postgres_run_scopes(
                    db, user_id=user_id, task_ids=task_ids, hydrate=self._record_to_run
                )
            records = db.query(AgentRunRecord).filter(AgentRunRecord.user_id == user_id)
            for record in records.yield_per(100):
                run = self._record_to_run(record)
                if run is None or not (task_id := _explicit_task_id(run)):
                    continue
                if task_ids is None or task_id in task_ids:
                    scopes.setdefault(task_id, []).append(
                        (run.user_id, tenant_id_of_run(run), mod_id_of_run(run))
                    )
        return scopes

    def recent_task_refs(
        self, *, user_id: str | None = None, tenant_id: str | None = None, limit: int = 200
    ) -> list[tuple[str, str, str]]:
        """Read recent (run_id, task_id, tenant_id) with SQLite projections."""
        limit = max(0, int(limit))
        if not limit:
            return []
        self._ensure_schema()
        with self._session_scope(read_only=True) as db:
            from app.db.models.agent import TASK_ID_PATH, AgentRunRecord

            if db.get_bind().dialect.name == "sqlite":
                query = db.query(
                    AgentRunRecord.run_id,
                    *_sqlite_identity_columns(
                        AgentRunRecord.payload_json, TASK_ID_PATH, _TENANT_PATH
                    ),
                )
                if user_id is not None:
                    query = query.filter(AgentRunRecord.user_id == str(user_id))
                query = query.order_by(AgentRunRecord.updated_at.desc())
                if tenant_id is not None:
                    query = query.filter(
                        _sqlite_identity_candidates(
                            AgentRunRecord.payload_json, _TENANT_PATH, tenant_id
                        )
                    )
                else:
                    query = query.limit(limit)
                refs: list[tuple[str, str, str]] = []
                matched = 0
                for row in query.yield_per(100):
                    if row.identity_json is None:
                        run = self._record_to_run(row)
                        if run is None:
                            continue
                        task_id, run_tenant = _explicit_task_id(run), tenant_id_of_run(run)
                    else:
                        raw_task, raw_tenant = json.loads(row.identity_json)
                        task_id, run_tenant = str(raw_task or ""), str(raw_tenant or "")
                    if tenant_id is not None and run_tenant != tenant_id:
                        continue
                    if task_id:
                        refs.append((row.run_id, task_id, run_tenant))
                    matched += 1
                    if matched >= limit:
                        break
                return refs
            if db.get_bind().dialect.name == "postgresql":
                return postgres_recent_task_refs(
                    db, user_id=user_id, tenant_id=tenant_id, limit=limit, hydrate=self._record_to_run
                )
        return [
            (run.run_id, task_id, tenant_id_of_run(run))
            for run in self.list_recent(user_id=user_id, tenant_id=tenant_id, limit=limit)
            if (task_id := _explicit_task_id(run))
        ]

    def task_keys(self, *, user_id: str) -> set[tuple[str, str]]:
        """Existing (tenant_id, task_id) pairs so callers need no per-run lookup."""
        self._ensure_schema()
        with self._session_scope(read_only=True) as db:
            from app.db.models.agent import AgentTaskRecord

            rows = (
                db.query(AgentTaskRecord.tenant_id, AgentTaskRecord.task_id)
                .filter(AgentTaskRecord.user_id == str(user_id or ""))
                .all()
            )
            return {(str(tenant or ""), str(task_id or "")) for tenant, task_id in rows}

    def list_task_runs_for_user(self, *, user_id: str) -> list[AgentRun]:
        """All runs of one principal, hydrated once (used by scope filtering)."""
        self._ensure_schema()
        with self._session_scope(read_only=True) as db:
            from app.db.models.agent import AgentRunRecord

            records = (
                db.query(AgentRunRecord).filter(AgentRunRecord.user_id == str(user_id or "")).all()
            )
            return [
                run
                for run in (self._record_to_run(record) for record in records)
                if run is not None
            ]

    def save_task(self, task: AgentTask) -> AgentTask:
        """Backfill the run projection or acknowledge its result; never write execution facts."""
        self._ensure_schema()
        with self._session_scope() as db:
            from app.db.models.agent import AgentTaskRecord

            # Keep the run -> task lock order used by save_in_session. A late
            # acknowledgement cannot publish an older projection over a new run.
            run = None
            if task.active_run_id:
                run_record = self._lock_run_record(db, task.active_run_id)
                run = self._record_to_run(run_record) if run_record is not None else None
                if run is None:
                    raise ValueError("任务账本缺少执行记录")
                projection = task_from_run(run)
                if (projection.tenant_id, projection.user_id, projection.task_id) != (
                    task.tenant_id,
                    task.user_id,
                    task.task_id,
                ):
                    raise ValueError("任务投影与原执行记录身份不一致")
                existing = self._task_query(db, projection.user_id, projection.task_id).filter_by(
                    tenant_id=projection.tenant_id
                ).with_entities(AgentTaskRecord.id)
                if existing.one_or_none() is None:
                    # A presentation caller cannot elect an old or ambiguous
                    # run as authority merely because the projection is absent.
                    assert_backfill_run_authority(
                        run,
                        self._list_task_runs_in_session(
                            db,
                            user_id=projection.user_id,
                            task_id=projection.task_id,
                            include_legacy_identity=True,
                        ),
                    )
                task_record = self._lock_task_record(db, projection)
            else:
                # Historical task-only rows remain readable/acknowledgeable;
                # this presentation API cannot create a new execution authority.
                task_record = self._lock_task_record(db, task, create=False)
            current = self._task_record_to_model(task_record)
            saved = acknowledge_task_projection(current, task, run, session=db)
            self._save_task_record(task_record, saved)
        return copy.deepcopy(saved)

    def get_task(
        self, *, user_id: str, task_id: str, tenant_id: str | None = None
    ) -> AgentTask | None:
        self._ensure_schema()
        with self._session_scope(read_only=True) as db:
            query = self._task_query(db, str(user_id or ""), str(task_id or ""))
            if tenant_id is not None:
                query = query.filter_by(tenant_id=str(tenant_id))
            records = query.limit(2).all()
            if len(records) != 1:
                return None
            return self._task_record_to_model(records[0])

    def list_tasks(
        self,
        *,
        user_id: str,
        tenant_id: str | None = None,
        limit: int = 50,
        include_archived: bool = False,
        offset: int = 0,
    ) -> list[AgentTask]:
        self._ensure_schema()
        with self._session_scope(read_only=True) as db:
            from app.db.models.agent import AgentTaskRecord

            query = db.query(AgentTaskRecord).filter(AgentTaskRecord.user_id == str(user_id or ""))
            if tenant_id is not None:
                query = query.filter(AgentTaskRecord.tenant_id == str(tenant_id))
            if not include_archived:
                query = query.filter(
                    (AgentTaskRecord.archived_at.is_(None)) | (AgentTaskRecord.archived_at == "")
                )
            records = (
                query.order_by(AgentTaskRecord.updated_at.desc(), AgentTaskRecord.task_id.desc())
                .offset(max(0, int(offset)))
                .limit(max(0, int(limit)))
                .all()
            )
            return [self._task_record_to_model(record) for record in records]

    def archive_task(
        self,
        *,
        user_id: str,
        task_id: str,
        archived_at: str,
        tenant_id: str | None = None,
        expected_task: AgentTask | None = None,
    ) -> AgentTask | None:
        self._ensure_schema()
        with self._session_scope() as db:
            from app.db.models.agent import AgentTaskRecord

            query = self._task_query(db, str(user_id or ""), str(task_id or ""))
            if tenant_id is None:
                scopes = query.with_entities(AgentTaskRecord.tenant_id).limit(2).all()
                if len(scopes) != 1:
                    return None
                tenant_id = scopes[0][0]
            scoped = query.filter(AgentTaskRecord.tenant_id == tenant_id)
            target = scoped
            if archived_at:
                target = target.filter(AgentTaskRecord.status.in_(AGENT_TERMINAL_STATES))
            if expected_task is not None:
                target = target.filter(
                    func.coalesce(AgentTaskRecord.active_run_id, "") == expected_task.active_run_id,
                    AgentTaskRecord.attempt == expected_task.attempt,
                    AgentTaskRecord.status == expected_task.status,
                    AgentTaskRecord.updated_at == expected_task.updated_at,
                )
            # Compare and write together so a retry cannot replace the run between checks.
            updated = target.update(
                {
                    AgentTaskRecord.archived_at: str(archived_at or "") or None,
                    AgentTaskRecord.updated_at: str(archived_at)
                    if archived_at
                    else AgentTaskRecord.updated_at,
                },
                synchronize_session=False,
            )
            if updated != 1:
                return None
            return self._task_record_to_model(scoped.populate_existing().one())

    def request_task_control(
        self, run_id: str, action: str, *, requested_by: str = ""
    ) -> TaskControlCommand:
        self._ensure_schema()
        with self._session_scope() as db:
            from app.db.models.agent import AgentTaskCommandRecord

            # Share the run fence used by recovery and control-state CAS. A
            # command cannot appear after recovery has inspected this run but
            # before that transaction commits. SQLite needs a real write here.
            record = self._lock_run_record(db, str(run_id or ""))
            run = self._record_to_run(record) if record is not None else None
            from app.application.agent_orchestrator.task_execution_models import (
                ExecutionControlConflict,
            )

            # Recheck after taking the run fence, before superseding earlier commands.
            if action == "resume" and run is not None and run.status == "queued":
                pending = run.metadata.get("_xiaox_queued_request")
                if (
                    run.metadata.get("runtime_type") == "xiaox"
                    and isinstance(pending, dict)
                    and pending.get("state") == "queued"
                ):
                    raise ExecutionControlConflict("原任务已在排队，不能覆盖原控制回执")
            if action == "pause" and run is not None and run.status == "cancelled":
                raise ExecutionControlConflict("任务已结束，迟到的暂停命令不能覆盖原控制回执")
            # Timestamp and supersession follow lock acquisition, so a waiter
            # cannot publish an older intent after a newer command has committed.
            command = TaskControlCommand(
                task_id=task_id_of_run(run),
                run_id=str(run_id or ""),
                action=cast(TaskControlAction, str(action)),
                requested_by=str(requested_by or ""),
            )
            superseded_at = utc_now_iso()
            requested = (
                db.query(AgentTaskCommandRecord)
                .filter(
                    AgentTaskCommandRecord.run_id == str(run_id or ""),
                    AgentTaskCommandRecord.status == "requested",
                )
                .all()
            )
            for previous in requested:
                previous.status = "superseded"
                previous.applied_at = superseded_at
            db.add(
                AgentTaskCommandRecord(
                    command_id=command.command_id,
                    task_id=command.task_id,
                    run_id=command.run_id,
                    action=command.action,
                    status=command.status,
                    requested_by=command.requested_by or None,
                    metadata_json=json.dumps(command.metadata, ensure_ascii=False, default=str),
                    created_at=command.created_at,
                    applied_at=command.applied_at or None,
                )
            )
        return command

    def latest_task_control(self, run_id: str) -> TaskControlCommand | None:
        self._ensure_schema()
        with self._session_scope(read_only=True) as db:
            record = self._latest_control_record(db, run_id)
            return self._command_record_to_model(record) if record is not None else None

    def latest_task_controls(self, run_ids: list[str]) -> dict[str, TaskControlCommand]:
        """Read one command per active run in the same order as latest_task_control."""
        from app.db.models.agent import AgentTaskCommandRecord as Command

        if not run_ids:
            return {}
        self._ensure_schema()
        with self._session_scope(read_only=True) as db:
            ranked = (
                db.query(
                    Command.command_id,
                    func.row_number()
                    .over(
                        partition_by=Command.run_id,
                        order_by=(Command.created_at.desc(), Command.command_id.desc()),
                    )
                    .label("position"),
                )
                .filter(Command.run_id.in_(run_ids))
                .subquery()
            )
            rows = (
                db.query(Command)
                .join(ranked, Command.command_id == ranked.c.command_id)
                .filter(ranked.c.position == 1)
            )
            return {row.run_id: self._command_record_to_model(row) for row in rows}

    def latest_cancel_propagation_control(self, run_id: str) -> TaskControlCommand | None:
        """Return the cancel that owns propagation after its root is cancelled.

        Arbitrary later audit records (including a rejected late pause) must not
        hide the unfinished child cursor once the root itself is durably cancelled.
        Before that terminal transition, the ordinary latest-command fence applies.
        """
        self._ensure_schema()
        with self._session_scope(read_only=True) as db:
            from app.db.models.agent import AgentRunRecord, AgentTaskCommandRecord

            run = db.get(AgentRunRecord, str(run_id or ""))
            if run is None or run.status != "cancelled":
                record = self._latest_control_record(db, run_id)
            else:
                record = (
                    db.query(AgentTaskCommandRecord)
                    .filter_by(run_id=str(run_id or ""), action="cancel")
                    .filter(AgentTaskCommandRecord.status.in_(("requested", "applied")))
                    .order_by(
                        AgentTaskCommandRecord.created_at.desc(),
                        AgentTaskCommandRecord.command_id.desc(),
                    )
                    .first()
                )
            return self._command_record_to_model(record) if record is not None else None

    @staticmethod
    def _latest_control_record(db: Session, run_id: str):
        from app.db.models.agent import AgentTaskCommandRecord

        return (
            db.query(AgentTaskCommandRecord)
            .filter_by(run_id=str(run_id or ""))
            .order_by(
                AgentTaskCommandRecord.created_at.desc(), AgentTaskCommandRecord.command_id.desc()
            )
            .first()
        )

    def mark_task_control(
        self, command_id: str, status: str, *, applied_at: str = ""
    ) -> TaskControlCommand | None:
        self._ensure_schema()
        with self._session_scope() as db:
            from app.db.models.agent import AgentTaskCommandRecord

            record = db.get(AgentTaskCommandRecord, str(command_id or ""))
            if record is None:
                return None
            record.status = str(status or "requested")
            record.applied_at = str(applied_at or "") or None
        with self._session_scope(read_only=True) as db:
            from app.db.models.agent import AgentTaskCommandRecord

            updated = db.get(AgentTaskCommandRecord, str(command_id or ""))
            return self._command_record_to_model(updated) if updated is not None else None

    def list_events(self, run_id: str, *, after_event_id: str | None = None) -> list[RunEvent]:
        run = self.get(run_id)
        return events_after(run_id, run.events if run else [], after_event_id)

    def clear(self) -> None:
        self._ensure_schema()
        with self._session_scope() as db:
            from sqlalchemy import or_, tuple_

            from app.application.agent_orchestrator.catalog_authority_retention import (
                catalog_retention,
                lock_catalog_cleanup,
            )
            from app.db.models.agent import AgentRunRecord, AgentTaskCommandRecord, AgentTaskRecord

            lock_catalog_cleanup(db)
            retained = catalog_retention(db)
            protected_tasks = (
                db.query(AgentTaskRecord.id)
                .filter(
                    or_(
                        tuple_(
                            AgentTaskRecord.tenant_id,
                            AgentTaskRecord.user_id,
                            AgentTaskRecord.task_id,
                        ).in_(retained.task_keys),
                        AgentTaskRecord.active_run_id.in_(retained.run_ids),
                        AgentTaskRecord.root_run_id.in_(retained.run_ids),
                    )
                )
                .all()
            )
            db.query(AgentTaskCommandRecord).filter(
                AgentTaskCommandRecord.run_id.not_in(retained.run_ids)
            ).delete(synchronize_session=False)
            db.query(AgentTaskRecord).filter(
                AgentTaskRecord.id.not_in([row.id for row in protected_tasks])
            ).delete(synchronize_session=False)
            db.query(AgentRunRecord).filter(AgentRunRecord.run_id.not_in(retained.run_ids)).delete(
                synchronize_session=False
            )

    @contextmanager
    def transaction(self, *, read_only: bool = False) -> Iterator[Session]:
        """Own one initialized storage transaction for cross-repository operations.

        The caller may use session-bound writes but must not commit or close the
        session. Successful writes commit once on exit; failures roll back.
        """
        self._ensure_schema()
        with self._session_scope(read_only=read_only) as db:
            yield db

    @contextmanager
    def _session_scope(self, *, read_only: bool = False) -> Iterator[Session]:
        session_factory = self._session_factory
        if session_factory is None:
            from app.db import HostSessionLocal

            # Scheduling state must be visible outside the originating Mod request.
            session_factory = HostSessionLocal
        with closing(session_factory()) as db, ExitStack() as rollback:
            # Failed reads also roll back; inactive sessions only need closing.
            rollback.callback(lambda: db.rollback() if db.is_active else None)
            yield db
            if not read_only:
                db.commit()
            rollback.pop_all()

    def _ensure_schema(self) -> None:
        from app.application.agent_orchestrator.task_execution_models import ensure_execution_schema

        ensure_execution_schema(self, tables_for_repository=_run_schema_tables)

    @staticmethod
    def _task_record_values(task: AgentTask) -> dict:
        values = asdict(task)
        values["metadata_json"] = json.dumps(
            values.pop("metadata"), ensure_ascii=False, default=str
        )
        for key in (
            "active_run_id",
            "root_run_id",
            "conversation_id",
            "workspace_id",
            "workspace_path",
            "archived_at",
        ):
            values[key] = values[key] or None
        return values

    @classmethod
    def _insert_task_record(cls, db: Session, task: AgentTask) -> bool:
        from app.db.models.agent import AgentTaskRecord

        values = cls._task_record_values(task)
        dialect = db.get_bind().dialect.name
        if dialect not in {"postgresql", "sqlite"}:
            raise ValueError(f"Unsupported task repository dialect: {dialect}")
        insert = postgresql_insert if dialect == "postgresql" else sqlite_insert
        statement = (
            insert(AgentTaskRecord)
            .values(**values)
            .on_conflict_do_nothing(index_elements=["tenant_id", "user_id", "task_id"])
        )
        if dialect == "postgresql":
            # psycopg resets rowcount when implicit RETURNING closes its cursor.
            return (
                db.execute(statement.returning(AgentTaskRecord.id)).scalar_one_or_none() is not None
            )
        return cast(CursorResult, db.execute(statement)).rowcount == 1

    @staticmethod
    def _locked_query(query, column, *, writer=None):
        # PostgreSQL NO KEY UPDATE holds the original writer lock without writing
        # a redundant row version. SQLite still needs a physical write first.
        if query.session.get_bind().dialect.name == "postgresql":
            return query.with_for_update(key_share=True).populate_existing()
        if writer is None or writer is not _sqlite_writer(query.session, column.class_):
            query.update({column: column}, synchronize_session=False)
        return query.populate_existing()

    @classmethod
    def _lock_run_record(cls, db: Session, run_id: str):
        from app.db.models.agent import AgentRunRecord

        query = db.query(AgentRunRecord).filter_by(run_id=run_id)
        return cls._locked_query(query, AgentRunRecord.status).one_or_none()

    @staticmethod
    def _task_query(db, user_id, task_id):
        from app.db.models.agent import AgentTaskRecord

        return db.query(AgentTaskRecord).filter_by(user_id=user_id, task_id=task_id)

    @classmethod
    def _lock_task_record(cls, db: Session, task: AgentTask, *, create=True, writer=None):
        from app.db.models.agent import AgentTaskRecord

        query = cls._task_query(db, task.user_id, task.task_id).filter_by(tenant_id=task.tenant_id)
        record = cls._locked_query(query, AgentTaskRecord.updated_at, writer=writer).one_or_none()
        if record is not None:
            return record
        if not create:
            raise ValueError("任务账本缺少执行记录")
        # On first admission a concurrent insert may win. Lock its actual row too.
        cls._insert_task_record(db, task)
        return cls._locked_query(query, AgentTaskRecord.updated_at).one()

    @classmethod
    def _save_task_record(cls, record, task: AgentTask) -> None:
        for key, value in cls._task_record_values(task).items():
            setattr(record, key, value)

    _task_record_to_model = staticmethod(_task_record_to_model)
    _command_record_to_model = staticmethod(_command_record_to_model)
    _record_to_run = staticmethod(_record_to_run)


__all__ = ["SQLAlchemyAgentRunRepository"]
