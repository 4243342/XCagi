"""Original queue feedback serialized with worker admission and native turn completion."""

from __future__ import annotations

import copy
import re
from typing import Any

from app.application.agent_orchestrator.run_events import RunEvent
from app.application.agent_orchestrator.run_lifecycle import requires_retry_reconciliation
from app.application.agent_orchestrator.run_models import AgentRun, utc_now_iso
from app.db.models.agent import AgentTaskExecutionRecord
from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
from app.domain.task_lifecycle.agent_runtime_results import (
    ACTIVE_STATES,
    WAITING_STATES,
    receipt_state,
)
from app.infrastructure.xiaox.binding import XiaoxBindingError, XiaoxBindingStore
from app.infrastructure.xiaox.lifecycle import native_terminal_observed


def _before_first_claim(
    current: AgentRun,
    metadata: dict[str, Any],
    pending: dict[str, Any],
    execution: AgentTaskExecutionRecord,
) -> bool:
    return (
        execution.state == "queued"
        and execution.execution_count == 0
        and not execution.lease_owner
        and not execution.lease_expires_at
        and current.status == "queued"
        and metadata.get("generation") == 0
        and not metadata.get("coordinator_active")
        and metadata.get("runtime_status") == "not_started"
        and not (
            metadata.get("calls") or metadata.get("model_requests") or metadata.get("thread_id")
        )
        and not pending.get("answer_to_waiting_input")
        and pending.get("generation") == 0
    )


def _require_active_feedback_window(
    store: XiaoxBindingStore,
    current: AgentRun,
    metadata: dict[str, Any],
    pending: dict[str, Any],
    execution: AgentTaskExecutionRecord,
    source_turn: str | None,
) -> None:
    attempt = metadata.get("runtime_attempt") or {}
    window = metadata.get("user_feedback_window") or {}
    worker_key = canonical_digest(
        {"turn_id": pending.get("worker_turn_id"), "owner": current.user_id}
    )
    if (
        not source_turn
        or current.status != "running"
        or execution.state not in {"running", "claimed"}
        or window.get("execution_count") != execution.execution_count
        or window.get("lease_owner") != execution.lease_owner
        or not execution.lease_owner
        or (execution.lease_expires_at or "") <= utc_now_iso()
        or not metadata.get("coordinator_active")
        or metadata.get("runtime_status") != "running"
        or (current.metadata["runtime_requests"].get(worker_key) or {}).get("state") != "admitted"
        or window.get("generation") != metadata.get("generation")
        or not window
        or not attempt
        or attempt.get("host_exit")
        or any(window.get(k) != attempt.get(k) for k in ("generation", "host_attempt"))
        or native_terminal_observed(metadata)
        or metadata.get("waiting_input")
        or metadata.get("model_reconciliation_required")
        or any(
            row.get("state") == "unknown" for row in (metadata.get("model_requests") or {}).values()
        )
        or any(
            receipt_state(row) in ACTIVE_STATES | WAITING_STATES | {"unknown"}
            for row in (metadata.get("calls") or {}).values()
        )
    ):
        raise XiaoxBindingError("binding_conflict", "原任务当前无法接收执行中反馈")
    store._validate_grant(current, metadata, window["generation"])


def _validate_feedback_version(version: dict[str, Any]) -> None:
    invalid = XiaoxBindingError("artifact_version_unavailable", "原任务的这个文件版本已不可用")
    if not isinstance(version, dict) or set(version) != {"run_id", "artifact_id", "sha256"}:
        raise invalid
    for key, pattern in (
        ("run_id", r"[A-Za-z0-9_-]{1,160}"),
        ("artifact_id", r"[A-Za-z0-9_-]{1,160}"),
        ("sha256", r"[0-9a-f]{64}"),
    ):
        if not isinstance(version[key], str) or not re.fullmatch(pattern, version[key]):
            raise invalid


