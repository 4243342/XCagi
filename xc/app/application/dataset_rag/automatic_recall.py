"""Read-only dataset discovery for chat and original goal admission."""

from __future__ import annotations

import logging
import os
import re
from concurrent.futures import Future, ThreadPoolExecutor
from threading import BoundedSemaphore
from time import monotonic
from typing import Any, Callable

from app.application.dataset_rag.access_policy import (
    DATASET_READ_PERMISSION,
    _has_dataset_permission,
)
from app.application.dataset_rag.models import DatasetAccessContext
from app.application.tool_execution_deadline import (
    check_invocation_deadline,
    invocation_deadline,
    remaining_invocation_seconds,
)
from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)
DATASET_QUERY_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="chat-knowledge")
_QUERY_TIMEOUT_SECONDS = 4.0
AUTOMATIC_DATASET_LIMIT = 16
AUTOMATIC_QUERY_CHAR_LIMIT = 4000
_DATASET_QUERY_SLOTS = BoundedSemaphore(20)  # four running plus sixteen waiting


def bounded_recall_query(query: str) -> tuple[str, bool]:
    """Return bounded retrieval text and whether the original input was truncated."""
    if len(query) <= AUTOMATIC_QUERY_CHAR_LIMIT:
        return query, False
    return query[:AUTOMATIC_QUERY_CHAR_LIMIT], True


_KNOWLEDGE_QUERY = re.compile(
    r"(?:查(?:一下|下|询|看)?|搜索|找一下|告诉我|请问|有哪些|是什么|多少|谁是|介绍一下|说明一下|"
    r"怎么(?:办|用|做|使用|操作)|如何(?:使用|操作)|使用指南|操作手册|为什么|是否|有没有|能不能|可以吗|产品|客户|订单|账单|库存|"
    r"报价|合同|业务文档|知识库).{0,40}(?:[？?]|$|产品|客户|订单|账单|库存|报价|合同|文档|知识|"
    r"有哪些|是什么|多少|怎么|如何)|(?:[？?]|有哪些|是什么|多少|谁是|有没有)"
    r"|(?:知识库|知识网络|业务文档|操作手册|使用说明|使用指南|制度|政策|规范|流程).{0,40}(?:怎么|如何|什么|哪些|步骤|流程|使用|说明|查询|$)"
)
_WRITE_REQUEST = re.compile(
    r"(?:删除|修改|新增|保存|导入|入库|出库|发货|下单|开单|审批|执行|创建|清理|清空|清除|重置)"
)
_CONVERSATION_FOLLOWUP = re.compile(r"(?:刚才|之前|上次|上面|你记得|记不记得)")
# In a question about policy, “审批” in “审批流程” names the subject.
# Other verbs in the same request still suppress automatic retrieval.
_PROCEDURE_SUBJECT = re.compile(
    _WRITE_REQUEST.pattern + r"(?=的?(?:流程|政策|规范|制度|规则|步骤|条件|权限))"
)
_REQUESTS_INFORMATION = re.compile(
    r"是什么|有哪些|怎么|如何|为什么|哪些|什么|查询|查一下|查看|解释|介绍|说明"
)
_DIRECT_ACTION = re.compile(r"(?:帮我|替我|为我|请|立即|马上|直接)\s*" + _WRITE_REQUEST.pattern)


_REFERENCE_TOPIC = re.compile(
    r"知识|资料|文档|手册|指南|说明书|制度|政策|规范|流程|规则|报销"
    r"|\b(?:polic(?:y|ies)|procedures?|manuals?|documentation|knowledge base)\b", re.I,
)
_LOOKUP = re.compile(r"产品|客户|订单|账单|库存|报价|合同|查阅|检索|搜索|查找|查询|查一下|查下|找一下")
_LIVE_COUNT = re.compile(
    r"(?:当前|现在|实时|截至|截止|此刻).{0,120}?(?:总数|数量|多少|几[家个笔单]|客户数|订单数|交付数)"
)


