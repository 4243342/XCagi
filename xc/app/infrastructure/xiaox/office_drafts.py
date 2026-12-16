"""Publish approved DOCX drafts on the original action and authorized conversation."""

from __future__ import annotations


from app.domain.office_draft import (
    DRAFT,
    OFFICE_ACTION,
    content_digest,
    draft_action,
    draft_proposal,
)
from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest, goal_answers


def _draft_call(calls, child):
    for row in calls.values():
        if row.get("child_run_id") == child.run_id and draft_action(row):
            return row
    return None


def original_scope(parent, request_key=None, *, approval_states=()):
    from app.infrastructure.workspace import workspace_root
    from app.infrastructure.xiaox.binding import XiaoxBindingError

    context = parent.metadata.get("runtime_context") or {}
    pending = parent.metadata.get("_xiaox_queued_request") or {}
    key = request_key or pending.get("request_key")
    request = (parent.metadata.get("runtime_requests") or {}).get(key) or {}
    turn = request.get("turn_id")
    # The worker returns its receipt before the original reviewer opens the card.
    result = request.get("result")
    awaiting = (
        parent.status in approval_states
        and pending.get("state") == request.get("state") == "returned"
        and isinstance(result, dict)
        and result.get("run_id") == parent.run_id
        and result.get("execution_state") == "waiting_user"
        and result.get("pending_approval") is True
        and not result.get("reconciliation_required")
        and not parent.metadata.get("reconciliation_required")
    )
    conversation = context.get("conversation_id") or context.get("session_id")
    if (
        parent.metadata.get("runtime_type") != "xiaox"
        or context.get("parent_run_id")
        or not conversation
        or context.get("session_id", conversation) != conversation
        or type(context.get("_conversation_revision")) is not int
        or not isinstance(turn, str)
        or not turn
        or canonical_digest({"turn_id": turn, "owner": parent.user_id}) != key
        or (
            request_key is None
            and (
                key != parent.metadata.get("runtime_current_request_key")
                or (pending.get("state") != "queued" and not awaiting)
            )
        )
    ):
        raise XiaoxBindingError(
            "draft_scope_changed", "草稿需要原对话和已登记的本轮任务"
        )
    return {
        "parent_run_id": parent.run_id,
        "conversation_id": conversation,
        "conversation_revision": context["_conversation_revision"],
        "request_key": key,
        "source_turn": turn,
        "workspace_sha256": canonical_digest(str(workspace_root())),
    }


def bind_draft_claim(parent, calls, params, store):
    from app.infrastructure.xiaox.binding import XiaoxBindingError
    from app.infrastructure.xiaox.receipts import intermediate_artifact_records
    from app.domain.task_lifecycle.agent_runtime_results import receipt_settled_failure

    proposal = draft_proposal(params)
    scope = original_scope(parent)
    previous = proposal["previous_version"]
    if previous is None:
        return {**scope, "version": 1}
    feedback_ids = {
        "answer:" + request["feedback_event_id"]
        for request in parent.metadata["runtime_requests"].values()
        if request.get("feedback_source_key") == scope["request_key"]
        and request.get("feedback_event_id")
    }

    def selects_previous(answer):
        selected = (answer.get("input_data") or {}).get("artifact_version") or {}
        return answer.get("source_id") in feedback_ids and all(
            selected.get(k) == v for k, v in previous.items()
        )

    if not any(selects_previous(answer) for answer in goal_answers(parent)):
        raise XiaoxBindingError(
            "draft_version_unavailable", "修订须引用原对话反馈所选的草稿"
        )
    for row in calls.values():
        if (
            draft_action(row)
            and row["draft_scope"].get("request_key") == scope["request_key"]
            and row["params"][DRAFT]["previous_version"] == previous
            and row.get("state") not in {"cancelled", "rejected"}
            and not receipt_settled_failure(row)
        ):
            raise XiaoxBindingError(
                "draft_version_conflict", "这个草稿版本已有修订请求"
            )
    records = intermediate_artifact_records(
        parent,
        store.repository.get,
        version=previous,
        drafts=True,
        source_key=scope["request_key"],
    )
    for item, _, artifact in records:
        if artifact.metadata[DRAFT]["content_sha256"] == content_digest(proposal):
            raise XiaoxBindingError("draft_unchanged", "修订需要已经修改的文稿正文")
        return {**scope, "version": item["version"] + 1}
    raise XiaoxBindingError("draft_version_unavailable", "原草稿版本不可用")


def pending_approval_preview(child, principal, read_run):
    """Render approved-to-view text only for the original account's current review."""
    from app.application.agent_orchestrator.approval_grant import waiting_step
    from app.application.agent_orchestrator.unified_task import run_owned_by
    from app.domain.office_draft import draft_preview
    from app.infrastructure.xiaox.binding import (
        XiaoxBinding,
        XiaoxBindingStore,
    )
    from app.infrastructure.xiaox.tools import XiaoxToolBridge

    step = waiting_step(child)
    if (
        principal is None
        or step is None
        or (step.tool_id, step.action) != OFFICE_ACTION
        or DRAFT not in step.params
    ):
        return None
    parent_id = (child.metadata.get("runtime_context") or {}).get("parent_run_id")
    parent = read_run(parent_id) if parent_id else None
    if (
        parent is None
        or not run_owned_by(parent, principal)
        or not run_owned_by(child, principal)
    ):
        return None
    context = parent.metadata.get("runtime_context") or {}
    if (
        not principal.actor_authorization
        or principal.actor_authorization != context.get("_actor_authorization")
        or (principal.mod_authorization or None)
        != (context.get("_mod_authorization") or None)
    ):
        return None
    try:
        binding = XiaoxBinding(parent)
        scope = original_scope(parent, approval_states=("waiting_user",))
        row = _draft_call(binding.metadata.get("calls") or {}, child)
        if (
            row is None
            or row["params"] != step.params
            or any(row["draft_scope"].get(k) != v for k, v in scope.items())
        ):
            return None
        XiaoxBindingStore._validate_authority(parent, binding.metadata, read_only=True)
        XiaoxToolBridge.authorized_action_spec(binding, row)
        return (
            step.step_id,
            f"发布第 {row['draft_scope']['version']} 版待验收草稿\n{draft_preview(step.params)}",
        )
    except (OSError, KeyError, TypeError, ValueError):
        return None