def _verified_feedback_file(
    store: XiaoxBindingStore,
    db: Any,
    parent: AgentRun,
    version: dict[str, Any],
    *,
    credential_current: bool | None = None,
) -> dict[str, str]:
    from app.application.agent_orchestrator.artifact_files import read_owned_run_file
    from app.db.models.agent import AgentRunRecord
    from app.infrastructure.xiaox.receipts import intermediate_artifact_records

    invalid = XiaoxBindingError("artifact_version_unavailable", "原任务的这个文件版本已不可用")

    def read_child(child_id: str) -> AgentRun | None:
        row = db.get(AgentRunRecord, child_id, with_for_update=True)
        return store.repository._record_to_run(row) if row is not None else None

    from itertools import chain

    records = chain(
        intermediate_artifact_records(parent, read_child, version=version),
        intermediate_artifact_records(
            parent,
            read_child,
            version=version,
            drafts=True,
            source_key=parent.metadata.get("runtime_current_request_key"),
            locked_db=db,
            credential_current=credential_current,
        ),
    )
    for item, child, artifact in records:
        try:
            read_owned_run_file(child, artifact)
        except (OSError, ValueError, KeyError):
            raise invalid from None
        return {**version, "name": item["name"], "uri": item["uri"]}
    raise invalid


def matches_feedback_source(requests: dict[str, Any], source_key: str, run: AgentRun) -> bool:
    source = requests.get(source_key)
    if not isinstance(source, dict) or "feedback_event_id" in source:
        return False
    turn = source.get("turn_id")
    return (
        isinstance(turn, str)
        and bool(turn.strip())
        and canonical_digest({"turn_id": turn, "owner": run.user_id}) == source_key
    )


def _unique_event_id(run: AgentRun, event: RunEvent) -> bool:
    # A different event type can still reuse the ID referenced by this receipt.
    return (
        isinstance(event.event_id, str)
        and bool(event.event_id.strip())
        and sum(item.event_id == event.event_id for item in run.events) == 1
    )


def _matches_observation(run: AgentRun, answer: RunEvent) -> bool:
    from app.application.agent_orchestrator.task_models import (
        mod_id_of_run,
        task_id_of_run,
        tenant_id_of_run,
    )
    from app.domain.task_lifecycle.observation import PROTOCOL

    observations = [
        event
        for event in run.events
        if event.event_type == "observation.recorded"
        and isinstance(event.data, dict)
        and event.data.get("source_id") == answer.event_id
    ]
    if (
        len(observations) != 1
        or observations[0].run_id != run.run_id
        or not _unique_event_id(run, observations[0])
    ):
        return False
    data = observations[0].data
    # Expiry affects how a fact may be used, not whether it was received.
    return (
        data.get("protocol") == PROTOCOL
        and data.get("source") == "user"
        and data.get("run_id") == run.run_id
        and data.get("owner_id") == run.user_id
        and data.get("task_id") == task_id_of_run(run)
        and data.get("tenant_id") == tenant_id_of_run(run)
        and data.get("mod_id") == mod_id_of_run(run)
        and data.get("evidence_refs")
        == [
            {
                "kind": "run_event",
                "event_id": answer.event_id,
                "content_sha256": canonical_digest(answer.data),
            }
        ]
    )


def _checked_feedback_receipt(
    run: AgentRun, requests: dict[str, Any], key: str, request_id: str
) -> dict[str, Any]:
    """An orphaned answer cannot be treated as either a new request or an acknowledgement."""
    invalid = XiaoxBindingError("reconciliation_required", "原补充记录与回执不一致")
    receipt = requests.get(key, {})
    if not isinstance(receipt, dict):
        raise invalid
    answers = [
        event
        for event in run.events
        if event.event_type == "runtime.input_answered"
        and isinstance(event.data, dict)
        and event.data.get("request_key") == key
    ]
    if not answers and "feedback_event_id" not in receipt:
        return receipt
    if len(answers) != 1:
        raise invalid
    event = answers[0]
    if (
        event.run_id != run.run_id
        or not _unique_event_id(run, event)
        or receipt.get("feedback_event_id") != event.event_id
        or receipt.get("turn_id") != request_id
        or receipt.get("state") != "returned"
        or not isinstance(receipt.get("feedback_source_key"), str)
        or not matches_feedback_source(requests, receipt["feedback_source_key"], run)
        or event.data.get("question") is not None
        or not _matches_observation(run, event)
    ):
        raise invalid
    answer = event.data.get("answer")
    if not isinstance(answer, str) or not answer.strip():
        raise invalid
    identity: dict[str, Any] = {"queued_feedback": answer}
    inputs = event.data.get("input_data")
    if inputs is not None:
        version = inputs.get("artifact_version") if isinstance(inputs, dict) else None
        if not isinstance(version, dict):
            raise invalid
        identity["artifact_version"] = {
            field: version.get(field) for field in ("run_id", "artifact_id", "sha256")
        }
    if receipt.get("digest") != canonical_digest(identity):
        raise invalid
    return receipt


