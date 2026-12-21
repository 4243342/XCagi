"""Persist Codex lifecycle observations in the original run, without scheduling work."""

from __future__ import annotations

import copy
import json
import os
from typing import TYPE_CHECKING, Any, NoReturn

from app.application.agent_runtime.verification_budget import (
    fold_runtime_time as fold_runtime_time,
)
from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

if TYPE_CHECKING:
    from app.application.agent_orchestrator.run_models import AgentRun, RunEvent

PROTOCOL = "xiaox.lifecycle.v1"
METHODS = frozenset({"turn/started", "turn/completed", "item/started", "item/completed"})
_TERMINAL = frozenset({"completed", "failed", "interrupted", "declined"})
_MAX_EXECUTED_CALLS = 256
MAX_PARALLEL_READ_CEILING = 32


def host_parallel_read_limit() -> int:
    """Bound read concurrency by host configuration, never model input."""
    configured = os.environ.get("XCAGI_XIAOX_PARALLEL_READ_LIMIT")
    if configured is not None:
        try:
            return max(1, min(MAX_PARALLEL_READ_CEILING, int(configured)))
        except ValueError:
            return 1  # Invalid deployment configuration fails conservatively.
    affinity = getattr(os, "sched_getaffinity", None)
    try:
        cpus = len(affinity(0)) if affinity is not None else (os.cpu_count() or 1)
    except OSError:
        cpus = os.cpu_count() or 1
    return max(1, min(8, cpus))

# Terminal children no longer occupy a dispatch slot. Unknown outcomes retain
# the original fence until reconciliation.
_TERMINAL_CHILD_STATES = frozenset({"completed", "failed", "cancelled", "rejected", "blocked"})
_MAX_CALL_RECEIPT_IDENTITIES = 1024
_ATTEMPT_ADMITTED = "runtime.xiaox.attempt.admitted"
_HOST_EXIT = "runtime.xiaox.attempt.interrupted"
_RECOVERY_COMPACT = "runtime.xiaox.recovery_compaction.completed"
# Status-less SDK ThreadItem variants cannot invent tool-style successful completion.
_STATUSLESS_ITEMS = frozenset(
    {
        "agentMessage",
        "contextCompaction",
        "enteredReviewMode",
        "exitedReviewMode",
        "functionCallOutput",
        "hookPrompt",
        "imageView",
        "plan",
        "reasoning",
        "sleep",
        "subAgentActivity",
        "userMessage",
        "webSearch",
    }
)