def _original_approval(child, step):
    """Both original execution policies bind an immutable action on its SQL child."""
    from app.application.agent_orchestrator.approval_grant import approval_scope_matches
    from app.application.agent_orchestrator.orchestrator import AgentOrchestrator

    if approval_scope_matches(child, step):
        return True
    context = child.metadata.get("runtime_context") or {}
    if context.get("chat_approval_mode") not in {"auto", "full"}:
        return False
    decision = AgentOrchestrator.auto_execution_decision(step, context, preview=True)
    if not decision:
        return False
    expected = {
        "step_id": step.step_id,
        "tool_id": step.tool_id,
        "action": step.action,
        "decision": decision["decision"],
        "risk": decision["risk"],
    }
    return any(
        event.event_type == "step.auto_approved"
        and all(event.data.get(k) == v for k, v in expected.items())
        for event in child.events
    )


def publish_approved_draft(params, context):
    from app.application.agent_orchestrator.artifact_files import store_scoped_run_file
    from app.domain.shared_services.kitten_ai_document.generate import build_docx_bytes
    from app.infrastructure.xiaox.receipts import (
        action_parent,
        intermediate_artifact_records,
    )

    proposal = draft_proposal(params)
    owned = action_parent(context)
    if owned is None:
        raise PermissionError("草稿发布仅限原任务")
    store, binding, child = owned
    calls = binding.metadata.get("calls") or {}
    original = _draft_call(calls, child)
    # The signed approval can project the parent as running before the child writes.
    scope = original_scope(binding.run, approval_states=("waiting_user", "running"))
    step = next(
        (step for step in child.steps if step.step_id == context.get("step_id")), None
    )
    if (
        original is None
        or step is None
        or (step.tool_id, step.action) != OFFICE_ACTION
        or original["params"] != step.params
        or step.params.get(DRAFT) != proposal
        or any(
            original["draft_scope"].get(key) != value for key, value in scope.items()
        )
        or canonical_digest(step.params) != context.get("input_sha256")
        or not _original_approval(child, step)
    ):
        raise PermissionError("原草稿审批或作用域不可核对")
    store._validate_authority(binding.run, binding.metadata)
    previous = proposal["previous_version"]
    version = original["draft_scope"]["version"]
    if previous is not None:
        records = intermediate_artifact_records(
            binding.run,
            store.repository.get,
            version=previous,
            drafts=True,
            source_key=scope["request_key"],
        )
        prior = next(records, None)
        if prior is None or prior[0]["version"] + 1 != version:
            raise PermissionError("修订前版不可核对")
    content, name = build_docx_bytes(
        {
            "title": proposal["title"],
            "sections": [{"paragraphs": proposal["paragraphs"]}],
        }
    )
    file = store_scoped_run_file(content, name=name, context=context)
    file.update(artifact_type="office_document", source="generate_office_document")
    file["metadata"][DRAFT] = {
        **original["draft_scope"],
        "previous_version": previous,
        "content_sha256": content_digest(proposal),
    }
    return {
        "success": True,
        "message": f"已发布第 {version} 版草稿，待验收。",
        "file_name": file["name"],
        "download_url": file["uri"],
        "artifacts": [file],
    }


def draft_readable(
    parent, child, artifact, source_key, *, locked_db=None, credential_current=None
):
    from app.application.agent_orchestrator.artifact_files import read_owned_run_file
    from app.infrastructure.xiaox.binding import (
        XiaoxBinding,
        XiaoxBindingError,
        XiaoxBindingStore,
    )
    from app.infrastructure.xiaox.tools import XiaoxToolBridge

    marker = artifact.metadata.get(DRAFT)
    if not isinstance(marker, dict) or marker.get("request_key") != source_key:
        return False
    try:
        scope = original_scope(parent, source_key)
        if any(marker.get(key) != value for key, value in scope.items()):
            return False
        native = parent.metadata["xiaox_runtime"]
        original = _draft_call(native["calls"], child)
        step = next(
            (s for s in child.steps if s.step_id == artifact.metadata.get("step_id")),
            None,
        )
        if (
            original is None
            or step is None
            or (step.tool_id, step.action) != OFFICE_ACTION
            or original["params"] != step.params
            or marker
            != {
                **original["draft_scope"],
                "previous_version": step.params[DRAFT]["previous_version"],
                "content_sha256": content_digest(step.params[DRAFT]),
            }
            or not _original_approval(child, step)
        ):
            return False
        XiaoxBindingStore._validate_authority(
            parent,
            native,
            locked_db,
            credential_current=credential_current,
            read_only=locked_db is None,
        )
        XiaoxToolBridge.authorized_action_spec(XiaoxBinding(parent), original)
        read_owned_run_file(child, artifact)
        return True
    except (OSError, ValueError, KeyError, XiaoxBindingError):
        return False