def accept_queue_feedback(
    store: XiaoxBindingStore,
    parent: AgentRun,
    *,
    request_id: str,
    message: str,
    source_turn: str | None = None,
    artifact_version: dict[str, Any] | None = None,
) -> str:
    """Serialize original-turn corrections against the queue lease and native turn boundary."""
    from app.application.agent_orchestrator.observation_contract import append_runtime_user_answer
    from app.application.agent_orchestrator.task_models import task_id_of_run, tenant_id_of_run
    from app.application.aiopen.service import api_key_execution_publication_scope
    from app.db.models.agent import AgentRunRecord
    from app.db.models.user import Session as UserSession
    from app.db.models.user import User

    context = parent.metadata["runtime_context"]
    key = canonical_digest({"turn_id": request_id, "owner": parent.user_id})
    with (
        api_key_execution_publication_scope(context) as credential_current,
        store.repository.transaction() as db,
    ):
        # Every worker write locks this same queue row before the run CAS.
        record = AgentTaskExecutionRecord
        fenced = (
            db.query(record)
            .filter_by(
                run_id=parent.run_id,
                task_id=task_id_of_run(parent),
                user_id=parent.user_id,
                tenant_id=tenant_id_of_run(parent),
            )
            .update({record.updated_at: record.updated_at}, synchronize_session=False)
        )
        if fenced != 1:
            raise XiaoxBindingError("binding_conflict", "原任务执行队列或归属已变化")
        execution = db.get(record, parent.run_id)
        row = db.get(AgentRunRecord, parent.run_id)
        current = store.repository._record_to_run(row) if row is not None else None
        if (
            current is None
            or current.user_id != parent.user_id
            or (current.metadata.get("runtime_context") != context)
        ):
            raise XiaoxBindingError("owner_changed", "原任务归属或会话已变化")
        metadata = current.metadata["xiaox_runtime"]
        db.get(User, int(current.user_id), with_for_update=True)
        db.get(UserSession, context["_actor_authorization"]["session_row_id"], with_for_update=True)
        store._validate_authority(current, metadata, db, credential_current=credential_current)
        store._validate_goal(current, metadata)
        requests = current.metadata.get("runtime_requests")
        pending = current.metadata.get("_xiaox_queued_request", {})
        if not isinstance(requests, dict) or not isinstance(pending, dict):
            raise XiaoxBindingError("reconciliation_required", "原队列记录需要核对")
        receipt = _checked_feedback_receipt(current, requests, key, request_id)
        source_key = receipt.get("feedback_source_key", pending.get("request_key"))
        if source_turn is not None and source_key != canonical_digest(
            {"turn_id": source_turn, "owner": current.user_id}
        ):
            raise XiaoxBindingError("binding_conflict", "原回执与当前轮次不一致")
        identity: dict[str, Any] = {"queued_feedback": message}
        if artifact_version is not None:
            if not source_turn:
                raise XiaoxBindingError("binding_conflict", "文件版本反馈需要原轮次")
            _validate_feedback_version(artifact_version)
            identity["artifact_version"] = artifact_version
        digest = canonical_digest(identity)
        if key in requests:
            if receipt.get("digest") == digest and receipt.get("feedback_event_id"):
                # This acknowledges the stored input only. The file may no
                # longer be readable, and the original work must not run again.
                return receipt["feedback_event_id"]
            if (
                source_turn
                and receipt.get("feedback_event_id")
                and receipt.get("feedback_source_key")
            ):
                raise XiaoxBindingError("feedback_content_conflict", "原补充内容或文件版本不一致")
            raise XiaoxBindingError("request_conflict", "原请求标识已用于其他内容")
        if isinstance(source_key, str) and not matches_feedback_source(
            requests, source_key, current
        ):
            raise XiaoxBindingError("reconciliation_required", "原轮次记录与请求编号不一致")
        store._validate_control(current)
        if requires_retry_reconciliation(current):
            raise XiaoxBindingError("reconciliation_required", "原任务结果尚需核对")
        if (
            pending.get("state") != "queued"
            or pending.get("worker_turn_id") == request_id
            or pending.get("request_key") != current.metadata.get("runtime_current_request_key")
            or not isinstance(pending.get("request_key"), str)
            or not isinstance(requests.get(pending["request_key"]), dict)
            or requests[pending["request_key"]].get("state") != "queued"
            or context.get("parent_run_id")
            or current.metadata.get("subtask_contract")
        ):
            raise XiaoxBindingError("binding_conflict", "反馈未绑定到原队列请求")
        initial = _before_first_claim(current, metadata, pending, execution)
        if not initial:
            _require_active_feedback_window(
                store, current, metadata, pending, execution, source_turn
            )
        # Reserve one request slot for the worker itself.
        if len(requests) >= 255:
            raise XiaoxBindingError("request_limit", "运行任务已达到反馈请求上限")
        selected = None
        if artifact_version is not None:
            selected = _verified_feedback_file(
                store, db, current, artifact_version, credential_current=credential_current
            )
        previous = copy.deepcopy(current)
        event = append_runtime_user_answer(
            current,
            question=None,
            answer=message,
            input_data={"artifact_version": selected} if selected else None,
            request_key=key,
        )
        if not initial:
            metadata["user_feedback_window"]["received"] = True
        requests[key] = {
            "turn_id": request_id,
            "state": "returned",
            "digest": digest,
            "feedback_event_id": event.event_id,
            "feedback_source_key": pending["request_key"],
            "returned_at": event.created_at,
        }
        if not store.repository.save_if_unchanged_in_session(
            db, current, previous, require_uncontrolled=True
        ):
            raise XiaoxBindingError("binding_conflict", "原任务状态已变化，请重新读取")
        return event.event_id


