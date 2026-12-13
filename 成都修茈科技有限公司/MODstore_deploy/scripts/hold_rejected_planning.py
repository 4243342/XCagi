"""Operator-only isolation of one expired, explicitly denied management request.

Run on the gateway host. This never settles tokens, deletes receipts, or retries a call.
The old hold remains payable and visible separately from today's active reservations.
"""

import argparse
import json
import re
import subprocess
from datetime import UTC, datetime

from sqlalchemy import select

from modstore_server import xiaoc_life_store as life
from modstore_server.db.llm_chat import LlmClientRequest
from modstore_server.llm_usage_readback import transport_identity
from modstore_server.strategic_portfolio import digest


def denial(request):
    if not re.fullmatch(r"strategy-discovery-[0-9a-f]{32}", request):
        raise ValueError("Invalid request")
    # Query only rejection facts. SpendLogs token estimates are not measured usage.
    sql = """
    BEGIN READ ONLY;
    SELECT json_build_object(
      'request',request_id, 'model',model_group, 'start',"startTime", 'end',"endTime",
      'denied', status='failure' AND spend=0 AND completion_tokens=0
        AND call_type='acompletion' AND litellm_call_id=request_id
        AND metadata::jsonb->>'litellm_call_id'=request_id
        AND metadata::jsonb->>'original_model_group'=model_group
        AND metadata::jsonb->'attempted_retries'='0'::jsonb
        AND metadata::jsonb->'attempted_fallbacks'='0'::jsonb
        AND metadata::jsonb->'billed_retry_attempt'='false'::jsonb
        AND metadata::jsonb#>>'{error_information,llm_provider}'='volcengine'
        AND metadata::jsonb#>>'{error_information,error_code}'='403'
        AND metadata::jsonb#>>'{error_information,error_message}' LIKE '%overdue balance%'
    ) FROM "LiteLLM_SpendLogs" WHERE request_id=:'rid' OR litellm_call_id=:'rid' LIMIT 2;
    ROLLBACK;
    """
    result = subprocess.run(
        [
            "docker",
            "exec",
            "-i",
            "-u",
            "postgres",
            "xcmax-para-litellm-db",
            "sh",
            "-c",
            'exec psql -XqAt -v ON_ERROR_STOP=1 -v rid="$1" -U "$POSTGRES_USER" -d "$POSTGRES_DB"',
            "read-denial",
            request,
        ],
        input=sql,
        text=True,
        capture_output=True,
        check=True,
        timeout=15,
    )
    (row,) = result.stdout.splitlines()
    return json.loads(row)


def _reservation_matches(details, rec):
    """The life cycle holds its full cap, the gateway reserves only its bounded call."""
    cap = details["reservation"]
    booked = rec["reserved_tokens"]
    if type(cap) is not int or type(booked) is not int or not 0 < booked <= cap:
        return False
    if "decision_budget" not in details:
        return booked == cap  # Historical cycles recorded no separate call bounds.
    budget = details["decision_budget"]
    admission = rec["admission"]
    return (
        isinstance(budget, dict)
        and details.get("model_receipts") == [rec]
        and type(budget.get("prompt_bound")) is int
        and budget["prompt_bound"] > 0
        and type(budget.get("output_limit")) is int
        and 0 < budget["output_limit"] == admission["max_output_tokens"] == rec["max_tokens"]
        and budget["prompt_bound"] + budget["output_limit"] == booked
        and cap == budget.get("total_limit") == admission["max_total_tokens"]
    )