def active_child_calls(metadata: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Deduplicate receipt aliases by the original durable business task."""
    return {
        call["child_task_id"]: call
        for call in (metadata.get("calls") or {}).values()
        if call.get("state") not in _TERMINAL_CHILD_STATES
    }


def parallel_read_capacity(metadata: dict[str, Any]) -> dict[str, int]:
    """Project the very same concurrency fence used by the SQL claim."""
    active = active_child_calls(metadata)
    calls = tuple((metadata.get("calls") or {}).values())
    # A receipt alias is not a separate slot, but a stale alias must never hide
    # a more restrictive observation of the same in-flight original child.
    active_aliases = [call for call in calls if call["child_task_id"] in active]
    limit = host_parallel_read_limit()
    remaining_calls = max(0, _MAX_EXECUTED_CALLS - len({call["child_task_id"] for call in calls}))
    model_calls = (metadata.get("model_requests") or {}).values()
    blocked = (
        metadata.get("active_phase") == "verification"
        or bool(metadata.get("waiting_input"))
        or bool(metadata.get("model_reconciliation_required"))
        or any(call.get("state") in {"reserved", "unknown"} for call in model_calls)
        or any((call.get("receipt") or {}).get("pending_approval") for call in calls)
        or any(
            call.get("parallel_read") is not True
            or call.get("read_only") is not True
            or call.get("state") not in {"claimed", "submitted"}
            or bool(call.get("receipt"))
            for call in active_aliases
        )
        or any(
            call.get("fingerprint") != active[call["child_task_id"]].get("fingerprint")
            for call in active_aliases
        )
    )
    return {
        "max_active_children": limit,
        "max_active_write_children": 1,
        "active_children": len(active),
        "available_parallel_read_slots": (
            0 if blocked else min(remaining_calls, max(0, limit - len(active)))
        ),
    }


def native_snapshot_item_terminal(item: dict[str, Any]) -> bool:
    """Use the same status contract for readback and live native observations."""
    if "status" not in item:
        return item.get("type") in _STATUSLESS_ITEMS
    status = item["status"]
    return isinstance(status, str) and status in _TERMINAL


class RuntimeEventUnchanged(Exception):
    """An existing observation needs no SQL write or repeated public notification."""


def _conflict(message: str) -> NoReturn:
    from app.infrastructure.xiaox.binding import XiaoxBindingError

    raise XiaoxBindingError("runtime_event_conflict", message)


def _identity(value: Any) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 256:
        _conflict("运行事件缺少有效的原生身份")
    return value


# SDK error messages and additionalDetails may contain private request data.
# Keep only known discriminants from the authenticated terminal event.
_NATIVE_ERRORS = {
    "contextWindowExceeded": "xiaox_context_limit",
    "sessionBudgetExceeded": "xiaox_session_budget",
    "usageLimitExceeded": "xiaox_usage_limit",
    "rateLimitExceeded": "xiaox_rate_limit",
    "serverOverloaded": "xiaox_overloaded",
    "modelNotFound": "xiaox_model_missing",
    "unauthorized": "xiaox_unauthorized",
    "badRequest": "xiaox_bad_request",
    "internalServerError": "xiaox_service_error",
}
_NATIVE_TRANSPORT_ERRORS = {
    "httpConnectionFailed": "xiaox_connection_failed",
    "responseStreamConnectionFailed": "xiaox_stream_connection",
    "responseStreamDisconnected": "xiaox_stream_lost",
    "responseTooManyFailedAttempts": "xiaox_attempt_limit",
}


def _native_error_facts(error: Any) -> dict[str, Any]:
    info = error.get("codexErrorInfo") if isinstance(error, dict) else None
    if isinstance(info, str) and info in _NATIVE_ERRORS:
        return {"native_error_kind": _NATIVE_ERRORS[info]}
    if not isinstance(info, dict) or len(info) != 1:
        return {}
    variant, details = next(iter(info.items()))
    if variant not in _NATIVE_TRANSPORT_ERRORS or not isinstance(details, dict):
        return {}
    fields: dict[str, Any] = {"native_error_kind": _NATIVE_TRANSPORT_ERRORS[variant]}
    status = details.get("httpStatusCode")
    if type(status) is int and 400 <= status <= 599:
        fields["native_http_status"] = status
    if fields.get("native_http_status") == 422:
        fields.update(_native_gateway_rejection(error.get("message")))
    return fields


def _native_gateway_rejection(message: Any) -> dict[str, Any]:
    """Extract the host's safe rejection code; provider prose is never persisted."""
    if not isinstance(message, str) or len(message) > 8192:
        return {}
    marker = '{"detail":'
    start = message.find(marker)
    if start < 0:
        return {}
    try:
        from app.infrastructure.llm.response_completion import strict_json_loads

        # The SDK may append transport text after the JSON envelope. Locate its
        # boundary, then parse that exact slice with duplicate-key rejection.
        envelope, end = json.JSONDecoder().raw_decode(message[start:])
        envelope = strict_json_loads(message[start : start + end])
    except (ValueError, UnicodeDecodeError, RecursionError):
        return {}
    detail = envelope.get("detail") if isinstance(envelope, dict) else None
    if isinstance(detail, dict) and detail.get("code") == "qualification_host_changed":
        return {"native_error_code": "qualification_host_changed"}
    if not isinstance(detail, dict) or detail.get("code") != "model_capability_unverified":
        return {}
    required = detail.get("required")
    capabilities = sorted(
        {
            item
            for item in (required if isinstance(required, list) else [])
            if isinstance(item, str) and item in {"schema", "tools", "vision", "context"}
        }
    )
    return {
        "native_error_code": "model_capability_unverified",
        **({"native_required_capabilities": capabilities} if capabilities else {}),
    }


def _event_fact(event: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    method = event.get("method")
    if method not in METHODS:
        _conflict("不支持的运行生命周期事件")
    thread, turn = _identity(event.get("thread_id")), _identity(event.get("turn_id"))
    payload = event.get("payload", {})
    if not isinstance(payload, dict):
        _conflict("运行事件内容无效")
    if payload.get("threadId", thread) != thread or payload.get("turnId", turn) != turn:
        _conflict("运行事件的内外身份不一致")
    item_event = method.startswith("item/")
    native = payload.get("item" if item_event else "turn", {})
    if not isinstance(native, dict):
        _conflict("运行事件的原生记录无效")
    native = copy.deepcopy(native)
    item_id = _identity(event.get("item_id") or native.get("id")) if item_event else ""
    if item_event and payload.get("itemId", item_id) != item_id:
        _conflict("运行事件的条目标识不一致")
    if native.get("id", item_id if item_event else turn) != (item_id if item_event else turn):
        _conflict("运行事件的原生记录身份不一致")
    kind = _identity(native.get("type")) if item_event else "turn"
    native_status = native.get("status")
    if "status" not in native and kind in _STATUSLESS_ITEMS:
        native_status = "inProgress" if method.endswith("/started") else "completed"
    if (
        not isinstance(native_status, str)
        or native_status not in {"inProgress", *_TERMINAL}
        or (method.endswith("/started") and native_status != "inProgress")
        or (method.endswith("/completed") and native_status not in _TERMINAL)
    ):
        _conflict("运行事件状态与生命周期不一致")
    if not item_event and native_status == "declined":
        _conflict("原生轮次状态无效")
    # Hash the complete original body; a second completion with changed text,
    # arguments or output conflicts even if status is unchanged. Private bodies stay unstored.
    native.update(id=item_id if item_event else turn, status=native_status)
    fact = {
        "protocol": PROTOCOL,
        "method": method,
        "thread_id": thread,
        "turn_id": turn,
        "item_id": item_id or None,
        "item_type": kind if item_event else None,
        "status": native_status,
        "receipt_digest": canonical_digest(native),
    }
    if method == "turn/completed" and native_status == "failed":
        fact.update(_native_error_facts(native.get("error")))
    if event.get("observation_source") == "native_snapshot":
        fact["observation_source"] = "native_snapshot"
    if kind == "mcpToolCall":
        fact.update(
            tool_id=str(native.get("server") or "")[:128],
            action=str(native.get("tool") or "")[:128],
        )
    return fact, native


def native_terminal_observed(metadata: dict[str, Any]) -> bool:
    prior = metadata.get("runtime_attempt") or {}
    turn = ((metadata.get("lifecycle") or {}).get("turns") or {}).get(prior.get("turn_id")) or {}
    return bool(prior) and turn.get("native_status") in _TERMINAL and all(
        turn.get(key) == prior.get(key) for key in ("generation", "host_attempt")
    )


def native_attempt_unsettled(metadata: dict[str, Any]) -> bool:
    """Host termination is not proof of native completion or safe replay."""
    if not metadata.get("runtime_attempt"):
        return False
    return not native_terminal_observed(metadata) or native_item_completion_missing(metadata)


def native_item_completion_missing(metadata: dict[str, Any]) -> bool:
    """Identify unfinished items on the authenticated completed native turn."""
    prior = metadata.get("runtime_attempt") or {}
    if not prior:
        return False
    turn = ((metadata.get("lifecycle") or {}).get("turns") or {}).get(
        prior.get("turn_id")
    ) or {}
    return (
        turn.get("native_status") == "completed"
        and all(turn.get(key) == prior.get(key) for key in ("generation", "host_attempt"))
        and any(item.get("native_status") not in _TERMINAL for item in (turn.get("items") or {}).values())
    )


def _reduce_host_exit(metadata: dict[str, Any], fact: dict[str, Any]) -> None:
    """Close the local observation, preserving the original native evidence."""
    prior = metadata.get("runtime_attempt") or {}
    if not prior or any(fact.get(key) != prior.get(key) for key in ("generation", "host_attempt", "turn_id")):
        _conflict("宿主中断不属于原派发意图")
    if fact.get("thread_id") != metadata.get("thread_id") or not native_attempt_unsettled(metadata):
        _conflict("宿主中断不得替换原生终态或跨会话")
    if fact.get("reason") not in {"failed", "interrupted", "running", "completed", "cancelled", "paused"}:
        _conflict("宿主中断原因无效")
    if prior.get("host_exit") is not None:
        _conflict("宿主中断已经记录")
    prior["host_exit"] = fact["reason"]
    turn = ((metadata.get("lifecycle") or {}).get("turns") or {}).get(prior.get("turn_id"))
    if turn:
        if turn["state"] not in _TERMINAL:
            turn["state"] = "interrupted"
        for item in turn["items"].values():
            if item["state"] not in _TERMINAL:
                item["state"] = "interrupted"


def record_host_exit(run: Any, metadata: dict[str, Any], reason: str) -> None:
    prior = metadata.get("runtime_attempt") or {}
    if not native_attempt_unsettled(metadata) or prior.get("host_exit") is not None:
        return
    fact = {key: prior.get(key) for key in ("generation", "host_attempt", "turn_id")}
    fact.update(thread_id=metadata.get("thread_id"), reason=reason)
    _reduce_host_exit(metadata, fact)
    run.add_event(_HOST_EXIT, data=fact)


def require_settled_runtime_attempt(metadata: dict[str, Any]) -> None:
    """An unfinished native dispatch cannot be replayed from a later host start."""
    if native_attempt_unsettled(metadata):
        from app.infrastructure.xiaox.binding import XiaoxBindingError

        raise XiaoxBindingError(
            "runtime_event_reconciliation_required", "原 SDK 派发意图尚无确定终态，请核对原回执"
        )


def begin_runtime_attempt(
    run: Any, metadata: dict[str, Any], *, generation: int, host_attempt: int
) -> None:
    """Fence the host intent before the SDK can call back with a tool request."""
    _admit_runtime_attempt(metadata, generation=generation, host_attempt=host_attempt)
    run.add_event(
        _ATTEMPT_ADMITTED,
        data={"generation": generation, "host_attempt": host_attempt},
    )


def _admit_runtime_attempt(metadata: dict[str, Any], *, generation: int, host_attempt: int) -> None:
    """Share dispatch-intent admission with the original SQL history replay."""
    if (
        type(generation) is not int
        or generation < 1
        or metadata.get("generation") != generation
        or type(host_attempt) is not int
        or host_attempt < 1
    ):
        _conflict("宿主轮次意图与原运行授权不一致")
    prior = metadata.get("runtime_attempt") or {}
    if prior:
        require_settled_runtime_attempt(metadata)
        if prior.get("generation") == generation and host_attempt <= prior["host_attempt"]:
            _conflict("原宿主轮次已经派发，不能重复启动")
    metadata["runtime_attempt"] = {
        "generation": generation,
        "host_attempt": host_attempt,
        "turn_id": "",
    }


def call_origin(metadata: dict[str, Any], *, generation: int) -> dict[str, Any]:
    """Bind the host intent, which may precede observation of the native Turn ID."""
    attempt = metadata.get("runtime_attempt") or {}
    if attempt.get("generation") == generation and metadata.get("thread_id"):
        return {
            "thread_id": metadata["thread_id"],
            "turn_id": attempt.get("turn_id") or "",
            "host_attempt": attempt["host_attempt"],
        }
    turn_id = metadata.get("turn_id")
    turn = ((metadata.get("lifecycle") or {}).get("turns") or {}).get(turn_id) or {}
    if turn.get("generation") == generation and turn.get("state") == "running":
        return {
            "thread_id": turn["thread_id"],
            "turn_id": turn_id,
            "host_attempt": turn["host_attempt"],
        }
    return {}


def _advance_lifecycle(
    metadata: dict[str, Any], fact: dict[str, Any], *, generation: int, host_attempt: int
) -> dict[str, Any]:
    """One reducer serves live observation and the SQL append-only contract."""
    if type(generation) is not int or generation < 1 or metadata.get("generation") != generation:
        _conflict("原运行授权代次已变化")
    if metadata.get("thread_id") != fact["thread_id"]:
        _conflict("运行事件不属于原任务会话")
    if type(host_attempt) is not int or host_attempt < 1:
        _conflict("宿主补偿次数无效")
    attempt = metadata.get("runtime_attempt") or {}
    if attempt and (attempt.get("generation"), attempt.get("host_attempt")) != (
        generation,
        host_attempt,
    ):
        _conflict("运行事件与当前宿主派发意图不一致")
    if attempt.get("turn_id") not in (None, "", fact["turn_id"]):
        _conflict("同一宿主派发意图不能绑定另一个原生轮次")
    ledger = metadata.setdefault("lifecycle", {"version": 1, "sequence": 0, "turns": {}})
    if not isinstance(ledger, dict) or ledger.get("version") != 1:
        _conflict("原运行事件协议版本不受支持")
    turns = ledger["turns"]
    turn_id, item_id = fact["turn_id"], fact["item_id"]
    turn = turns.get(turn_id)
    if turn is None:
        active = turns.get(metadata.get("turn_id")) or {}
        if active.get("state") == "running" and active.get("generation") == generation:
            _conflict("原生轮次尚未结束，不能绑定另一轮次")
        turn = turns[turn_id] = {
            "thread_id": fact["thread_id"],
            "generation": generation,
            "host_attempt": host_attempt,
            "state": "unknown",
            "items": {},
            "seen": {},
        }
        metadata["turn_id"] = turn_id
    elif (turn["thread_id"], turn["generation"], turn["host_attempt"]) != (
        fact["thread_id"],
        generation,
        host_attempt,
    ):
        _conflict("原生轮次不能改变会话、授权代次或宿主补偿身份")
    target: dict[str, Any] = turn
    if item_id is not None:
        target = turn["items"].setdefault(
            item_id, {"type": fact["item_type"], "state": "unknown", "seen": {}}
        )
        if target["type"] != fact["item_type"]:
            _conflict("原生条目身份不能改变类型")
    phase = fact["method"].split("/")[1]
    prior_digest = target["seen"].get(phase)
    if prior_digest is not None:
        if prior_digest != fact["receipt_digest"]:
            # Repeated message-start snapshots can contain evolving draft text.
            # Start never proves delivery. Keep the first receipt and all identity
            # checks; conflicting terminal content or tool receipts still fail closed.
            if phase == "started" and fact["item_type"] == "agentMessage":
                raise RuntimeEventUnchanged
            _conflict("相同运行事件身份出现不同的原始回执")
        raise RuntimeEventUnchanged
    if phase == "started" and (target["state"] in _TERMINAL or turn["state"] in _TERMINAL):
        raise RuntimeEventUnchanged
    if attempt:
        attempt["turn_id"] = turn_id
        for call in metadata.get("calls", {}).values():
            if (call.get("generation"), call.get("host_attempt"), call.get("thread_id")) == (
                generation,
                host_attempt,
                fact["thread_id"],
            ) and not call.get("turn_id"):
                call["turn_id"] = turn_id
    previous = target["state"]
    target.update(
        state="running" if fact["status"] == "inProgress" else fact["status"],
        native_status=fact["status"],
    )
    target["seen"][phase] = fact["receipt_digest"]
    if item_id is None and fact["status"] in {"interrupted", "failed"}:
        # The native turn itself reported interruption. This is a derived item
        # state, not an invented item/completed event or successful receipt.
        for child in turn["items"].values():
            if child["state"] == "running":
                child["state"] = "interrupted"
    if item_id is not None and turn["state"] == "unknown":
        turn["state"] = "running"
    ledger["sequence"] += 1
    fact.update(
        sequence=ledger["sequence"],
        previous_status=previous,
        next_status=target["state"],
        generation=generation,
        host_attempt=host_attempt,
    )
    return target


def _stage_summary(fact: dict[str, Any], target: dict[str, Any]) -> str:
    """Summarize committed native observations, never private drafts or business success."""
    if fact["method"] != "turn/completed":
        return ""
    tools = [item for item in target.get("items", {}).values() if item["type"] == "mcpToolCall"]
    completed = sum(item.get("native_status") == "completed" for item in tools)
    status = {
        "completed": "已结束",
        "failed": "执行失败",
        "interrupted": "已中断",
    }[fact["status"]]
    return (
        f"阶段性总结：本轮模型{status}。截至本轮回执，已观察到 "
        f"{len(tools)} 项工具调用，其中 {completed} 项报告完成。"
        "工具报告不代表业务成功，最终结果仍须依据原任务回执核对。"
    )


def reduce_runtime_event(
    run: AgentRun, metadata: dict[str, Any], event: dict[str, Any], *, generation: int, host_attempt: int
) -> RunEvent:
    """Pure mutation retried only by the existing SQL run CAS boundary."""
    fact, native = _event_fact(event)
    target = _advance_lifecycle(metadata, fact, generation=generation, host_attempt=host_attempt)
    if fact["item_type"] == "mcpToolCall" and fact["method"] == "item/completed":
        arguments = native.get("arguments")
        if isinstance(arguments, dict):
            call_id = arguments.get("call_id")
            call = metadata.get("calls", {}).get(call_id) if isinstance(call_id, str) else None
            if (
                call is not None
                and (
                    call.get("thread_id"),
                    call.get("turn_id"),
                    call.get("generation"),
                    native.get("server"),
                    native.get("tool"),
                )
                == (fact["thread_id"], fact["turn_id"], generation, "xcmax", "execute_action")
                and call.get("fingerprint")
                == canonical_digest(
                    {
                        "tool_id": arguments.get("tool_id"),
                        "action": arguments.get("action"),
                        "params": arguments.get("params"),
                    }
                )
            ):
                # Correlation only: the native item never authorizes a call or changes business facts.
                target["call_id"] = call_id
                fact["call_id"] = call_id
                fact["child_run_id"] = call.get("child_run_id") or None
    if summary := _stage_summary(fact, target):
        # The summary and its source observation share one immutable SQL event.
        # A duplicate SDK notice or failed CAS cannot publish a second summary.
        fact["stage_summary"] = summary
    return run.add_event("runtime.xiaox." + fact["method"].replace("/", "."), data=fact)


def _validate_recovery_compaction(metadata: dict[str, Any], fact: dict[str, Any]) -> None:
    attempt = metadata.get("runtime_attempt") or {}
    if (
        _identity(fact.get("thread_id")) != metadata.get("thread_id")
        or _identity(fact.get("turn_id")) == attempt.get("turn_id")
        or not native_terminal_observed(metadata)
        or fact.get("generation") != metadata.get("generation")
        or any(fact.get(key) != attempt.get(key) for key in ("generation", "host_attempt"))
    ):
        _conflict("恢复压缩回执与已结束的原执行轮次不匹配")
    _identity(fact.get("item_id"))


def record_recovery_compaction(run: Any, metadata: dict[str, Any], receipt: dict[str, Any]) -> None:
    # SDK maintenance uses a distinct turn. It is evidence for the original
    # run, without admitting another execution attempt or advancing its tools.
    fact = {key: receipt.get(key) for key in ("thread_id", "turn_id", "item_id")}
    attempt = metadata.get("runtime_attempt") or {}
    fact.update(
        protocol=PROTOCOL,
        generation=attempt.get("generation"),
        host_attempt=attempt.get("host_attempt"),
    )
    _validate_recovery_compaction(metadata, fact)
    run.add_event(_RECOVERY_COMPACT, data=fact)


def preserve_lifecycle_evidence(run: Any, previous: Any, *, cas: bool) -> None:
    """Ordinary stale saves cannot manufacture or erase native lifecycle history."""
    previous_metadata = previous.metadata.get("xiaox_runtime") or {}
    prior = previous_metadata.get("lifecycle")
    current = (run.metadata.get("xiaox_runtime") or {}).get("lifecycle")

    def lifecycle_event(event: Any) -> bool:
        return event.data.get("protocol") == PROTOCOL or event.event_type in {
            _ATTEMPT_ADMITTED, _HOST_EXIT, _RECOVERY_COMPACT
        }

    persisted = {event.event_id: event for event in previous.events if lifecycle_event(event)}
    incoming = [event for event in run.events if lifecycle_event(event)]
    if not cas:
        run.events = [
            event
            for event in run.events
            if not lifecycle_event(event) or event.event_id in persisted
        ]
        if prior is None and current is not None:
            run.metadata["xiaox_runtime"].pop("lifecycle", None)
        return
    for event in incoming:
        old = persisted.get(event.event_id)
        if old is not None and event.to_dict() != old.to_dict():
            _conflict("已持久化的运行事件不能改写")
    metadata = run.metadata.get("xiaox_runtime") or {}
    expected = {key: copy.deepcopy(metadata.get(key)) for key in ("thread_id", "generation")}
    expected["runtime_attempt"] = copy.deepcopy(previous_metadata.get("runtime_attempt"))
    expected["turn_id"] = previous_metadata.get("turn_id")
    if prior is not None:
        expected["lifecycle"] = copy.deepcopy(prior)
    for event in incoming:
        if event.event_id in persisted:
            continue
        fact = copy.deepcopy(event.data)
        if event.run_id != run.run_id or fact.get("run_id") != run.run_id:
            _conflict("新增运行事件没有绑定原任务")
        if event.event_type == _RECOVERY_COMPACT:
            if fact.get("protocol") != PROTOCOL:
                _conflict("恢复压缩回执协议无效")
            _validate_recovery_compaction(expected, fact)
            continue
        if event.event_type == _HOST_EXIT:
            _reduce_host_exit(expected, fact)
            continue
        if event.event_type == _ATTEMPT_ADMITTED:
            _admit_runtime_attempt(
                expected, generation=fact.get("generation"), host_attempt=fact.get("host_attempt")
            )
            continue
        method = fact.get("method")
        if method not in METHODS or event.event_type != "runtime.xiaox." + method.replace("/", "."):
            _conflict("新增运行事件没有绑定原任务和原生生命周期")
        native = {"id": fact.get("item_id") or fact.get("turn_id"), "status": fact.get("status")}
        if method.startswith("item/"):
            native["type"] = fact.get("item_type")
        _event_fact({**fact, "payload": {"item" if method.startswith("item/") else "turn": native}})
        digest = fact.get("receipt_digest")
        if (
            not isinstance(digest, str)
            or len(digest) != 64
            or any(char not in "0123456789abcdef" for char in digest)
        ):
            _conflict("新增运行事件缺少原始回执摘要")
        try:
            target = _advance_lifecycle(
                expected,
                fact,
                generation=fact.get("generation"),
                host_attempt=fact.get("host_attempt"),
            )
        except RuntimeEventUnchanged:
            _conflict("重复原生事件不能再次推进持久版本")
        if any(
            fact.get(key) != event.data.get(key)
            for key in ("sequence", "previous_status", "next_status")
        ):
            _conflict("原生状态转换与原始事件不一致")
        # Older records/writers may lack a summary; never invent one on read.
        # New summaries must match the original lifecycle state in this transaction.
        if "stage_summary" in fact and (
            not _stage_summary(fact, target) or fact["stage_summary"] != _stage_summary(fact, target)
        ):
            _conflict("阶段性总结与原始运行事件不一致")
        if fact.get("call_id"):
            call = metadata.get("calls", {}).get(fact["call_id"]) or {}
            if (
                (fact.get("item_type"), fact.get("tool_id"), fact.get("action"), method)
                != ("mcpToolCall", "xcmax", "execute_action", "item/completed")
                or any(
                    call.get(key) != fact.get(key) for key in ("thread_id", "turn_id", "generation")
                )
                or (call.get("child_run_id") or None) != fact.get("child_run_id")
            ):
                _conflict("原生条目没有对应的原业务调用身份")
            target["call_id"] = fact["call_id"]
    if current != expected.get("lifecycle") or (
        current is not None and metadata.get("turn_id") != expected.get("turn_id")
    ):
        _conflict("运行生命周期必须由同事务的原始事件归约")
    if metadata.get("runtime_attempt") != expected.get("runtime_attempt"):
        _conflict("原 SDK 派发意图必须保留并由同事务的原始事件归约")


def publication_error_in_session(
    store: Any,
    db: Any,
    run: Any,
    metadata: dict[str, Any],
    *,
    generation: int | None = None,
    credential_current: bool | None = None,
) -> Any:
    """Fence success publication without denying evidence or shutdown writes."""
    from app.application.agent_orchestrator.task_models import mod_id_of_run, tenant_id_of_run
    from app.db.models.agent import AgentRunRecord, AgentTaskCommandRecord
    from app.db.models.user import Session as UserSession
    from app.db.models.user import User
    from app.infrastructure.auth.agent_mod_scope import (
        AgentModAuthorizationError,
        _bound_actor,
    )
    from app.infrastructure.xiaox.binding import XiaoxBindingError, _identity

    try:
        if generation is not None and metadata.get("generation") != generation:
            raise XiaoxBindingError("token_invalid", "原运行授权已被更新")
        current, seen = run, set()
        for _ in range(16):
            if current.run_id in seen:
                raise XiaoxBindingError("owner_changed", "任务父子关联形成循环")
            seen.add(current.run_id)
            command = (
                db.query(AgentTaskCommandRecord)
                .filter_by(run_id=current.run_id)
                .order_by(
                    AgentTaskCommandRecord.created_at.desc(),
                    AgentTaskCommandRecord.command_id.desc(),
                )
                .first()
            )
            if command is not None and command.status in {"requested", "applied"}:
                if command.action in {"cancel", "pause"}:
                    code = "cancelled" if command.action == "cancel" else "paused"
                    raise XiaoxBindingError(code, "任务已请求取消或暂停，原回执保留")
            if current.status in {"cancelled", "paused"}:
                raise XiaoxBindingError(current.status, "任务已取消或暂停，原回执保留")
            if (
                current.metadata.get("non_retryable")
                or (current.metadata.get("recovery") or {}).get("state")
                == "manual_reconciliation_required"
            ):
                raise XiaoxBindingError("reconciliation_required", "原业务效果尚需核对")
            parent_id = (current.metadata.get("runtime_context") or {}).get("parent_run_id")
            if not parent_id:
                break
            parent = (
                db.query(AgentRunRecord)
                .filter_by(run_id=parent_id)
                .populate_existing()
                .with_for_update(skip_locked=True)
                .one_or_none()
            )
            parent_run = store.repository._record_to_run(parent) if parent is not None else None
            if parent_run is None or (
                parent_run.user_id,
                tenant_id_of_run(parent_run),
                mod_id_of_run(parent_run),
            ) != (run.user_id, tenant_id_of_run(run), mod_id_of_run(run)):
                raise XiaoxBindingError("owner_changed", "原父任务归属或控制状态不可核验")
            if current.metadata.get("subtask_contract"):
                from app.application.agent_orchestrator.subtask_contracts import (
                    validate_subtask_binding,
                )
                from app.domain.task_lifecycle.subtask_contract import SubtaskContractError

                try:
                    validate_subtask_binding(current, parent_run)
                except SubtaskContractError as exc:
                    raise XiaoxBindingError(exc.code, str(exc)) from exc
            current = parent_run
        else:
            raise XiaoxBindingError("owner_changed", "任务父子关联层级超限")
        context = run.metadata.get("runtime_context") or {}
        if "_credential_authorization" in context and credential_current is not True:
            raise XiaoxBindingError("owner_changed", "原调用凭据已失效或无法核验，输出未发布")
        binding = context.get("_actor_authorization") or {}
        if type(binding.get("session_row_id")) is not int or not str(run.user_id).isdecimal():
            raise AgentModAuthorizationError("原账号会话绑定无效")
        user = (
            db.query(User)
            .filter_by(id=int(run.user_id))
            .populate_existing()
            .with_for_update(skip_locked=True)
            .one_or_none()
        )
        session = (
            db.query(UserSession)
            .filter_by(id=binding["session_row_id"])
            .populate_existing()
            .with_for_update(skip_locked=True)
            .one_or_none()
        )
        if user is None or session is None:
            raise AgentModAuthorizationError("原账号会话已失效或正在变更")
        actor = _bound_actor(context, session=db)
        if str(actor.id) != run.user_id or metadata.get("identity_digest") != _identity(run):
            raise AgentModAuthorizationError("原账号或业务范围已变化")
        store._validate_goal(run, metadata)
        conversation = context.get("conversation_id") or context.get("session_id")
        if conversation and not context.get("_mod_authorization"):
            from app.db.models.ai import AIConversationSession
            from app.domain.conversation.storage_scope import storage_tenant

            row = (
                db.query(AIConversationSession)
                .filter_by(
                    public_session_id=conversation,
                    scope_tenant_id=storage_tenant(actor.id, str(context.get("tenant_id") or "")),
                    scope_mod_id="",
                    user_id=actor.id,
                )
                .populate_existing()
                .with_for_update(skip_locked=True)
                .one_or_none()
            )
            if (
                row is None
                or row.user_id != actor.id
                or row.deleted_at is not None
                or type(context.get("_conversation_revision")) is not int
                or row.revision != context["_conversation_revision"]
            ):
                raise XiaoxBindingError("conversation_changed", "原会话已变更，输出未发布")
    except AgentModAuthorizationError:
        return XiaoxBindingError("owner_changed", "原账号授权已变更，输出未发布")
    except XiaoxBindingError as exc:
        return exc
    return None


def _child_reader(repository: Any, ids: list[str]):
    """One fresh read per observation boundary, including each CAS retry."""
    many = getattr(repository, "get_many", None)
    rows = many(ids) if len(ids) > 1 and callable(many) else None
    return rows.get if rows is not None else repository.get


def claim_call_in_store(
    store: Any,
    run_id: str,
    call_id: str,
    *,
    tool_id: str,
    action: str,
    params: dict[str, Any],
    read_only: bool,
    generation: int,
    cost_units: int = 0,
    isolated_artifact: bool = False,
    parallel_read: bool = False,
    goal_node_id: str = "",
    schema_digest: str | None = None,
) -> tuple[dict[str, Any], bool]:
    import copy

    from app.application.agent_orchestrator.run_models import utc_now_iso
    from app.application.tenant_workspace_prefs import workspace_execution_level
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
    from app.domain.task_lifecycle.budget import budget_exceeded_payload
    from app.domain.task_lifecycle.subtask_contract import schema_check_scope
    from app.infrastructure.xiaox.binding import XiaoxBindingError

    if not isinstance(call_id, str) or not call_id.strip() or len(call_id) > 160:
        raise XiaoxBindingError("invalid_call", "工具调用标识无效")
    if type(cost_units) is not int or cost_units < 0:
        raise XiaoxBindingError("invalid_cost", "工具计费契约无效")
    if type(parallel_read) is not bool or (
        parallel_read and (not read_only or isolated_artifact)
    ):
        raise XiaoxBindingError("invalid_arguments", "并行只允许宿主确认的低风险只读动作")
    if not isinstance(goal_node_id, str) or len(goal_node_id) > 80:
        raise XiaoxBindingError("hierarchy_node_required", "任务目标标识无效")
    fingerprint = canonical_digest({"tool_id": tool_id, "action": action, "params": params})
    # Business identity belongs to the server. A fresh model call id must not
    # create a second copy of the same effect within the same authorized turn.
    operation = canonical_digest([run_id, fingerprint, call_id if read_only else "effect"])
    # Task identity is a persistence protocol, not the display name.
    child_task_id = f"codex_{operation[:40]}"
    renamed_task_id = f"xiaox_{operation[:40]}"
    created = False

    @schema_check_scope()
    def claim(run: Any, metadata: dict[str, Any]) -> None:
        nonlocal created
        created = False
        operation_task_id, legacy_task_id = child_task_id, renamed_task_id
        repair_sources = []
        if metadata.get("active_phase") == "verification":
            raise XiaoxBindingError("verification_only", "独立核验阶段不能派发业务工具")
        if metadata.get("waiting_input"):
            raise XiaoxBindingError("waiting_user", "请先补充原任务所需信息")
        if not run.metadata.get("runtime_goal_contract"):
            raise XiaoxBindingError("goal_required", "原任务缺少持久目标合同")
        if not read_only and run.metadata.get("runtime_completion_mode") == "reply":
            raise XiaoxBindingError("goal_mismatch", "回复任务不能申请业务写入")
        calls = metadata.setdefault("calls", {})
        existing = calls.get(call_id)
        if existing is not None and existing["fingerprint"] != fingerprint:
            raise XiaoxBindingError("call_conflict", "同一调用标识不能改变操作内容")
        plan = run.metadata.get("runtime_hierarchy")
        node: dict[str, Any] = {}
        if (plan and not goal_node_id) or (goal_node_id and not plan):
            raise XiaoxBindingError("hierarchy_node_required", "动作必须绑定原计划的原子目标")
        if existing is not None and existing.get("goal_node_id", "") != goal_node_id:
            raise XiaoxBindingError("hierarchy_call_conflict", "原调用不能改绑另一任务目标")
        if plan:
            planned_capability = ((plan.get("nodes") or {}).get(goal_node_id) or {}).get(
                "capability"
            ) or {}
            if planned_capability.get("schema_digest") != schema_digest:
                raise XiaoxBindingError(
                    "hierarchy_capability_mismatch",
                    "动作契约与目标计划不一致，请读取原任务回执",
                )
        siblings = []
        if plan and existing is None:
            from app.domain.task_lifecycle.hierarchy import (
                HierarchyError,
                validate_hierarchy_call,
            )
            from app.infrastructure.xiaox.binding import XiaoxBinding
            from app.infrastructure.xiaox.receipts import read_call_receipt, receipt_groups

            issued = [row for row in calls.values() if row.get("goal_node_id") == goal_node_id]
            if issued:
                if any(row["fingerprint"] != fingerprint for row in issued):
                    raise XiaoxBindingError(
                        "hierarchy_call_conflict", "目标已有原业务调用，不能更换内容或重复执行"
                    )
                if len(calls) >= _MAX_CALL_RECEIPT_IDENTITIES:
                    raise XiaoxBindingError("call_limit", "原回执别名已达到上限")
                calls[call_id] = copy.deepcopy(issued[0])
                return
            groups = receipt_groups(calls)
            # Only independent reads may observe settled siblings together.
            dependencies = plan.get("execution_dependencies")
            if (
                read_only
                and not plan.get("replacements")
                and isinstance(dependencies, dict)
                and dependencies.get(goal_node_id) == []
                and all(
                    row.get("read_only") is True
                    and row.get("state") == "completed"
                    and row.get("goal_node_id")
                    and isinstance(row.get("child_run_id"), str)
                    and row["child_run_id"]
                    for row in calls.values()
                )
            ):
                siblings = [calls[ids[0]]["child_run_id"] for ids in groups.values()]
            read_child = _child_reader(store.repository, siblings)
            evidence = {}
            for ids in groups.values():
                row = calls[ids[0]]
                if row.get("goal_node_id"):
                    receipt = read_call_receipt(
                        store, XiaoxBinding(run), row, read_child=read_child
                    )
                    for identity in ids:
                        evidence[identity] = dict(
                            calls[identity], receipt=receipt, state=receipt["status"]
                        )
            try:
                node = validate_hierarchy_call(
                    plan,
                    evidence,
                    node_id=goal_node_id,
                    tool_id=tool_id,
                    action=action,
                    schema_digest=schema_digest,
                )
            except HierarchyError as exc:
                raise XiaoxBindingError(exc.code, str(exc)) from exc
            repair_sources = node.get("repair_sources", [])
            if repair_sources:
                if not read_only and any(
                    row["fingerprint"] == fingerprint
                    and row.get("goal_node_id") not in repair_sources
                    for row in calls.values()
                ):
                    raise XiaoxBindingError(
                        "hierarchy_call_conflict", "替代节点不能重放其他目标已登记的业务效果"
                    )
                # This explicit forward-repair attempt follows a proved
                # no-effect rejection. Keep its lineage and original failed
                # call, while retries of this new node share one identity.
                repair = canonical_digest(
                    [run_id, fingerprint, "repair", goal_node_id, repair_sources]
                )
                operation_task_id = legacy_task_id = f"codex_{repair[:40]}"
        matches = [
            c for c in calls.values() if c["child_task_id"] in (operation_task_id, legacy_task_id)
        ]
        if len({c["child_task_id"] for c in matches}) > 1 or any(
            c["fingerprint"] != fingerprint for c in matches
        ):
            raise XiaoxBindingError(
                "reconciliation_required", "同一业务操作存在冲突的历史子任务，禁止重放"
            )
        from app.domain.office_draft import DRAFT, OFFICE_ACTION

        draft = (tool_id, action) == OFFICE_ACTION and DRAFT in params
        if draft and (matches or existing):
            from app.infrastructure.xiaox.office_drafts import original_scope

            current_scope = original_scope(run)
            for row in matches or [existing]:
                if any(
                    (row.get("draft_scope") or {}).get(k) != v
                    for k, v in current_scope.items()
                ):
                    raise XiaoxBindingError("draft_scope_changed", "草稿原请求与本轮不同")
        if existing is not None:
            return
        if len(calls) >= _MAX_CALL_RECEIPT_IDENTITIES:
            raise XiaoxBindingError("call_limit", "原回执别名已达到上限")
        if matches:
            if any(row.get("goal_node_id", "") != goal_node_id for row in matches):
                raise XiaoxBindingError(
                    "hierarchy_call_conflict", "同一业务效果不能充当另一目标的新执行回执"
                )
            calls[call_id] = copy.deepcopy(matches[0])
            return
        from app.domain.employee.trigger_binding import event_repair_limits

        tokens, steps, _ = event_repair_limits(run.metadata.get("runtime_context") or {})
        if (tokens or steps) and tool_id in {"employee", "super_employee", "xcmax_workflow"}:
            raise XiaoxBindingError(
                "employee_patch_budget_scope", "专项修复不能委派至未纳入原预算的执行循环"
            )
        if len({row["child_task_id"] for row in calls.values()}) >= _MAX_EXECUTED_CALLS:
            raise XiaoxBindingError("call_limit", "任务工具调用已达到上限")
        from app.domain.task_lifecycle.execution_migration import (
            MigrationError,
            assert_dispatch_unfrozen,
        )

        try:
            assert_dispatch_unfrozen(run.metadata.get("runtime_migrations") or {}, goal_node_id)
        except MigrationError as exc:
            raise XiaoxBindingError(exc.code, str(exc)) from exc
        # Isolated file outputs retain write receipts and reservations, but
        # they do not spend the enterprise's business mutation allowance.
        # Owner memory is a write subject to the selected level, approval and
        # reservations, but does not require enterprise business entitlements.
        owner_memory = tool_id == "memory_v2" and action in {
            "propose_candidate", "confirm", "reject", "correct", "delete",
        }
        level = (
            workspace_execution_level(
                run.metadata.get("runtime_context") or {}, business_write=not owner_memory
            )
            if not read_only and not isolated_artifact
            else None
        )
        if level == 1:
            raise XiaoxBindingError("autonomy_level_denied", "当前为 L1，仅可对话和只读查询")
        if level == 2 and (
            tool_id in {"xcmax_workflow", "employee"}
            or any(
                not (item.get("read_only") or item.get("isolated_artifact"))
                for item in calls.values()
            )
        ):
            raise XiaoxBindingError("autonomy_level_denied", "L2 每项任务仅允许一次明确的业务操作")
        # Existing calls above only read their durable receipt. New work must
        # wait until the model that proposed it has a settled usage receipt.
        model_calls = (metadata.get("model_requests") or {}).values()
        if metadata.get("model_reconciliation_required") or any(
            item.get("state") == "unknown" for item in model_calls
        ):
            raise XiaoxBindingError(
                "reconciliation_required", "原模型计量结果尚待核对，未创建业务任务"
            )
        if any(item.get("state") == "reserved" for item in model_calls):
            raise XiaoxBindingError("call_in_progress", "原模型请求尚未结束，请先等待其计量回执")
        if any((c.get("receipt") or {}).get("pending_approval") for c in calls.values()):
            raise XiaoxBindingError("waiting_user", "请先处理原业务任务的审批")
        # Count original children rather than receipt aliases. Only freshly
        # claimed/submitted budget-bounded reads overlap. Writes, legacy calls,
        # pending/unknown receipts and duplicate inputs keep the existing fence.
        in_flight = active_child_calls(metadata)
        if in_flight and not (
            parallel_read
            and parallel_read_capacity(metadata)["available_parallel_read_slots"] > 0
            and all(
                c.get("fingerprint") != fingerprint
                for c in calls.values() if c["child_task_id"] in in_flight
            )
        ):
            raise XiaoxBindingError("call_in_progress", "原业务任务尚未结束，请先读取其回执")
        from app.application.agent_orchestrator.subtask_contracts import (
            recorded_budget_units,
            unaccounted_child_budget,
        )
        from app.application.agent_runtime.verification_budget import (
            parent_model_step_headroom,
            verification_reserve,
        )
        from app.domain.task_lifecycle.subtask_contract import SubtaskContractError

        _, verification_cost = verification_reserve(metadata)
        try:
            reserved = recorded_budget_units(run.metadata, "reserved_cost_units")
            # Cost may change during verification. Re-read at the budget fence.
            if siblings and set(siblings) != set(run.metadata.get("child_results") or {}):
                siblings = []
            child_commitments = unaccounted_child_budget(run, _child_reader(store.repository, siblings))
        except SubtaskContractError as exc:
            raise XiaoxBindingError(exc.code, str(exc)) from exc
        if budget_exceeded_payload(
            run,
            additional_cost_units=reserved + child_commitments + cost_units + verification_cost,
            scope="xiaox_child",
        ):
            raise XiaoxBindingError("budget_exceeded", "父任务剩余预算不足，未创建业务任务")
        budget = run.metadata.get("ai_cost_budget_units")
        if parallel_read and cost_units and budget is None:
            raise XiaoxBindingError(
                "budget_required", "有费用的并行查询需要原任务明确预算上限"
            )
        capacity = (
            None
            if budget is None
            else max(
                int(budget)
                - int(run.metadata.get("ai_cost_units_total") or 0)
                - reserved
                - child_commitments
                - verification_cost,
                0,
            )
        )
        if node.get("budget_units") is not None:
            if plan is None:
                raise XiaoxBindingError("hierarchy_node_required", "子目标预算缺少原目标计划")
            remaining = dict(node["budget_scope_limits"])
            original_calls = {row["child_task_id"]: row for row in calls.values()}
            plan_nodes = plan["nodes"]
            for row in original_calls.values():
                prior_node_id = row.get("goal_node_id")
                consumed = int(row.get("accounted_cost_units") or 0) + int(
                    row.get("reservation_units") or 0
                )
                scopes = [prior_node_id, *(row.get("repair_source_node_ids") or [])]
                charged = set()
                while scopes:
                    scope = scopes.pop()
                    if not scope or scope not in plan_nodes or scope in charged:
                        continue
                    charged.add(scope)
                    if scope in remaining:
                        remaining[scope] -= consumed
                    scopes.append(plan_nodes[scope]["parent_node_id"])
            node_budget = max(0, min(remaining.values()))
            if cost_units > node_budget:
                raise XiaoxBindingError("budget_exceeded", "子目标预算不足，未创建业务任务")
            capacity = min(capacity, node_budget) if capacity is not None else node_budget
        # The active child receives only the execution envelope. Independent
        # final review keeps its earmark in the same original task budget.
        # Each eligible catalog read receives only its declared cost envelope.
        # Paid reads require a finite parent budget and are reserved within
        # this same CAS claim; never allocate the entire balance to each child.
        # Other actions retain the exclusive remaining-budget reservation.
        if parallel_read:
            if capacity is not None and cost_units > capacity:
                raise XiaoxBindingError("budget_exceeded", "原任务剩余预算不足")
            capacity = cost_units
        elif capacity is not None:
            # 独占子任务等待审批期间仍占用预算上限；给父任务留出模型续跑余量，
            # 否则父模型读完子任务回执的下一步会被 402 拒绝，整轮直接失败。
            headroom = min(
                parent_model_step_headroom(run.metadata),
                max(0, capacity - cost_units),
            )
            capacity -= headroom
        reservation = cost_units if capacity is None else capacity
        run.metadata["reserved_cost_units"] = reserved + reservation
        from app.infrastructure.xiaox.lifecycle import call_origin

        publication = {}
        if draft:
            from app.infrastructure.xiaox.office_drafts import bind_draft_claim

            publication["draft_scope"] = bind_draft_claim(run, calls, params, store)
        calls[call_id] = {
            **publication,
            "fingerprint": fingerprint,
            "tool_id": tool_id,
            "action": action,
            "params": copy.deepcopy(params),
            "child_task_id": operation_task_id,
            "child_run_id": "",
            "state": "claimed",
            "receipt": {},
            "read_only": read_only,
            **({"parallel_read": True} if parallel_read else {}),
            **({"isolated_artifact": True} if isolated_artifact else {}),
            "created_at": utc_now_iso(),
            "generation": generation,
            **call_origin(metadata, generation=generation),
            "reservation_units": reservation,
            "reservation_state": "held",
            "accounted_cost_units": 0,
            "budget_units": capacity,
            **({"repair_source_node_ids": repair_sources} if repair_sources else {}),
            **(
                {
                    "goal_node_id": goal_node_id,
                    "hierarchy_plan_version": plan["version"],
                    "hierarchy_parent_node_id": node["parent_node_id"],
                    "narrowed_allowed_actions": node.get("allowed_actions"),
                    "context_keys": node.get("context_keys"),
                }
                if plan
                else {}
            ),
        }
        created = True

    binding = store.update(run_id, claim, generation=generation)
    return binding.metadata["calls"][call_id], created
