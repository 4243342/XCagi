"""Durable, owner-scoped conversation history for desktop agent tasks."""

from __future__ import annotations

import json
from datetime import datetime
from html.parser import HTMLParser
from typing import Any

from app.db.models import AIConversation, AIConversationSession
from app.db.session import get_db
from app.domain.conversation.message_visibility import (
    EMPLOYEE_MEMORY_PREFIX,
    employee_memory_rows,
    ordered_public_sessions,
    public_messages,
)
from app.domain.conversation.storage_scope import session_page_scope, storage_tenant
from app.domain.shared_services.conversation_service import (
    ConversationRevisionError as ConversationRevisionError,
)
from app.domain.shared_services.conversation_service import (
    begin_conversation_write,
    delete_owned_conversation,
    lock_conversation_session,
    public_session_metadata,
    queued_chat_binding,
    read_chat_metadata,
    tombstone_locked_conversation,
)


def durable_user_id(value: Any) -> int | None:
    text = str(value or "").strip()
    if not text.isdecimal() or len(text) > 19:
        return None
    parsed = int(text)
    return parsed if 0 < parsed <= 2**63 - 1 else None


class _PlainTextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def _plain_text(value: Any) -> str:
    parser = _PlainTextParser()
    parser.feed(str(value or ""))
    parser.close()
    return "".join(parser.parts).strip()


def _session_row(
    db, session: AIConversationSession, *, has_private: bool | None = None
) -> dict[str, Any]:
    title, summary, count, updated = public_session_metadata(db, session, has_private=has_private)
    return {
        "session_id": session.public_session_id,
        "revision": int(session.revision or 0),
        "title": title,
        "summary": summary or "",
        "message_count": int(count or 0),
        "created_at": session.created_at.isoformat() if session.created_at else None,
        "last_message_at": updated.isoformat() if updated else None,
    }


def _message_row(message: AIConversation, session_id: str) -> dict[str, Any]:
    return {
        "id": message.id,
        "session_id": session_id,
        "role": message.role,
        "content": message.content,
        "intent": message.intent or "",
        "metadata": message.conversation_metadata or "",
        "timestamp": message.created_at.isoformat() if message.created_at else None,
    }


def _message_suffix(db: Any, session_id: str, user_id: int, message_id: int):
    return db.query(AIConversation).filter(
        AIConversation.session_id == session_id,
        AIConversation.user_id == str(user_id),
        AIConversation.id >= message_id,
        public_messages(db),
    )


def _stage_summary(run: Any) -> str:
    """Read-only progress from the scoped run ledger, not a new business receipt."""
    from app.application.agent_orchestrator.run_events import EventCursorExpired, events_after

    steps = run.steps
    settled = sum(step.status in {"completed", "failed", "skipped"} for step in steps)
    failed = sum(step.status == "failed" for step in steps)
    try:
        events = events_after(run.run_id, run.events)
    except EventCursorExpired:
        # Do not manufacture progress from incomplete or conflicting evidence.
        return ""
    calls: dict[tuple[str, str, str], set[str]] = {}
    turns: set[tuple[str, str]] = set()
    for event in events:
        data = event.data
        if data.get("protocol") != "xiaox.lifecycle.v1":
            continue
        thread = str(data.get("thread_id") or "")
        turn = str(data.get("turn_id") or "")
        if not thread or not turn:
            continue
        if event.event_type == "runtime.xiaox.turn.completed" and data.get("status") == "completed":
            turns.add((thread, turn))
        item = str(data.get("item_id") or "")
        if (
            event.event_type == "runtime.xiaox.item.completed"
            and data.get("item_type") == "mcpToolCall"
            and item
        ):
            calls.setdefault((thread, turn, item), set()).add(str(data.get("status") or "unknown"))
    facts = []
    if settled:
        facts.append(f"已有 {settled}/{len(steps)} 个执行步骤结束（失败 {failed} 个）")
    if calls:
        completed = sum(states == {"completed"} for states in calls.values())
        facts.append(f"已记录 {len(calls)} 次工具调用结束（{completed} 次调用状态为完成）")
    if turns:
        facts.append(f"已结束 {len(turns)} 轮执行")
    if not facts:
        return ""
    return "阶段性总结：" + "；".join(facts) + "。原任务仍在执行，业务结果尚未确认。"