def isolate(request, model, *, apply=False):
    original = denial(request)
    current = transport_identity("litellm")
    if (
        original.get("denied") is not True
        or original["request"] != request
        or not re.fullmatch(r"xcmax-[a-z0-9.-]+", model)
        or model == original["model"]
    ):
        raise ValueError("No unique provider rejection or no distinct replacement")

    def save(data, session):
        owner = data["owner_user_id"]
        if (
            data["level"] != 4
            or data["paused"]
            or data.get("stopped")
            or data.get("active_cycle")
            or data.get("isolated_planning_hold")
            or not data.get("unknown_usage")
            or not data["policy"].get("management_planning_unlimited")
            or not life._verified_management_grant(data, session)
            or not life._active_principal(session, owner)
            or life.parse_time(data["policy"]["authorization_expires_at"]) <= life.utcnow()
        ):
            raise ValueError("Requires the original live idle management grant")
        rows = session.scalars(
            select(LlmClientRequest)
            .where(
                LlmClientRequest.user_id == owner,
                LlmClientRequest.client_request_id.startswith("strategy-"),
                LlmClientRequest.state.in_(["unknown", "processing"]),
            )
            .with_for_update()
        ).all()
        records = {r.client_request_id: r for r in rows}
        if len(rows) != 2 or set(records) != {request, "strategy-planning-slot"}:
            raise ValueError("Ambiguous liabilities")
        row, slot = records[request], records["strategy-planning-slot"]
        rec = json.loads(row.done_json)
        admission = rec["admission"]
        grant = admission["management_grant"]
        binding = rec["transport_binding"]
        cycle = "cycle:" + grant["cycle_id"]
        event = session.get(life.XiaoCLifeEvent, cycle)
        details = json.loads(event.details_json)
        amount = details["reservation"]
        start = datetime.fromisoformat(original["start"]).replace(tzinfo=UTC)
        end = datetime.fromisoformat(original["end"]).replace(tzinfo=UTC)
        if not (
            row.state == slot.state == "unknown"
            and row.attempts == 1
            and row.request_sha256 == slot.request_sha256
            and row.done_json == slot.done_json
            and rec["status"] == "unknown"
            and rec["actual_tokens"] is None
            and rec["kind"] == "strategic_planning"
            and admission["budget_source"] == "xiaoc_management_planning_unlimited"
            and grant["grant_revision"] == data["management_planning_grant_revision"]
            and grant["policy_revision"] == details["policy_revision"] == data["revision"]
            and grant["owner_user_id"]
            == owner
            == details["owner_user_id"]
            == binding["owner_user_id"]
            == rec["owner_user_id"]
            and binding["request_id"] == request == rec["request_id"]
            and rec["transport_binding_sha256"] == digest(binding)
            and binding["provider"] == admission["provider"] == "litellm"
            and not binding["ledger_source_sha256"]
            and all(binding[k] == v for k, v in current.items())
            and binding["model"] == original["model"] == admission["model"]
            and life.parse_time(binding["started_at"])
            <= start
            <= end
            <= life.parse_time(binding["deadline"])
            < life.utcnow()
            and event.identity_id == life.IDENTITY_ID
            and event.kind == "enterprise"
            and event.model == "litellm/" + original["model"]
            and event.status == "unknown"
            and event.actual_tokens is None
            and details["steps"]
            == [{"kind": "model", "request_id": request, "owner_user_id": owner}]
            and details["reason"] == "model_usage_unknown"
            and details["learning_applied"] is False
            and details["outbound_attempted"] is True
            and details["to_phase"] == "settled"
            and type(amount) is int
            and 0 < amount == data["budget"]["reserved_tokens"]
            and _reservation_matches(details, rec)
            and data["budget"]["exploration_reserved_tokens"] == 0
        ):
            raise ValueError("Original cycle, rejection or reservation mismatch")
        if not apply:
            return "verified"
        # Retain both original records, including unknown usage and the complete hold.
        row.state = slot.state = "held_rejection"
        slot.client_request_id = "held-slot-" + request
        hold = dict(
            request_id=request,
            cycle=cycle,
            reserved_tokens=amount,
            owner_user_id=owner,
            grant_revision=grant["grant_revision"],
            replacement=model,
            denial=original,
        )
        data["isolated_planning_hold"] = hold
        data["budget"]["reserved_tokens"] -= amount
        data.update(
            unknown_usage=False, last_status="waiting", next_wake_at=life.utcnow().isoformat()
        )
        life._event(
            session,
            "held:" + cycle,
            kind="planning_hold",
            status="held_rejection",
            summary=f"上游因欠费拒绝规划。原 {amount} tokens 单独预留待核对，未结算、未重发。",
            evidence_refs=[cycle, request],
            actual_tokens=None,
            details=hold,
        )
        return "held_rejection"

    return life._mutate(save)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("request")
    parser.add_argument("model")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    print(isolate(args.request, args.model, apply=args.apply))
