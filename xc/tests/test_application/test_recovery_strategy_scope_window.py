"""Recovery qualification keeps the recent window within the original Mod scope."""

from __future__ import annotations

import json

import pytest

from app.application.agent_orchestrator.recovery_learning import (
    _rows,
    effective_recovery_strategy,
)
from app.application.agent_orchestrator.run_models import AgentRun
from app.db.models.agent import AgentRunRecord
from tests.test_application.test_recovery_strategy_evaluation import (
    _events,
    _qualify,
    recovery_facts as recovery_facts,
)


def _insert_recovery_window_noise(factory, count, *, mod_id="other"):
    # Synthetic, non-evidence runs; no tools or business operations are invoked.
    with factory.begin() as db:
        for index in range(count):
            noise = AgentRun(
                user_id="9",
                message="unrelated work",
                metadata={"runtime_context": {"tenant_id": "7", "mod_id": mod_id}},
                updated_at="2099-01-01T00:00:00+00:00",
            )
            db.add(AgentRunRecord(
                run_id=noise.run_id,
                user_id=noise.user_id,
                status=noise.status,
                message=noise.message,
                payload_json=json.dumps(noise.to_dict()),
                created_at=noise.created_at,
                updated_at=noise.updated_at,
            ))


@pytest.mark.parametrize("context", [
    {"mod_id": "alpha"},
    {"active_mod_id": "alpha"},
    {"_mod_authorization": {"mod_id": "alpha"}, "mod_id": "other"},
    {},
])
def test_recovery_window_filters_original_scope_before_limit(recovery_facts, context):
    facts = recovery_facts
    expected = set()
    for index in range(3):
        run = AgentRun(user_id="9", message=f"evidence {index}")
        run.metadata["runtime_context"] = {"tenant_id": "7", **context}
        facts.repository.save(run)
        expected.add(run.run_id)
    _insert_recovery_window_noise(facts.factory, 501)
    fresh = facts.reopen()
    current = fresh.get(run.run_id)
    assert {row.run_id for row in _rows(fresh, current)} == expected


def test_other_mod_activity_cannot_withdraw_qualified_recovery_advice(recovery_facts):
    facts = recovery_facts
    _, target, advice = _qualify(facts, mod_id="alpha")
    source_id = advice["source_run_id"]
    _insert_recovery_window_noise(facts.factory, 501)
    for _ in range(2):
        after = effective_recovery_strategy(facts.reopen(), target)
        assert after["candidate_id"] == advice["candidate_id"]
        assert after["independent_sample_count"] == advice["independent_sample_count"]
        assert _events(facts.reopen(), source_id, "recovery.strategy_withdrawn") == []