_TERMINAL_TURNS = {"completed", "failed", "cancelled", "rejected", "interrupted", "unknown"}


def _turn_matches(run: Any, run_id: str, context: dict, revision: int) -> bool:
    from app.application.agent_orchestrator.run_models import RunContextScope

    scope = RunContextScope(context["tenant_id"], context["mod_id"], context["session_id"], revision)
    return run.run_id == run_id and run.user_id == str(context["local_user_id"]) and scope.matches(run)


def _turn_progress(view: dict, run: Any, status: str, messages: dict) -> dict:
    stage = _stage_summary(run) if run and status in {"running", "planning", "retrying"} else ""
    if stage:
        view["stage_summary"] = stage
    view.update(
        status=status,
        requires_reconciliation=status == "unknown",
        retryable=False,
        message=stage or {
            "failed": "原任务执行失败，请查看任务回执。",
            "rejected": "原任务已被拒绝。",
            "blocked": "原任务已阻断，请核对任务状态。",
            **messages,
        }.get(status, "原任务尚未完成，请继续查看回执。"),
    )
    return view


def _stored_turn_view(context: dict[str, Any], turn_id: str) -> dict[str, Any] | None:
    """Read the original durable receipt and refresh only its bound execution."""
    from app.application.agent_orchestrator.trace_payloads import _payload_status
    from app.application.ai_chat import dialogue_memory
    from app.domain.task_lifecycle.results import execution_result_pending_state

    if not context["tenant_id"]:
        return None
    view: dict[str, Any] = {
        "turn_id": turn_id,
        "run_id": "",
        "receipt_kind": "turn",
        "durable": True,
        "status": "unknown",
        "message": "原任务结果尚待核对，请勿重复提交。",
        "requires_reconciliation": True,
        "retryable": False,
    }
    try:
        stored = dialogue_memory.stored_turn_receipt(context, turn_id)
        if stored is None:
            status = dialogue_memory.turn_status(dialogue_memory.conversation_key(context), turn_id)
            if status == "processing":
                return {**view, "status": "running", "message": "原任务仍在执行，请继续查看回执。"}
            return view if status in {"interrupted", "unknown"} else None
    except ConversationRevisionError:
        return view
    payload = stored["payload"]
    run = None
    run_id = str(payload.get("run_id") or payload.get("agent_run_id") or "")
    if run_id:
        from app.application.agent_orchestrator import business_harness
        from app.application.agent_orchestrator.run_audit_scope import _step_results
        from app.application.agent_orchestrator.run_repository import get_agent_run_repository
        from app.application.agent_orchestrator.task_execution_models import dispatched_run_state

        view.update(run_id=run_id, receipt_kind="run")
        run = get_agent_run_repository().get(run_id)
        if (
            run is None
            or not _turn_matches(run, run_id, context, stored["revision"])
            or (run.metadata.get("runtime_context") or {}).get("turn_id") != turn_id
        ):
            return view
        outputs = business_harness._iter_result_payloads(run)
        business_result = run.final_output.get("business_result")
        if isinstance(business_result, dict):
            outputs.append(business_result)
        payload = {
            "execution_state": run.status
            if run.status in {"queued", "planning", "running", "retrying"}
            else dispatched_run_state(run)[0],
            **_step_results(run, outputs),
        }
        if (run.metadata.get("recovery") or {}).get("state") == "manual_reconciliation_required":
            payload["requires_reconciliation"] = True
        if run.status == "completed" and any(
            step.status not in {"completed", "skipped"} for step in run.steps
        ):
            payload["requires_reconciliation"] = True
        view["task_id"] = business_harness.harness_event_context(run)["task_id"]
    state = execution_result_pending_state(payload) or _payload_status(payload)
    state = {"accepted": "queued", "pending": "queued", "processing": "running"}.get(state, state)
    if state != "completed":
        return _turn_progress(view, run, state, {
            "cancelled": "原任务已取消。",
            "waiting_approval": "原任务正在等待审批。",
            "waiting_auth": "原任务正在等待授权。",
            "waiting_input": "原任务正在等待补充信息。",
            "paused": "原任务已暂停。",
            "unknown": view["message"],
        })
    if run is None:
        message = payload.get("response") or payload.get("message") or ""
    else:
        from app.application.ai_chat.queued_chat_delivery import _reply_changed

        result = run.final_output.get("xiaox_result")
        if isinstance(result, dict) and _reply_changed(result):
            return view  # The task summary can contain the same changed reply.
        if (
            run.status == "completed" and run.metadata.get("runtime_type") == "xiaox"
            and isinstance(result, dict) and result.get("run_id") == run_id
            and result.get("ok") is True and result.get("execution_state") == "completed"
            and isinstance(result.get("output"), str) and result["output"].strip()
        ):
            # Task summaries are bounded. Rebuild the reply through the live chat projection.
            from app.application.agent_runtime.chat import runtime_chat_payload
            from app.application.agent_runtime.public_result import public_runtime_result

            message = runtime_chat_payload(public_runtime_result(result))["response"]
        else:
            message = business_harness._result_summary(run, outputs)
    message = dialogue_memory._redact_input(_plain_text(message))
    view.update(status=state, requires_reconciliation=False, message=message)
    return view


