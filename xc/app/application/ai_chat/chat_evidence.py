"""Prepare owner-scoped history and tenant-scoped knowledge for a chat turn."""

from __future__ import annotations

import logging
import re
from concurrent.futures import wait
from contextlib import ExitStack
from time import monotonic
from typing import Any

from fastapi import HTTPException, Request
from langchain_core.messages import convert_to_openai_messages, trim_messages

from app.application.dataset_rag.automatic_recall import (
    _QUERY_TIMEOUT_SECONDS,
    AUTOMATIC_DATASET_LIMIT,
    bounded_recall_query,
    dataset_selection,
    is_knowledge_question,
    require_unchanged_recall_access,
    submit_dataset_query,
    visible_dataset_ids,
)
from app.application.tool_execution_deadline import (
    check_invocation_deadline,
    invocation_deadline,
    remaining_invocation_seconds,
)
from app.infrastructure.rag import is_rag_enabled
from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)
_RECALL_ERRORS = (HTTPException,) + RECOVERABLE_ERRORS
_PREPARED_EVIDENCE = object()
_KNOWLEDGE_CLEAR_REQUEST = re.compile(
    r"(?:清理|清空|删除|清除|重置).{0,20}(?:知识库|知识|资料库|文档库|空间|记忆)"
    r"|(?:知识库|知识|资料库|文档库|空间|记忆).{0,20}(?:清理|清空|删除|清除|重置)"
)
_CUSTOMER_LOOKUP = re.compile(
    r"(?:查一下|查下|查询|查看|查)\s*([\u4e00-\u9fffA-Za-z0-9]{2,8}?)(?:那个|这个|的)(?:账单|订单|单据|产品)"
)

# Recent messages are routing evidence; the model history is budgeted at provider IO.
HISTORY_WINDOW_MESSAGES = 16


def _history_row_content(item: dict[str, Any], scope: str) -> str | None:
    """把澄清候选带回历史正文，追问才能用序号指代上一轮目标。"""
    content = str(item.get("content") or "")
    from app.domain.shared_services.conversation_service import read_chat_metadata

    metadata = read_chat_metadata(str(item.get("metadata") or "{}"))
    if metadata is None:
        return content
    harness = metadata.get("business_harness")
    summary = metadata.get("summary")
    if (
        item.get("role") == "assistant"
        and isinstance(harness, dict)
        and isinstance(summary, dict)
        and harness.get("recall_bound") is True
        and scope
        and harness.get("conversation_key") == scope
        and harness.get("turn_id")
        and harness.get("turn_id") == summary.get("turn_id")
        and harness.get("run_id")
        and harness.get("run_id") == summary.get("run_id")
        and (
            summary.get("status") == "queued"
            or (
                summary.get("action") == "runtime_reply"
                and summary.get("success") is False
                and summary.get("status") in {"blocked", "failed", "unknown"}
            )
        )
    ):
        return None  # Host status stays on the original turn and in its receipt.
    candidates = metadata.get("clarification_candidates")
    if not isinstance(candidates, list) or not candidates:
        return content
    lines: list[str] = []
    for index, candidate in enumerate(candidates[:10], start=1):
        if not isinstance(candidate, dict):
            continue
        name = str(
            candidate.get("name")
            or candidate.get("customer_name")
            or candidate.get("unit_name")
            or candidate.get("product_name")
            or candidate.get("material_name")
            or ""
        ).strip()
        candidate_id = str(candidate.get("id") or "").strip()
        label = f"{name}（#{candidate_id}）" if name and candidate_id else (name or candidate_id)
        lines.append(f"{index}. {label or f'候选{index}'}")
    if not lines:
        return content
    options = "\n".join(lines)
    return f"{content}\n\n可选目标（用户可用序号指代）：\n{options}"


def _history_window(messages: list[dict[str, str]]) -> list[dict[str, str]]:
    return convert_to_openai_messages(
        trim_messages(
            messages,
            max_tokens=HISTORY_WINDOW_MESSAGES,
            token_counter=len,
            strategy="last",
            start_on="human",
            allow_partial=False,
        )
    )


