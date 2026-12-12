"""Original SQL verification job and signed review fixtures for checkpoint recovery."""

from __future__ import annotations

import copy
import time
from types import SimpleNamespace

import pytest

from app.application.agent_orchestrator.run_models import AgentRun
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_runtime import goal_verification_task as checkpoint
from app.application.agent_runtime.verification_budget import JOB_KEY
from app.domain.task_lifecycle.agent_runtime_contract import (
    GOAL_PROTOCOL,
    build_goal_contract,
    canonical_digest,
    goal_answers,
    goal_evidence_snapshot,
)
from app.infrastructure.xiaox.binding import XiaoxBindingStore
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_http_runtime import dynamic_chat_runtime as dynamic_chat_runtime
from tests.fixtures.xiaox_http_runtime import runtime_entry as runtime_entry


@pytest.fixture
def review_task(trusted_actor, request):
    actor = trusted_actor(role="admin")
    repository = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    scenario = request.param if isinstance(getattr(request, "param", None), dict) else {}
    run = AgentRun(
        str(actor.user_id),
        scenario.get("message", "解释库存的含义"),
        status="running",
        intent="xiaox.runtime",
    )
    run.metadata.update(runtime_type="xiaox", runtime_context=copy.deepcopy(actor.context))
    if getattr(request, "param", "") == "conversation":
        from app.application.task_conversation_store import task_conversation_store

        revision = task_conversation_store.prepare_revision(
            session_id="verification-conversation",
            user_id=actor.user_id,
        )
        run.metadata["runtime_context"].update(
            session_id="verification-conversation",
            conversation_id="verification-conversation",
            local_user_id=actor.user_id,
            _conversation_revision=revision,
        )
    contract = build_goal_contract(run)
    run.metadata.update(runtime_goal_contract=contract, runtime_goal_digest=contract["digest"])
    repository.save(run)
    store = XiaoxBindingStore(repository)
    grant = store.create(
        run.run_id,
        runtime_config={
            "provider_id": "fixture",
            "route_identity": "fixed",
            **(
                {"authorized_model_routes": ["fixed", "qualified-fallback"]}
                if getattr(request, "param", "") == "fallback"
                else {}
            ),
        },
    )
    from tests.fixtures.xiaox_goal_review import freeze_inventory

    store.update(
        run.run_id,
        lambda current, _metadata: freeze_inventory(
            current, scenario.get("requirements", [{"source": current.message, "kind": "reply"}])
        ),
    )
    store.update(
        run.run_id,
        lambda _run, metadata: metadata.update(
            active_seconds=0,
            active_started_at=time.time(),
            deadline_at=time.time() + 60,
        ),
    )
    output = "库存表示当前持有的货物数量。"
    job = checkpoint.begin_verification(
        store,
        run.run_id,
        generation=grant.binding.metadata["generation"],
        rows=[],
        output=output,
    )
    return SimpleNamespace(
        actor=actor,
        repository=repository,
        run_id=run.run_id,
        store=store,
        grant=grant,
        generation=grant.binding.metadata["generation"],
        output=output,
        job=job,
    )


def _review(state, *, status="verified", error_code=""):
    run = state.store.get(state.run_id).run
    contract = run.metadata["runtime_goal_contract"]
    snapshot = goal_evidence_snapshot(contract, [], state.output, goal_answers(run))
    body = {
        "protocol": GOAL_PROTOCOL,
        "verifier_version": checkpoint.VERIFIER_VERSION,
        "goal_digest": contract["digest"],
        "evidence_digest": snapshot["digest"],
        "response_digest": canonical_digest(state.output),
        "status": status,
        "accepted": status == "verified",
        "mode": "reply",
        "error_code": error_code,
        "attempts": [],
        "feedback": "Synthetic semantic verdict; host checks the original identities.",
        "review": {
            "goals": [
                {
                    "goal_id": contract["obligations"]["goals"][0]["goal_id"],
                    "source_id": "request",
                    "source": run.message,
                    "kind": "reply",
                    "status": "satisfied",
                    "evidence_ids": ["response"],
                    "reason": "The candidate explains the original term.",
                }
            ],
            "violations": [],
            "uncovered_sources": [],
            "feedback": "",
        }
        if status in {"verified", "needs_work"}
        else None,
    }
    return {**body, "report_digest": canonical_digest(body)}


def _finish(state, report=None, *, store=None):
    return checkpoint.finish_verification(
        store or state.store,
        state.run_id,
        job_id=state.job["job_id"],
        generation=state.generation,
        review=report or _review(state),
    )


def limit_review_window(monkeypatch):
    from app.application.agent_runtime import goal_verifier

    original = goal_verifier.verify_runtime_goal

    def limited(binding, config, **kwargs):
        # Keep the real gateway, inventory, verifier, and SQL settlement. Only
        # shrink the review window so normal admission remains possible.
        from dataclasses import replace

        return original(
            binding, replace(config, context_window=512, auto_compact_token_limit=None), **kwargs
        )

    monkeypatch.setattr(goal_verifier, "verify_runtime_goal", limited)


def assert_capacity_refusal(state, saved, result):
    assert not result["ok"] and not result["business_completed"]
    assert result["exit_status"] == "goal_verification_required"
    assert result.get("failure_kind") == "goal_verification_context_exhausted", result.get(
        "failure_kind"
    )
    assert saved.metadata[JOB_KEY]["error_code"] == "goal_verification_context_exhausted"
    assert saved.metadata[JOB_KEY]["state"] == "blocked"
    response = state.client.get(f"/api/agent/runs/{saved.run_id}/events")
    assert response.status_code == 200
    events = [
        event for event in response.json()["data"] if event["event_type"] == "runtime.goal.verified"
    ]
    assert events[-1]["run_id"] == saved.run_id
    data = events[-1]["data"]
    assert data["status"] == "unavailable"
    assert data.get("failure_kind") == "goal_verification_context_exhausted"
    assert not {"feedback", "failure_reason", "review", "output"}.intersection(data)
    assert all("failure_kind" not in event["data"] for event in events[:-1])
