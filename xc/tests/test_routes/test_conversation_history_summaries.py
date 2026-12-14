"""Authorized, paginated history reads index the original events once per eligible run."""

import json

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.application.agent_orchestrator.run_events import RunEvent
from app.application.agent_orchestrator.run_models import AgentRun
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.db.models.ai import AIConversation, AIConversationSession
from app.fastapi_routes.domains.conversation.history_routes import router
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor


def test_authorized_pages_preserve_bound_runs_turns_and_event_order(trusted_actor, monkeypatch):
    owner, other = trusted_actor(), trusted_actor(tenant_id=18)
    sid = "shared-history"
    repo = SQLAlchemyAgentRunRepository(session_factory=owner.factory)
    runtime = {
        "tenant_id": str(owner.tenant_id),
        "mod_id": "",
        "session_id": sid,
        "_conversation_revision": 1,
    }
    run = AgentRun(
        user_id=str(owner.user_id),
        message="original",
        metadata={"runtime_type": "xiaox", "runtime_context": runtime},
    )
    foreign = AgentRun(
        user_id=str(other.user_id),
        message="other",
        metadata={"runtime_type": "xiaox", "runtime_context": runtime},
    )

    def add(ledger, turn, note, *, cid=sid, protocol="xiaox.lifecycle.v1"):
        ledger.events.append(
            RunEvent(
                ledger.run_id,
                "runtime.xiaox.turn.completed",
                data={
                    "protocol": protocol,
                    "harness": {"turn_id": turn, "conversation_id": cid},
                    "stage_summary": note,
                },
            )
        )

    add(run, "a", "first")
    add(run, "a", "second")
    add(run, "b", "other turn")
    add(run, "a", "other session", cid="unrelated")
    add(run, "a", "untrusted protocol", protocol="unknown")
    add(run, "a", "")
    add(run, "a", 25)
    add(foreign, "a", "foreign run")
    repo.save(run)
    repo.save(foreign)
    with owner.factory.begin() as db:
        db.add(
            AIConversationSession(
                session_id=sid,
                public_session_id=sid,
                scope_tenant_id=str(owner.tenant_id),
                scope_mod_id="",
                user_id=owner.user_id,
                revision=1,
            )
        )
        db.flush()
        for ledger, turn in [(run, "a"), (run, "b"), (run, "a"), (run, "missing"), (foreign, "a")]:
            binding = {"run_id": ledger.run_id, "turn_id": turn}
            metadata = {
                "business_harness": {**binding, "recall_bound": True, "conversation_id": sid},
                "summary": {**binding, "action": "runtime_reply", "status": "observed"},
            }
            db.add(
                AIConversation(
                    session_id=sid,
                    user_id=str(owner.user_id),
                    role="assistant",
                    content=turn,
                    conversation_metadata=json.dumps(metadata),
                )
            )

    scanned = []

    class Counted(list):
        def __iter__(self):
            scanned.append(1)
            return super().__iter__()

    original_get = repo.get

    def get(run_id):
        ledger = original_get(run_id)
        if ledger:
            ledger.events = Counted(ledger.events)
        return ledger

    monkeypatch.setattr(repo, "get", get)
    monkeypatch.setattr(
        "app.application.agent_orchestrator.run_repository.get_agent_run_repository", lambda: repo
    )
    app = FastAPI()
    app.include_router(router)

    def notes(page):
        return [
            json.loads(row["metadata"]).get("ui", {}).get("thinkingSteps")
            for row in page["messages"]
        ]

    with TestClient(app) as api:
        url = f"/conversations/{sid}"
        page = api.get(url, params={"limit": 3}, headers=owner.headers).json()
        assert notes(page) == ["first\nsecond", None, None], page
        assert len(scanned) == 1
        older = api.get(
            url, params={"limit": 3, "before_id": page["next_before_id"]}, headers=owner.headers
        ).json()
        assert notes(older) == ["first\nsecond", "other turn"]
        assert len(scanned) == 2
        assert notes(api.get(url, headers=other.headers).json()) == []
        assert len(scanned) == 2