def _queued_history_rows(page, context, *, include_legacy=False):
    from app.application.ai_chat.dialogue_memory import conversation_key

    scope = conversation_key(context)
    for row in page["messages"]:
        if row["role"] != "assistant":
            continue
        metadata = read_chat_metadata(row["metadata"])
        if metadata is None:
            continue
        marked = queued_chat_binding(metadata)
        binding = marked or queued_chat_binding(metadata, include_legacy=include_legacy)
        if binding is not None and binding[2] == scope:
            yield row, binding[0], binding[1], metadata["summary"].get("status"), marked is not None


def _refresh_queued_turn(
    context: dict[str, Any], view: dict[str, Any], row: dict[str, Any]
) -> dict[str, Any] | None:
    """Refresh the unfinished original request without replacing its committed reply."""
    from app.application.agent_orchestrator.run_lifecycle import requires_retry_reconciliation
    from app.application.agent_orchestrator.run_repository import get_agent_run_repository
    from app.application.ai_chat.conversation_history import QUEUE_CONTROL_MESSAGES
    from app.application.ai_chat.queued_chat_delivery import valid_chat_queue_metadata
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

    run = get_agent_run_repository().get(view["run_id"])
    if run is None:
        return _persisted_turn_receipt([row], context, view["turn_id"])
    if (
        not valid_chat_queue_metadata(run)
        or run.metadata.get("runtime_type") != "xiaox"
        or not _turn_matches(run, view["run_id"], context, context["_conversation_revision"])
    ):
        return None
    key = canonical_digest({"turn_id": view["turn_id"], "owner": run.user_id})
    receipt = (run.metadata.get("runtime_requests") or {}).get(key)
    if not isinstance(receipt, dict) or receipt.get("turn_id") != view["turn_id"]:
        return None
    result = receipt.get("result")
    if receipt.get("state") == "returned" and (
        not isinstance(result, dict) or result.get("run_id") != run.run_id
    ):
        return None
    pending = run.metadata.get("_xiaox_queued_request") or {}
    if view["status"] in _TERMINAL_TURNS or (
        pending.get("request_key") != key
        and not (
            pending.get("task") == run.message
            and pending.get("input_data") == run.metadata.get("_xiaox_input_data")
            and pending.get("answer_to_waiting_input") is False
        )
    ):
        return view
    if run.status not in {"completed", "waiting_user"}:
        status = "unknown" if requires_retry_reconciliation(run) else run.status
        return _turn_progress(view, run, status, QUEUE_CONTROL_MESSAGES)
    return view


