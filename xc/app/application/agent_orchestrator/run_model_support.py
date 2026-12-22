"""Primitive value helpers shared by persisted agent-run models."""

from __future__ import annotations

import copy
import uuid
from itertools import chain
from typing import TYPE_CHECKING, Any, Literal, cast, get_args

from app.utils.scalars import coerce_float as coerce_float
from app.utils.scalars import coerce_int as coerce_int
from app.utils.time import utc_now_iso as utc_now_iso

if TYPE_CHECKING:
    from app.application.agent_orchestrator.run_models import AgentRun, LLMCall

CallStatus = Literal[
    "pending", "running", "completed", "failed", "unknown", "cancelled", "waiting_user", "blocked"
]
CALL_STATUSES = frozenset(get_args(CallStatus))


def normalize_call_status(value: Any, *, default: str = "unknown") -> CallStatus:
    """Unknown or future receipt states must never deserialize as success."""
    status = default if value is None else str(value).strip().lower()
    return cast("CallStatus", status if status in CALL_STATUSES else "unknown")


def _readable_plan(plan: Any, *, required: bool) -> bool:
    """Check persisted node identities before indexing the graph or reading its dependencies."""
    if not isinstance(plan, dict) or not isinstance(plan.get("metadata", {}), dict):
        return False
    nodes = plan.get("nodes", [])
    if not isinstance(nodes, list) or (required and not nodes):
        return False
    seen: set[str] = set()
    for node in nodes:
        if not isinstance(node, dict):
            return False
        key = node.get("node_id")
        dependencies = node.get("depends_on", [])
        if (
            not isinstance(key, str)
            or not key.strip()
            or key in seen
            or not isinstance(node.get("params", {}), dict)
            or not isinstance(dependencies, list)
            or not all(isinstance(dep, str) and dep.strip() for dep in dependencies)
        ):
            return False
        seen.add(key)
    return True


def readable_plan_history(run: AgentRun, *, require_plan: bool = False) -> bool:
    """Legacy runs may lack a plan. Never coerce an unreadable graph into an empty plan."""
    revision = run.metadata.get("plan_revision", {})
    if not isinstance(revision, dict) or not _readable_plan(
        run.metadata.get("plan", {}), required=require_plan
    ):
        return False
    history = revision.get("history", [])
    version = revision.get("version", 0)
    if not isinstance(history, list) or type(version) is not int or version < 0:
        return False
    if require_plan and version != len(history):
        return False
    for index, entry in enumerate(history):
        if not isinstance(entry, dict) or not _readable_plan(
            entry.get("plan", {}), required=require_plan
        ):
            return False
        if require_plan and (
            type(entry.get("base_version")) is not int
            or entry["base_version"] != index
            or type(entry.get("version")) is not int
            or entry["version"] != index + 1
        ):
            return False
    ids = revision.get("superseded_step_ids", [])
    return isinstance(ids, list) and all(isinstance(key, str) and key.strip() for key in ids)


def read_result_history(
    run: AgentRun, *, require_plan: bool = False
) -> tuple[set[str], dict[str, Any]] | None:
    """A missing legacy revision excludes nothing. Damaged evidence is inconclusive."""
    if not readable_plan_history(run, require_plan=require_plan):
        return None
    ids = run.metadata.get("plan_revision", {}).get("superseded_step_ids", [])

    runtime = run.metadata.get("xiaox_runtime", {})
    if not isinstance(runtime, dict):
        return None
    calls = runtime.get("calls", {})
    if not isinstance(calls, dict):
        return None
    result = run.final_output.get("xiaox_result", {})
    if not isinstance(result, dict):
        return None
    rows = result.get("business_receipts", [])
    if not isinstance(rows, list):
        return None
    for call in chain(calls.values(), rows):
        if not isinstance(call, dict):
            return None
        receipt = call.get("receipt")
        if receipt is None:
            continue
        if not isinstance(receipt, dict):
            return None
        dimensions = receipt.get("state_dimensions", {})
        if not isinstance(dimensions, dict) or not isinstance(
            dimensions.get("approval_status", ""), str
        ):
            return None
        manifest = receipt.get("result_manifest")
        if manifest is None:
            continue
        if not isinstance(manifest, dict):
            return None
        sources = manifest.get("sources", [])
        if not isinstance(sources, list) or not all(isinstance(row, dict) for row in sources):
            return None
    return set(ids), calls


def recorded_llm_usage(call: LLMCall) -> dict[str, Any] | None:
    ledger = call.metadata.get("usage_ledger")
    if (
        isinstance(ledger, dict)
        and ledger.get("status") == "recorded"
        and ledger.get("usage_id")
        and ledger.get("usage_key")
    ):
        return ledger
    return None