def submit_dataset_query(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Future[Any]:
    """Keep cancelled work charged until its wrapper actually leaves the queue."""
    future: Future[Any] = Future()
    deadline = monotonic() + remaining_invocation_seconds(_QUERY_TIMEOUT_SECONDS)
    if monotonic() >= deadline:
        future.set_exception(TimeoutError("dataset query expired before execution"))
        return future
    if not _DATASET_QUERY_SLOTS.acquire(blocking=False):
        future.set_exception(TimeoutError("dataset query pool busy"))
        return future

    def run() -> None:
        try:
            if not future.set_running_or_notify_cancel():
                return
            if monotonic() >= deadline:
                future.set_exception(TimeoutError("dataset query expired before execution"))
                return
            # Executor boundary: future.result() must re-raise every worker failure.
            try:
                with invocation_deadline(deadline):
                    check_invocation_deadline()
                    result = fn(*args, **kwargs)
            except BaseException as exc:
                future.set_exception(exc)
                raise
            else:
                future.set_result(result)
        finally:
            _DATASET_QUERY_SLOTS.release()

    try:
        DATASET_QUERY_POOL.submit(run)
    except BaseException:
        _DATASET_QUERY_SLOTS.release()
        raise
    return future


def require_unchanged_recall_access(
    original: DatasetAccessContext, current: DatasetAccessContext | None
) -> DatasetAccessContext:
    """Waiting work may use only the same live host principal and grants."""
    if (
        current is None
        or current != original
        or current.source_authorization != original.source_authorization
    ):
        raise PermissionError("dataset recall authority changed while waiting")
    return current


def is_knowledge_question(message: str, *, for_goal: bool = False) -> bool:
    if not _KNOWLEDGE_QUERY.search(message) or _CONVERSATION_FOLLOWUP.search(message):
        return False
    # Explicit datasets are resolved by goal admission before this implicit recall.
    if for_goal and not _REFERENCE_TOPIC.search(message):
        if not _LOOKUP.search(message):
            return False
        if _LIVE_COUNT.search(message) and not re.search(r"文件|表格|报表|口径|定义|如何|怎么", message):
            return False
    if _REQUESTS_INFORMATION.search(message) and not _DIRECT_ACTION.search(message):
        message = _PROCEDURE_SUBJECT.sub("", message)
    return _WRITE_REQUEST.search(message) is None


def dataset_selection(context: dict[str, Any]) -> str:
    # These aliases select a source. Target/artefact ids describe a write.
    for key in ("knowledge_dataset_id", "dataset_id", "rag_dataset_id"):
        if value := str(context.get(key) or "").strip():
            return value
    return ""


def visible_dataset_ids(
    catalog: dict[str, Any] | None, *, limit: int | None = AUTOMATIC_DATASET_LIMIT
) -> list[str]:
    if not isinstance(catalog, dict):
        return []
    eligible = [
        key
        for key, info in catalog.items()
        if isinstance(info, dict)
        and (
            (info.get("document_count") or 0) > 0
            or (info.get("chunk_count") or 0) > 0
            or (info.get("qa_pair_count") or 0) > 0
        )
    ]
    preferred = os.environ.get("XCAGI_KNOWLEDGE_DEFAULT_DATASET", "").strip()
    return sorted(eligible, key=lambda key: (key != preferred, key))[:limit]


def _source_references(chunks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    # Dataset.query returns retrieval hits before answer synthesis; the source
    # position is already on each committed chunk. No model call is required.
    references = []
    for chunk in chunks:
        if not chunk.get("source") or not all(
            type(chunk.get(k)) is int for k in ("chunk_index", "char_start", "char_end")
        ):
            continue
        metadata = chunk.get("metadata") or {}
        if metadata.get("document_id"):
            identity = {
                "document_id": metadata["document_id"],
                "document_version": metadata.get("document_version"),
            }
        elif metadata.get("type") == "qa" and metadata.get("qa_id"):
            identity = {"qa_id": metadata["qa_id"]}
        else:
            continue
        references.append(
            {
                **identity,
                "source": chunk["source"],
                "chunk_index": chunk["chunk_index"],
                "char_range": [chunk["char_start"], chunk["char_end"]],
                "page": chunk.get("page"),
            }
        )
    return references


def goal_dataset_evidence(
    context: dict[str, Any],
    *,
    query: str,
    selected: str,
) -> list[dict[str, Any]]:
    """Resolve live scope, retrieve source positions, and freeze only confirmed hits."""
    # Directory discovery and query consume one original recall budget.
    # The existing repository lock observes this cooperative deadline even
    # before any work is submitted to the bounded query pool.
    with invocation_deadline(monotonic() + _QUERY_TIMEOUT_SECONDS):
        return _goal_dataset_evidence(context, query=query, selected=selected)


def _goal_dataset_evidence(
    context: dict[str, Any], *, query: str, selected: str
) -> list[dict[str, Any]]:
    from app.application.dataset_rag_app_service import get_dataset_rag_app_service
    from app.infrastructure.auth.agent_mod_scope import agent_dataset_access_context

    targets = [selected] if selected else []
    omitted_count = 0
    executed_query, query_truncated = (query, False) if selected else bounded_recall_query(query)
    owner, tenant, mod = "", "", ""
    try:
        access = agent_dataset_access_context(context)
        owner, tenant, mod = str(access.actor_id), str(access.tenant_id), access.mod_id
        if not selected and (
            not tenant or not _has_dataset_permission(access, DATASET_READ_PERMISSION)
        ):
            return []
        scope: dict[str, Any] = {"tenant_id": tenant, "access_context": access}
        service = get_dataset_rag_app_service()
        if not selected:
            check_invocation_deadline()
            catalog = service.status(include_documents=False, **scope)
            check_invocation_deadline()
            require_unchanged_recall_access(access, agent_dataset_access_context(context))
            check_invocation_deadline()
            if not catalog.get("success"):
                return [{"source": "dataset_catalog", "status": "unavailable"}]
            catalog_ids = visible_dataset_ids(catalog.get("datasets"), limit=None)
            targets = catalog_ids[:AUTOMATIC_DATASET_LIMIT]
            omitted_count = len(catalog_ids) - len(targets)
            if not targets:
                return []

        # A selected dataset can stall on the same storage or embedding work as
        # a catalog lookup. Both use one slot and recheck access after queuing.
        def query_datasets():
            current = require_unchanged_recall_access(
                access, agent_dataset_access_context(context)
            )
            revision = service.recall_revision()
            check_invocation_deadline()
            if selected:
                response = service.query(
                    dataset_id=selected, query=executed_query, top_k=5,
                    tenant_id=tenant, access_context=current,
                )
            else:
                response = service.multi_query(
                    dataset_ids=targets,
                    query=executed_query,
                    top_k=5,
                    tenant_id=tenant,
                    access_context=current,
                    **({"_gap_original_query": ""} if query_truncated else {}),
                )
            check_invocation_deadline()
            return response, revision

        check_invocation_deadline()
        future = submit_dataset_query(query_datasets)
        try:
            result, source_revision = future.result(
                timeout=remaining_invocation_seconds(_QUERY_TIMEOUT_SECONDS)
            )
        except TimeoutError:
            future.cancel()
            raise
        require_unchanged_recall_access(access, agent_dataset_access_context(context))
        if service.recall_revision() != source_revision:
            raise PermissionError("dataset evidence changed before publication")
        check_invocation_deadline()
    except RECOVERABLE_ERRORS:
        logger.warning("Xiaox original goal knowledge recall unavailable", exc_info=True)
        result = {}
    if not targets:
        return [{"source": "dataset_catalog", "status": "unavailable"}]
    failed = {item["dataset_id"] for item in result.get("failed_datasets") or []}
    evidence = []
    for dataset_id in targets:
        ok = result.get("success") is True and dataset_id not in failed
        chunks = [
            row
            for row in result.get("chunks") or []
            if ok and (selected or row.get("dataset_id") == dataset_id)
        ]
        evidence.append(
            {
                "source": "dataset_rag",
                "dataset_id": dataset_id,
                "owner_id": owner,
                "tenant_id": tenant,
                "mod_id": mod,
                "status": "completed" if (ok and not query_truncated) else "unavailable",
                "chunks": chunks,
                "citations": (result.get("citations") if selected and ok else None)
                or _source_references(chunks),
                **(
                    {
                        "query": executed_query,
                        "query_truncated": True,
                        "original_query_length": len(query),
                    }
                    if query_truncated
                    else {}
                ),
            }
        )
    if omitted_count and result.get("success") is True:
        evidence.append(
            {
                "source": "dataset_catalog",
                "status": "unavailable",
                "omitted_count": omitted_count,
            }
        )
    return evidence