def read_queue_feedback_receipt(run: AgentRun, request_id: str) -> dict[str, Any] | None:
    """Project one checked receipt for the owned run's current queued turn."""
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,160}", request_id):
        return None
    requests = run.metadata.get("runtime_requests")
    if not isinstance(requests, dict):
        return None
    key = canonical_digest({"turn_id": request_id, "owner": run.user_id})
    try:
        entry = _checked_feedback_receipt(run, requests, key, request_id)
        event_id = entry.get("feedback_event_id")
        if not event_id or entry.get("feedback_source_key") != run.metadata.get(
            "runtime_current_request_key"
        ):
            return None
        events = [event for event in run.events if event.event_id == event_id]
        if len(events) != 1:
            return None
        result: dict[str, Any] = {"event_id": event_id, "request_id": request_id}
        inputs = events[0].data.get("input_data")
        if inputs is not None:
            version = inputs["artifact_version"]
            public = {k: version.get(k) for k in ("run_id", "artifact_id", "sha256")}
            _validate_feedback_version(public)
            result["artifact_version"] = public
        return result
    except (TypeError, ValueError):
        return None


def has_queue_feedback_evidence(run: AgentRun, request_id: str) -> bool:
    """Distinguish an occupied request ID or orphaned answer from an unused ID."""
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,160}", request_id):
        return False
    requests = run.metadata.get("runtime_requests")
    key = canonical_digest({"turn_id": request_id, "owner": run.user_id})
    return (isinstance(requests, dict) and key in requests) or any(
        event.event_type == "runtime.input_answered"
        and isinstance(event.data, dict)
        and event.data.get("request_key") == key
        for event in run.events
    )