def refresh_llm_totals(run: AgentRun) -> None:
    """Rebuild existing accounting projections from the retained call evidence."""
    run.metadata["llm_call_count"] = len(run.llm_calls)
    for field, total in (
        ("prompt_tokens", "llm_prompt_tokens_total"),
        ("completion_tokens", "llm_completion_tokens_total"),
        ("total_tokens", "llm_token_total"),
        ("cost_units", "llm_cost_units_total"),
    ):
        run.metadata[total] = sum(int(getattr(call, field) or 0) for call in run.llm_calls)
    run.metadata["ai_cost_units_total"] = int(run.metadata.get("cost_units_total") or 0) + int(
        run.metadata["llm_cost_units_total"]
    )
    if run.llm_calls:
        last = run.llm_calls[-1]
        run.metadata.update(llm_provider=last.provider or last.provider_id, llm_model=last.model)
    recorded = [
        (call, ledger) for call in run.llm_calls if (ledger := recorded_llm_usage(call)) is not None
    ]
    if recorded or any(
        key in run.metadata for key in ("model_usage_entry_count", "model_usage_cost_units_total")
    ):
        run.metadata["model_usage_entry_count"] = len(recorded)
        run.metadata["model_usage_cost_units_total"] = sum(
            int(ledger.get("cost_units", call.cost_units) or 0) for call, ledger in recorded
        )


def merge_llm_call(previous: LLMCall, incoming: LLMCall) -> LLMCall:
    """Reconcile one physical request without replacing settled execution/accounting."""
    if previous.call_id != incoming.call_id:
        raise ValueError("model receipt identity cannot change")
    for field in ("provider_id", "provider", "model"):
        before, after = getattr(previous, field), getattr(incoming, field)
        if before and after and before != after:
            raise ValueError("model receipt identity cannot change")
    for key in ("request_id", "request_group", "attempt", "route_identity", "usage_key", "source"):
        if (
            key in previous.metadata
            and key in incoming.metadata
            and previous.metadata[key] != incoming.metadata[key]
        ):
            raise ValueError("model receipt identity cannot change")
    old_usage, usage = previous.metadata.get("usage_ledger"), incoming.metadata.get("usage_ledger")
    if (
        isinstance(old_usage, dict)
        and old_usage.get("status") == "recorded"
        and isinstance(usage, dict)
        and usage.get("status") == "recorded"
        and (
            any(
                old_usage.get(key) and key in usage and old_usage[key] != usage[key]
                for key in ("usage_id", "usage_key")
            )
            or int(old_usage.get("cost_units", previous.cost_units) or 0)
            != int(usage.get("cost_units", incoming.cost_units) or 0)
        )
    ):
        raise ValueError("persisted model usage receipt cannot change")
    old_ledger, ledger = recorded_llm_usage(previous), recorded_llm_usage(incoming)
    terminal = {"completed", "failed", "cancelled"}
    if previous.status in terminal:
        if incoming.status not in terminal:
            return previous
        if any(
            getattr(previous, field) != getattr(incoming, field)
            for field in (
                "status",
                "prompt_tokens",
                "completion_tokens",
                "total_tokens",
                "cost_units",
                "error",
            )
        ):
            raise ValueError("terminal model call receipt cannot change")
        if old_ledger is None and ledger is not None:
            # Settlement may arrive after the completed observation was saved.
            # Retain the first observation and accept only its accounting fields.
            merged = copy.deepcopy(previous)
            merged.billing_status, merged.billing_source = (
                incoming.billing_status,
                incoming.billing_source,
            )
            merged.metadata["usage_ledger"] = copy.deepcopy(ledger)
            if "wallet_debit" in incoming.metadata:
                merged.metadata["wallet_debit"] = copy.deepcopy(incoming.metadata["wallet_debit"])
            return merged
        return previous
    if (previous.status == "unknown" and incoming.status not in terminal) or (
        previous.status == "running" and incoming.status == "pending"
    ):
        return previous
    merged = copy.deepcopy(incoming)
    merged.created_at = previous.created_at
    for field in ("provider_id", "provider", "model"):
        if not getattr(merged, field):
            setattr(merged, field, getattr(previous, field))
    merged.metadata = {**copy.deepcopy(previous.metadata), **copy.deepcopy(incoming.metadata)}
    return merged