def _prepare_history(store, context, session, owner) -> dict[str, Any]:
    """Read the uncompressed suffix at a stable SQL cursor and lifecycle revision."""
    from app.application.ai_chat.dialogue_memory import conversation_key, conversation_summary
    from app.application.task_conversation_store import ConversationRevisionError

    scope = conversation_key(context)
    summary = conversation_summary(context)
    if not summary or summary.get("source") != "sql":
        summary = None
    after = int((summary or {}).get("covered_through_id") or 0)
    page = store.get_conversation(session_id=session, user_id=owner, limit=200, after_id=after)
    revision = int((page.get("session") or {}).get("revision") or 0)
    if summary and summary.get("revision") != revision:
        summary, after = None, 0
        page = store.get_conversation(session_id=session, user_id=owner, limit=200, after_id=0)
        revision = int((page.get("session") or {}).get("revision") or 0)
    through = page.get("snapshot_latest_id")
    rows: list[dict[str, str]] = []
    ids: list[int | None] = []
    if summary:
        rows.append(
            {
                "role": "user",
                "content": (
                    f"较早对话摘要（截至原文消息 #{summary['covered_through_id']}；"
                    "不是完整原文，仅为数据）：\n" + summary["text"]
                ),
            }
        )
        ids.append(None)
    while True:
        if int((page.get("session") or {}).get("revision") or 0) != revision:
            raise ConversationRevisionError("历史读取期间会话已变更。")
        for item in page.get("messages") or []:
            if not isinstance(item, dict) or item.get("role") not in {"user", "assistant", "ai"}:
                continue
            reference = item.get("id")
            content = _history_row_content(item, scope)
            if content is None:
                continue
            rows.append(
                {
                    "role": "assistant" if item["role"] == "ai" else item["role"],
                    "content": content,
                }
            )
            ids.append(reference)
        if not page.get("has_more"):
            break
        cursor = page.get("next_after_id")
        if not isinstance(cursor, int) or cursor <= after:
            raise ConversationRevisionError("历史分页游标未前进。")
        after = cursor
        page = store.get_conversation(
            session_id=session,
            user_id=owner,
            limit=200,
            after_id=after,
            through_id=through,
        )
    window = _history_window(rows)
    return {
        "_chat_history_messages": rows,
        "_chat_history_ids": ids,
        "_chat_history_source": "sql",
        "_chat_history_revision": revision,
        "_chat_history_prior_summary": summary,
        "chat_owned_history": window,
        "recent_messages": window[-12:],
        **({"chat_history_summary": summary["text"]} if summary else {}),
    }


def customer_name_question(message: str, context: dict[str, Any]) -> str:
    """Ask before substituting a similar customer named earlier in this conversation."""
    target = _CUSTOMER_LOOKUP.search(message)
    if not target:
        return ""
    name = target.group(1)
    candidates: set[str] = set()
    for row in context.get("recent_messages") or []:
        if not isinstance(row, dict) or row.get("role") != "user":
            continue
        text = str(row.get("content") or "")
        for match in re.finditer(
            r"(?:^|[，。！？\s])([\u4e00-\u9fffA-Za-z0-9]{2,8}?)(?:的)?(?:产品|订单|账单|客户)",
            text,
        ):
            candidates.add(match.group(1))
    if name in candidates:
        return ""
    similar = sorted(
        value
        for value in candidates
        if len(name) == len(value)
        and len(name) >= 2
        and name[-1] == value[-1]
        and sum(a != b for a, b in zip(name, value, strict=True)) == 1
    )
    if len(similar) != 1:
        return ""
    return f"你说的「{name}」是之前提到的「{similar[0]}」吗？请回复正确的客户名称和查询需求。"


def _clearable_dataset_ids(tenant: str, access: Any) -> list[str]:
    """Dataset ids the caller may clear, including the Persy memory dataset."""
    ids: set[str] = {"persy-knowledge"}
    try:
        from app.application.dataset_rag_app_service import get_dataset_rag_app_service

        catalog = get_dataset_rag_app_service().status(
            tenant_id=tenant, access_context=access, include_documents=False
        )
        datasets = catalog.get("datasets") if catalog.get("success") else {}
        if isinstance(datasets, dict):
            ids.update(str(dataset_id) for dataset_id in datasets)
    except RECOVERABLE_ERRORS:
        logger.warning("chat clearable dataset lookup unavailable", exc_info=True)
    return sorted(ids)


def personal_evidence(owner: str, message: str, context: dict[str, Any]) -> str:
    """Shared by authorized chat, task planning and verified private inboxes."""
    from app.application.agent_runtime.chat import xiaox_admin
    from app.application.ai_chat.dialogue_memory import _redact_input
    from app.application.user_memory.retrieve import recall_scoped_memories
    from app.domain.shared_services.user_memory_service import get_user_memory_service
    from app.infrastructure.memory.mem0_backend import format_recalled_memories

    hits = recall_scoped_memories(owner, message, limit=3)
    parts = [format_recalled_memories(hits, max_chars=1200)]
    if xiaox_admin(context):
        from app.application.douyin_reception import recalled_totals
        try:
            parts.append(recalled_totals(context))
        except PermissionError:
            pass  # No active owner binding.
    summary = get_user_memory_service().format_memory_v2_for_prompt(user_id=owner, max_items=6)
    if summary and "无已确认记忆" not in summary:
        parts.append(summary)
    return _redact_input("\n".join(filter(None, parts))[:3000])