def _persisted_turn_receipt(
    messages: list[dict[str, Any]], context: dict[str, Any], turn_id: str
) -> dict[str, Any] | None:
    """Recover a terminal receipt from the owner's already persisted reply row."""
    from app.application.ai_chat.dialogue_memory import conversation_key

    scope_key = conversation_key(context)
    if not turn_id or not scope_key:
        return None
    for raw in reversed(messages):
        if raw.get("role") != "assistant":
            continue
        metadata = read_chat_metadata(raw.get("metadata"))
        if metadata is None:
            continue
        summary = metadata.get("summary")
        harness = metadata.get("business_harness")
        if (
            not isinstance(summary, dict)
            or not isinstance(harness, dict)
            or harness.get("recall_bound") is not True
            or harness.get("conversation_key") != scope_key
            or harness.get("turn_id") != turn_id
            or summary.get("turn_id") not in (None, "", turn_id)
            or (harness.get("queued_reply") is True and queued_chat_binding(metadata) is None)
        ):
            continue
        runs = [summary.get("run_id"), harness.get("run_id")]
        if runs[0] and runs[1] and runs[0] != runs[1]:
            continue
        ui = metadata.get("ui") if isinstance(metadata.get("ui"), dict) else {}
        if str(ui.get("workflowAction") or "").strip().lower() in {"queued", "running"}:
            continue
        state = str(summary.get("status") or "").strip().lower()
        if state in {"completed", "succeeded"}:
            status = "failed" if summary.get("success") is False else "completed"
        elif state in _TERMINAL_TURNS:
            status = state
        else:
            continue
        message_id = raw.get("id")
        content = str(raw.get("content") or "")
        if type(message_id) is not int or (status == "completed" and not content.strip()):
            continue
        run_id = str(runs[0] or runs[1] or "")
        return {
            "turn_id": turn_id,
            "run_id": run_id,
            "status": status,
            "receipt_kind": "run" if run_id else "turn",
            "durable": True,
            "message_id": message_id,
            "message": content,
            "requires_reconciliation": status == "unknown",
            **({"retryable": False} if status in {"cancelled", "unknown"} else {}),
        }
    return None