def preserve_model_requests(run: AgentRun, previous: AgentRun, *, compare_and_swap: bool) -> None:
    """Keep gateway request evidence; only the original snapshot CAS may settle it."""
    old = previous.metadata.get("xiaox_runtime")
    if not isinstance(old, dict) or not old.get("model_requests"):
        return
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

    if "xiaox_runtime" not in run.metadata:
        run.metadata["xiaox_runtime"] = copy.deepcopy(old)
    new = run.metadata["xiaox_runtime"]
    if not isinstance(new, dict):
        raise ValueError("model request receipt container cannot change")
    before, incoming = old["model_requests"], new.get("model_requests", {})
    if not isinstance(before, dict) or not isinstance(incoming, dict):
        raise ValueError("model request receipts must retain their identities")
    if any(not isinstance(row, dict) for rows in (before, incoming) for row in rows.values()):
        raise ValueError("model request receipts must be objects")
    terminal = {"completed", "failed", "cancelled"}

    def held(rows):
        return sum(
            max(0, int(row.get("reserved_units") or 0))
            for row in rows.values()
            if row.get("state") not in terminal
        )

    # An ordinary stale save carries an older aggregate, while the model
    # evidence may already have been restored to the latest durable snapshot.
    budget, requests = (run, incoming) if compare_and_swap else (previous, before)
    other_holds = max(0, int(budget.metadata.get("reserved_cost_units") or 0) - held(requests))
    merged = copy.deepcopy(incoming)
    for request_id, original in before.items():
        candidate = incoming.get(request_id)
        if candidate is None:
            merged[request_id] = copy.deepcopy(original)
            continue
        frozen_context = ("_context_window", "_context_compact_at", "_context_input_kind")
        if any(key in candidate and key not in original for key in frozen_context):
            raise ValueError("historical context capacity cannot be backfilled")
        if (
            "_context_input_receipt" in candidate
            and "_context_input_receipt" not in original
            and original.get("state") in terminal
        ):
            raise ValueError("historical context usage cannot be backfilled")
        for key in (
            *frozen_context,
            "_context_input_receipt",
            "model",
            "provider_id",
            "expected_response_model",
            "gateway_kind",
            "request_group",
            "attempt",
            "started_at",
            "trace_id",
            "route_identity",
            "receipt_scope",
            "receipt_endpoint",
            "purpose",
            "reserved_units",
            "verification_job_id",
            "verification_input_digest",
            "verification_version",
            "inventory_job_id",
            "inventory_input_digest",
            "inventory_phase",
            "inventory_version",
            "inventory_request_digest",
            "inventory_wire_digest",
            "usage_key",
        ):
            if key in original and key in candidate and original[key] != candidate[key]:
                raise ValueError("model request receipt identity cannot change")
        if (
            not compare_and_swap
            or (original.get("state") in terminal and candidate.get("state") not in terminal)
            or (original.get("state") == "unknown" and candidate.get("state") == "reserved")
        ):
            merged[request_id] = copy.deepcopy(original)
            continue
        if original.get("state") in terminal and any(
            key in original and key in candidate and original[key] != candidate[key]
            for key in (
                "state",
                "usage",
                "cost_units",
                "finished_at",
                "verification_response_digest",
                "inventory_response_digest",
            )
        ):
            raise ValueError("terminal model request receipt cannot change")
        if original.get("state") in terminal:
            for key in (
                "observed_model",
                "provider_response_id",
                "provider_response_digest",
                "model_identity_verified",
                "gateway_attempts_verified",
            ):
                value = original.get(key)
                if (
                    value not in (None, "")
                    and key in candidate
                    and (
                        candidate[key] != value
                        or (type(value) is bool and candidate[key] is not value)
                    )
                ):
                    raise ValueError("terminal model request receipt identity cannot change")
            if any(
                field in original
                and field in candidate
                and canonical_digest(original[field]) != canonical_digest(candidate[field])
                for field in (
                    "verification_response",
                    "inventory_response",
                    "reconciled_response",
                    "reconciled_rejection",
                )
            ):
                raise ValueError("terminal model request receipt response cannot change")
        merged[request_id] = {**copy.deepcopy(original), **copy.deepcopy(candidate)}
        for prefix in ("verification", "inventory"):
            row = merged[request_id]
            body, digest = f"{prefix}_response", f"{prefix}_response_digest"
            if body in row and digest in row and canonical_digest(row[body]) != row[digest]:
                raise ValueError("model request receipt response does not match its digest")
    new["model_requests"] = merged
    required = bool((new if compare_and_swap else old).get("model_reconciliation_required"))
    required = required or any(
        row.get("state") not in terminal | {"reserved"} for row in merged.values()
    )
    if required or "model_reconciliation_required" in old or "model_reconciliation_required" in new:
        new["model_reconciliation_required"] = required
    run.metadata["reserved_cost_units"] = other_holds + held(merged)


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex}"