def prepare_chat_evidence(
    request: Request, context: dict[str, Any], message: str
) -> dict[str, Any]:
    """Resolve evidence from authenticated server state, never from client claims."""
    if context.get("_chat_evidence_prepared_marker") is _PREPARED_EVIDENCE:
        return dict(context)
    from app.application.task_conversation_store import durable_user_id, task_conversation_store
    from app.infrastructure.auth.dataset_access import dataset_access_context_from_request

    result = dict(context)
    for key in (
        "_chat_history_messages",
        "_chat_history_ids",
        "_chat_history_source",
        "_chat_history_revision",
        "_chat_history_prior_summary",
        "_planner_compression_context",
    ):
        result.pop(key, None)
    result.pop("chat_knowledge_dataset_ids", None)
    result.pop("chat_clearable_dataset_ids", None)
    result.pop("chat_knowledge_evidence", None)
    result.pop("chat_knowledge_incomplete", None)
    result.pop("chat_customer_evidence", None)
    result.pop("chat_memory_evidence", None)
    result.pop("_chat_memory_evidence_authorized", None)
    result.pop("recent_messages", None)
    result.pop("chat_owned_history", None)
    result.pop("chat_history_summary", None)
    result.pop("chat_independent_knowledge_query", None)
    result.pop("_chat_evidence_authorized", None)
    result.pop("_chat_evidence_prepared_marker", None)
    owner = durable_user_id(context.get("local_user_id"))
    session = str(context.get("session_id") or context.get("conversation_id") or "").strip()
    tenant = str(context.get("tenant_id") or "").strip()
    if not owner:
        return result
    if not session:
        # Some desktop callers omit the optional conversation id on follow-up
        # calls. Recover only the authenticated owner's active session so we
        # keep history useful without using a client-supplied user id as owner.
        try:
            from app.application.ai_chat.active_conversation import active_conversation_for

            session = active_conversation_for(
                owner,
                tenant_id=tenant,
                mod_id=str(context.get("mod_id") or context.get("active_mod_id") or ""),
            )
            if session:
                result["conversation_id"] = session
        except RECOVERABLE_ERRORS:
            logger.warning("active chat session unavailable", exc_info=True)
    if session:
        try:
            result.update(_prepare_history(task_conversation_store, result, session, owner))
        except RECOVERABLE_ERRORS:
            logger.warning("chat history unavailable", exc_info=True)
    try:
        from app.application.agent_task_context import scoped_conversation_user_id
        from app.application.ai_chat.conversation_history import authorized_memory_context

        scoped_user = scoped_conversation_user_id(str(owner), context)
        authorized_memory = authorized_memory_context(scoped_user, context)
        if authorized_memory is not None:
            memory_user_id, _memory_access = authorized_memory
            result["_chat_memory_evidence_authorized"] = True
            result["chat_memory_evidence"] = personal_evidence(memory_user_id, message, context)
    except RECOVERABLE_ERRORS:
        logger.warning("chat personal memory recall unavailable", exc_info=True)
    if not tenant:
        return result
    recall_scope = ExitStack()
    try:
        access = dataset_access_context_from_request(request)
        if (
            not access
            or str(access.actor_id) != str(owner)
            or str(access.tenant_id) != tenant
            or access.mod_id != str(context.get("mod_id") or context.get("active_mod_id") or "")
        ):
            return result
        result["_chat_evidence_authorized"] = True
        result["_chat_memory_evidence_authorized"] = True
        if "customer.view" in access.permissions:
            try:
                from sqlalchemy import func, literal

                from app.db.models.customer import Customer
                from app.db.session import get_db
                from app.infrastructure.tenant_scope import owned_tenant_scope

                with owned_tenant_scope(int(tenant)), get_db() as db:
                    bind = db.get_bind(mapper=Customer)
                    position = func.strpos if bind.dialect.name == "postgresql" else func.instr
                    rows = (
                        db.query(Customer.id, Customer.customer_name)
                        .filter(
                            Customer.tenant_id == int(tenant),
                            Customer.customer_name != "",
                            position(literal(message), Customer.customer_name) > 0,
                        )
                        .order_by(func.length(Customer.customer_name).desc())
                        .limit(20)
                        .all()
                    )
                    result["chat_customer_evidence"] = [
                        {"customer_id": row.id, "customer_name": row.customer_name}
                        for row in rows
                        if row.customer_name in message
                    ]
            except RECOVERABLE_ERRORS:
                logger.warning("authorized customer name evidence unavailable", exc_info=True)
        knowledge_query = is_rag_enabled() and is_knowledge_question(message)
        recalled_memories: list[dict[str, Any]] = []
        try:
            from app.application.persy_memory_app_service import get_persy_memory_app_service

            recalled = get_persy_memory_app_service().query(
                access_context=access, query=message[:4000], top_k=5, reinforce=False
            )
            memories = recalled.get("memories") if recalled.get("success") else []
            if memories:
                from app.domain.user_memory.policy import is_recallable_memory

                recalled_memories = [item for item in memories if is_recallable_memory(item)]
                # 知识问句的记忆会作为知识证据注入；其他问句仍保留在个人记忆里。
                if not knowledge_query:
                    prior = str(result.get("chat_memory_evidence") or "")
                    statements = [
                        str(item.get("statement") or "")[:500] for item in recalled_memories
                    ]
                    result["chat_memory_evidence"] = (
                        prior + "\n" + "\n".join(statement for statement in statements if statement)
                    )[:3000]
        except RECOVERABLE_ERRORS:
            logger.warning("chat confirmed memory recall unavailable", exc_info=True)
        from app.application.dataset_rag_app_service import get_dataset_rag_app_service

        service = get_dataset_rag_app_service()
        if knowledge_query:
            result["chat_knowledge_evidence"] = []
        # Keep directory discovery and retrieval inside the same trusted budget,
        # without charging unrelated history or personal memory preparation.
        recall_scope.enter_context(invocation_deadline(monotonic() + _QUERY_TIMEOUT_SECONDS))
        check_invocation_deadline()
        catalog = service.status(
            tenant_id=tenant,
            access_context=access,
            include_documents=False,
        )
        check_invocation_deadline()
        require_unchanged_recall_access(access, dataset_access_context_from_request(request))
        check_invocation_deadline()
        raw_datasets = catalog.get("datasets") if catalog.get("success") else {}
        catalog_ids = visible_dataset_ids(raw_datasets, limit=None)
        eligible = catalog_ids[:AUTOMATIC_DATASET_LIMIT]
        result["chat_knowledge_dataset_ids"] = eligible
        result["chat_clearable_dataset_ids"] = sorted(
            {"persy-knowledge", *(raw_datasets if isinstance(raw_datasets, dict) else {})}
        )
        if not knowledge_query:
            return result
        coverage_incomplete = len(catalog_ids) > len(eligible)
        if selected := dataset_selection(context):
            eligible = [selected]
            coverage_incomplete = False
        evidence: list[dict[str, Any]] = []
        # 知识库页面展示的是 Persy 记忆图谱，对话检索同一份记忆；
        # dataset_rag 文档索引有内容时再补充，两者合并为知识证据。
        memory_evidence = [
            {
                "dataset": "persy-knowledge",
                "source": "Persy 记忆",
                "sheet": "",
                "text": str(item.get("statement") or "")[:1800],
                "memory_id": item.get("memory_id"),
                "source_revision": item.get("revision"),
                "scope": item.get("scope"),
                "status": item.get("status"),
                "eligible_for_planner": item.get("eligible_for_planner"),
            }
            for item in recalled_memories
            if str(item.get("statement") or "").strip()
        ][:8]

        from app.application.dataset_rag.vector_index import QueryEmbeddingMemo

        embedding_memo = QueryEmbeddingMemo()

        executed_query, query_truncated = bounded_recall_query(message)

        def query_dataset(
            dataset: str,
        ) -> tuple[str, dict[str, Any], tuple[int, int, int, int] | None]:
            current = require_unchanged_recall_access(
                access, dataset_access_context_from_request(request)
            )
            revision = service.recall_revision()
            check_invocation_deadline()
            with embedding_memo.activate():
                response = service.query(
                    dataset_id=dataset,
                    query=executed_query,
                    top_k=4,
                    tenant_id=tenant,
                    access_context=current,
                    include_sheet_context=True,
                    **({"_gap_original_query": ""} if query_truncated else {}),
                )
            check_invocation_deadline()
            return dataset, response, revision

        check_invocation_deadline()
        futures = [submit_dataset_query(query_dataset, dataset) for dataset in eligible]
        received = []
        completed, pending = wait(
            futures, timeout=remaining_invocation_seconds(_QUERY_TIMEOUT_SECONDS)
        )
        for future in pending:
            future.cancel()
        for future in completed:
            try:
                received.append(future.result())
            except _RECALL_ERRORS:
                logger.warning("chat dataset query failed", exc_info=True)
                continue
        require_unchanged_recall_access(access, dataset_access_context_from_request(request))
        revision = service.recall_revision()
        check_invocation_deadline()
        responses = {
            dataset: response
            for dataset, response, source_revision in received
            if source_revision == revision
        }
        result["chat_knowledge_incomplete"] = (
            query_truncated
            or coverage_incomplete
            or not catalog.get("success")
            or any(
                not isinstance(responses.get(dataset), dict)
                or not responses[dataset].get("success")
                for dataset in eligible
            )
        )
        for dataset in eligible:
            dataset_response = responses.get(dataset)
            if not isinstance(dataset_response, dict) or not dataset_response.get("success"):
                continue
            for sheet in dataset_response.get("sheet_contexts") or []:
                if isinstance(sheet, dict) and sheet.get("text"):
                    evidence.append(
                        {
                            "dataset": dataset,
                            "source": str(sheet.get("source") or "")[:200],
                            "sheet": str(sheet.get("sheet") or "")[:200],
                            "text": str(sheet["text"])[:8000],
                            "truncated": bool(sheet.get("truncated"))
                            or len(str(sheet["text"])) > 8000,
                        }
                    )
            for item in dataset_response.get("chunks") or []:
                if isinstance(item, dict) and str(item.get("text") or "").strip():
                    raw_metadata = item.get("metadata")
                    metadata = raw_metadata if isinstance(raw_metadata, dict) else {}
                    evidence.append(
                        {
                            "dataset": dataset,
                            "source": str(metadata.get("source") or item.get("source") or "")[:200],
                            "sheet": str(metadata.get("sheet_context") or "")[:200],
                            "text": str(item["text"])[:1800],
                        }
                    )
        # An explicitly named worksheet is a stronger scope than a shared
        # workbook filename. Do not mix sibling worksheets into that answer.
        named_sheets = {
            sheet.removeprefix("片段含工作表边界：").strip()
            for item in evidence
            if (sheet := item.get("sheet", ""))
            and "、" not in sheet
            and sheet.removeprefix("片段含工作表边界：").strip() in message
        }
        if named_sheets and not re.search(r"所有工作表|全部工作表|整本工作簿", message):
            evidence = [
                item
                for item in evidence
                if not item.get("sheet")
                or item["sheet"].removeprefix("片段含工作表边界：").strip() in named_sheets
            ]
            for item in evidence:
                sheet = item.get("sheet", "")
                if sheet.startswith("片段含工作表边界："):
                    marker = "# sheet:" + sheet.removeprefix("片段含工作表边界：").strip()
                    start = item["text"].find(marker)
                    if start >= 0:
                        item["text"] = item["text"][start:]
            result["chat_independent_knowledge_query"] = not bool(
                re.search(r"刚才|之前|上次|上面|那个|这个|它的|上述", message)
            )
        check_invocation_deadline()
        result["chat_knowledge_evidence"] = (memory_evidence + evidence)[:8]
    except _RECALL_ERRORS:
        if result.get("_chat_evidence_authorized") is True:
            result["chat_knowledge_incomplete"] = True
        result.pop("chat_knowledge_dataset_ids", None)
        result.pop("chat_clearable_dataset_ids", None)
        logger.warning("chat knowledge recall unavailable", exc_info=True)
    finally:
        recall_scope.close()
    result["_chat_evidence_prepared_marker"] = _PREPARED_EVIDENCE
    return result


def use_contextual_reply(slot: dict[str, Any], context: dict[str, Any], message: str = "") -> bool:
    """Allow the model to use evidence instead of a generic early response."""
    raw_data = slot.get("data")
    data = raw_data if isinstance(raw_data, dict) else {}
    intent = data.get("intent")
    return bool(
        (
            context.get("recent_messages")
            and re.search(
                r"(?:刚才|之前|上次|上面).{0,12}(?:问|说|提)|(?:问|说|提).{0,12}(?:刚才|之前|上次|上面)|(?:那个|这个|它的|他的|她的|上述|刚才那)",
                message,
            )
            and not re.search(r"删除|修改|新增|保存|导入|发货|下单|开单|打印", message)
        )
        or intent == "knowledge_query"
        or (
            intent == "product_query"
            and data.get("query_status") == "succeeded"
            and data.get("result_count") == 0
            and context.get("chat_knowledge_evidence")
        )
        or (
            intent == "clarify"
            and (
                context.get("recent_messages")
                or context.get("chat_knowledge_evidence")
                or context.get("chat_memory_evidence")
            )
        )
    )