class TaskConversationStore:
    """Persist task chat turns without allowing cross-user session access."""

    def save_message(
        self,
        *,
        session_id: str,
        user_id: int,
        role: str,
        content: str,
        intent: str = "",
        metadata: str = "",
        client_message_id: str = "",
        expected_revision: int | None = None,
    ) -> int:
        from app.domain.conversation.client_metadata import strip_client_recall_binding

        metadata = strip_client_recall_binding(metadata)
        now = datetime.now()
        with get_db() as db:
            begin_conversation_write(db)
            session = lock_conversation_session(
                db,
                session_id=session_id,
                user_id=user_id,
                expected_revision=expected_revision,
                create=True,
            )

            if client_message_id:
                indexed_match = (
                    db.query(AIConversation)
                    .filter(
                        AIConversation.session_id == session.session_id,
                        AIConversation.user_id == str(user_id),
                        AIConversation.client_message_id == client_message_id,
                    )
                    .first()
                )
                if indexed_match is not None:
                    if indexed_match.role != role or indexed_match.content != content:
                        raise ValueError("message retry does not match the original content")
                    return int(indexed_match.id)
                marker = json.dumps({"client_message_id": client_message_id})[1:-1]
                legacy_candidates = (
                    db.query(AIConversation)
                    .filter(
                        AIConversation.session_id == session.session_id,
                        AIConversation.user_id == str(user_id),
                        AIConversation.client_message_id.is_(None),
                        AIConversation.conversation_metadata.contains(marker, autoescape=True),
                    )
                    .all()
                )
                for candidate in legacy_candidates:
                    try:
                        prior = json.loads(candidate.conversation_metadata or "{}")
                    except (TypeError, ValueError):
                        continue
                    if (
                        isinstance(prior, dict)
                        and prior.get("client_message_id") == client_message_id
                    ):
                        if candidate.role != role or candidate.content != content:
                            raise ValueError("message retry does not match the original content")
                        return int(candidate.id)
                try:
                    payload = json.loads(metadata or "{}")
                except (TypeError, ValueError):
                    payload = {}
                if not isinstance(payload, dict):
                    payload = {}
                payload["client_message_id"] = client_message_id
                metadata = json.dumps(payload, ensure_ascii=False)

            message = AIConversation(
                session_id=session.session_id,
                user_id=str(user_id),
                role=role,
                content=content,
                intent=intent,
                client_message_id=client_message_id or None,
                conversation_metadata=metadata,
                created_at=now,
            )
            db.add(message)
            session.message_count = int(session.message_count or 0) + 1
            session.last_message_at = now
            plain = _plain_text(content).replace("\n", " ")
            session.summary = f"{plain[:120]}…" if len(plain) > 120 else plain
            if not session.title and role == "user" and plain:
                session.title = f"{plain[:48]}…" if len(plain) > 48 else plain
            db.commit()
            db.refresh(message)
            return int(message.id)

    def get_conversation(
        self,
        *,
        session_id: str,
        user_id: int,
        limit: int = 50,
        before_id: int | None = None,
        after_id: int | None = None,
        turn_id: str | None = None,
        through_id: int | None = None,
    ) -> dict[str, Any]:
        """Owner-scoped keyset page; the initial page contains the newest messages."""
        from sqlalchemy import or_

        if before_id is not None and after_id is not None:
            raise ValueError("before_id and after_id are mutually exclusive")
        limit = max(1, min(int(limit), 200))
        with get_db() as db:
            session = (
                db.query(AIConversationSession)
                .filter(
                    session_page_scope(user_id),
                    AIConversationSession.public_session_id == session_id,
                    AIConversationSession.deleted_at.is_(None),
                    ~AIConversationSession.session_id.startswith(EMPLOYEE_MEMORY_PREFIX),
                )
                .first()
            )
            if session is None:
                return {
                    "session": None,
                    "messages": [],
                    "has_more": False,
                    "next_before_id": None,
                    "next_after_id": None,
                }
            query = db.query(AIConversation).filter(
                AIConversation.session_id == session.session_id,
                AIConversation.user_id == str(user_id),
                public_messages(db),
            )
            newest = (
                query.with_entities(AIConversation.id).order_by(AIConversation.id.desc()).first()
            )
            snapshot_latest_id = int(newest.id) if newest else 0
            if before_id is not None:
                query = query.filter(AIConversation.id < before_id)
            if after_id is not None:
                query = query.filter(AIConversation.id > after_id)
            if through_id is not None:
                query = query.filter(AIConversation.id <= through_id)
            if turn_id:
                markers = [
                    json.dumps({key: turn_id}, ensure_ascii=False, separators=sep)[1:-1]
                    for key in ("turn_id", "turnId")
                    for sep in ((",", ":"), (", ", ": "))
                ]
                query = query.filter(
                    or_(
                        *(
                            AIConversation.conversation_metadata.contains(marker, autoescape=True)
                            for marker in markers
                        )
                    )
                )
            ascending = after_id is not None
            rows = (
                query.order_by(AIConversation.id.asc() if ascending else AIConversation.id.desc())
                .limit(limit + 1)
                .all()
            )
            more = len(rows) > limit
            rows = rows[:limit]
            if not ascending:
                rows.reverse()
            return {
                "session": _session_row(db, session),
                "messages": [_message_row(row, session_id) for row in rows],
                "has_more": more,
                "next_before_id": int(rows[0].id) if more and rows and not ascending else None,
                "next_after_id": int(rows[-1].id) if more and rows and ascending else None,
                "snapshot_latest_id": snapshot_latest_id,
            }

    def iter_conversation_messages(self, *, session_id: str, user_id: int, batch_size: int = 200):
        """Read an authorized, bounded snapshot without an unbounded SQL .all()."""
        from app.domain.shared_services.conversation_service import ConversationRevisionError

        cursor, revision, through = 0, None, None
        while True:
            page = self.get_conversation(
                session_id=session_id,
                user_id=user_id,
                limit=batch_size,
                after_id=cursor,
                through_id=through,
            )
            session = page["session"]
            if session is None:
                if revision is not None:
                    raise ConversationRevisionError("conversation changed during history read")
                return
            current = int(session.get("revision") or 0)
            if revision is not None and current != revision:
                raise ConversationRevisionError("conversation changed during history read")
            revision = current
            if through is None:
                through = page["snapshot_latest_id"]
            yield from page["messages"]
            if not page["has_more"]:
                return
            cursor = page["next_after_id"]

    def get_history(
        self,
        *,
        session_id: str,
        user_id: int,
        mod_id: str = "",
        tenant_id: str | None = None,
        **pagination,
    ) -> dict[str, Any]:
        from app.application.ai_chat.conversation_history import (
            reconcile_queued_chat_reply,
            restore_runtime_history_files,
        )
        from app.infrastructure.tenant_scope import current_tenant_id

        page = self.get_conversation(session_id=session_id, user_id=user_id, **pagination)
        session = page["session"]
        revision = session.get("revision") if isinstance(session, dict) else None
        tenant = str(current_tenant_id() or "") if tenant_id is None else tenant_id
        turn_id = str(pagination.get("turn_id") or "")
        context = {
            "local_user_id": user_id,
            "tenant_id": tenant,
            "mod_id": mod_id,
            "session_id": session_id,
            "conversation_id": session_id,
            "_conversation_revision": revision,
        }
        repaired = False
        for _, queued_turn, run_id, status, marked in _queued_history_rows(
            page, context, include_legacy=True
        ):
            if status in {
                "queued",
                "unknown",
                "blocked",
                "failed",
                "running",
                "paused",
                "waiting_user",
                "waiting_approval",
                "waiting_auth",
            } and reconcile_queued_chat_reply(context, queued_turn, run_id, publish=marked):
                repaired = True
        if repaired:
            page = self.get_conversation(session_id=session_id, user_id=user_id, **pagination)
        session = page.pop("session")
        context["_conversation_revision"] = revision = (session or {}).get("revision")
        restore_runtime_history_files(page, context)
        selected_turn = None
        matched_queue = False
        if turn_id and type(revision) is int:
            for row, queued_turn, run_id, status, _ in _queued_history_rows(page, context):
                if queued_turn == turn_id and status != "queued":
                    # A rejected run binding must not fall through to memory or another task.
                    matched_queue = True
                    selected_turn = _refresh_queued_turn(
                        context,
                        {
                            "turn_id": turn_id,
                            "run_id": run_id,
                            "status": status,
                            "receipt_kind": "run",
                            "durable": True,
                            "message_id": row["id"],
                            "message": row["content"],
                            "requires_reconciliation": status == "unknown",
                            **({"retryable": False} if status in {"cancelled", "unknown"} else {}),
                        },
                        row,
                    )
                    break
            else:
                selected_turn = _stored_turn_view(context, turn_id) or _persisted_turn_receipt(
                    page["messages"], context, turn_id
                )
        if not matched_queue and selected_turn is None and type(revision) is int:
            from app.application.elt.batch_continuation import active_batch_turn

            selected_turn = active_batch_turn(
                owner=str(user_id),
                tenant=tenant,
                mod=mod_id,
                session=session_id,
                revision=session["revision"],
                turn_id=pagination.get("turn_id"),
                include_terminal=bool(pagination.get("turn_id")),
            )
        terminal = selected_turn and selected_turn["status"] in _TERMINAL_TURNS
        return {
            "success": True,
            "id": session_id,
            "title": session.get("title") if isinstance(session, dict) else None,
            "message_count": session["message_count"] if isinstance(session, dict) else 0,
            "revision": session.get("revision") if isinstance(session, dict) else None,
            "mod_id": mod_id,
            **page,
            **(
                {"turn_receipt" if terminal else "active_turn": selected_turn}
                if selected_turn
                else {}
            ),
            "metadata": {},
            "durable": True,
        }

    def list_sessions(
        self, *, user_id: int, limit: int, offset: int = 0, newest_created: bool = False
    ) -> list[dict[str, Any]]:
        with get_db() as db:
            query = ordered_public_sessions(db, include_private_presence=True).filter(
                session_page_scope(user_id)
            )
            if newest_created:
                query = query.order_by(None).order_by(
                    AIConversationSession.created_at.desc(), AIConversationSession.id.desc()
                )
            sessions = query.offset(offset).limit(limit).all()
            return [_session_row(db, session, has_private=private) for session, private in sessions]

    def prepare_revision(
        self, *, session_id: str, user_id: int, expected_revision: int | None = None
    ) -> int:
        """Register first turns before execution so clear/delete can fence them."""
        with get_db() as db:
            begin_conversation_write(db)
            session = lock_conversation_session(
                db,
                session_id=session_id,
                user_id=user_id,
                expected_revision=expected_revision,
                create=True,
            )
            revision = int(session.revision)
            db.commit()
            return revision

    def memory_snapshot(
        self,
        *,
        session_id: str,
        user_id: int,
        include_messages: bool = False,
        expected_scope: tuple[str, str] | None = None,
    ) -> dict[str, Any] | None:
        """The SQL lifecycle and surviving transcript are the projection authority."""
        with get_db() as db:
            session = (
                db.query(AIConversationSession)
                .filter(
                    session_page_scope(user_id),
                    AIConversationSession.public_session_id == session_id,
                    AIConversationSession.deleted_at.is_(None),
                    ~AIConversationSession.session_id.startswith(EMPLOYEE_MEMORY_PREFIX),
                )
                .first()
            )
            if session is None:
                return None
            if expected_scope is not None and (session.scope_tenant_id, session.scope_mod_id) != (
                storage_tenant(user_id, expected_scope[0]),
                expected_scope[1],
            ):
                return None
            messages = (
                (
                    db.query(AIConversation)
                    .filter(
                        AIConversation.session_id == session.session_id,
                        AIConversation.user_id == str(user_id),
                        public_messages(db),
                    )
                    .order_by(AIConversation.id.desc())
                    .limit(400)
                    .all()
                )
                if include_messages
                else []
            )
            return {
                "revision": int(session.revision),
                "messages": [_message_row(message, session_id) for message in reversed(messages)],
            }

    def has_legacy_employee_memory(self, *, session_id: str, user_id: int) -> bool:
        with get_db() as db:
            return (
                db.query(AIConversation.id)
                .join(AIConversationSession)
                .filter(
                    session_page_scope(user_id),
                    AIConversationSession.public_session_id == session_id,
                    AIConversation.user_id == str(user_id),
                    employee_memory_rows(db),
                )
                .first()
                is not None
            )

    def delete_session(self, *, session_id: str, user_id: int) -> bool:
        """Retain an owner-scoped tombstone, including IDs whose first turn is pending."""
        with get_db() as db:
            return delete_owned_conversation(db, session_id, user_id, tombstone_missing=True)

    def recall_snapshot(
        self, *, session_id: str, user_id: int, message_id: int
    ) -> tuple[int, list[dict[str, Any]]]:
        with get_db() as db:
            session = lock_conversation_session(db, session_id=session_id, user_id=user_id)
            suffix = _message_suffix(db, session.session_id, user_id, message_id)
            rows = suffix.order_by(AIConversation.id).limit(1001).all()
            if not rows or rows[0].id != message_id or rows[0].role != "user":
                raise PermissionError("只能撤回当前会话中自己发送的消息")
            if len(rows) > 1000:
                raise ConversationRevisionError("撤回范围过大，请从更近的消息开始")
            return int(session.revision or 0), [_message_row(row, session_id) for row in rows]

    def delete_messages_from(
        self,
        *,
        session_id: str,
        user_id: int,
        message_id: int,
        expected_revision: int | None = None,
        expected_ids: tuple[int, ...] | None = None,
    ) -> int:
        """Withdraw a user turn and fence every completion based on the old transcript."""
        with get_db() as db:
            begin_conversation_write(db)
            session = lock_conversation_session(
                db,
                session_id=session_id,
                user_id=user_id,
                expected_revision=expected_revision,
            )
            suffix = _message_suffix(db, session.session_id, user_id, message_id)
            target = suffix.filter(AIConversation.id == message_id).first()
            if target is None or target.role != "user":
                raise PermissionError("only user messages can be withdrawn")
            if expected_ids is not None:
                current = tuple(
                    row.id
                    for row in suffix.with_entities(AIConversation.id)
                    .order_by(AIConversation.id)
                    .limit(len(expected_ids) + 1)
                )
                if current != expected_ids:
                    raise ConversationRevisionError("会话已有新消息，撤回范围已变更")
            deleted = suffix.delete(synchronize_session=False)
            session.revision += 1
            remaining = db.query(AIConversation).filter(
                AIConversation.session_id == session.session_id,
                AIConversation.user_id == str(user_id),
                public_messages(db),
            )
            session.message_count = remaining.count()
            last = remaining.order_by(AIConversation.id.desc()).first()
            session.last_message_at = last.created_at if last else None
            plain = _plain_text(last.content if last else "").replace("\n", " ")
            session.summary = f"{plain[:120]}…" if len(plain) > 120 else plain
            db.commit()
            return int(deleted or 0)

    def clear_sessions(self, *, user_id: int) -> int:
        with get_db() as db:
            begin_conversation_write(db)
            sessions = (
                db.query(AIConversationSession)
                .filter(
                    session_page_scope(user_id),
                    AIConversationSession.deleted_at.is_(None),
                    ~AIConversationSession.session_id.startswith(EMPLOYEE_MEMORY_PREFIX),
                )
                .with_for_update()
                .all()
            )
            for session in sessions:
                tombstone_locked_conversation(db, session)
            db.commit()
            return len(sessions)


task_conversation_store = TaskConversationStore()
