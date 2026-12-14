"""A malformed historical owner cannot suppress independent scheduled work."""

import json

import pytest

from app.application.employee_runtime import scheduler
from app.application.employee_runtime import scheduler_canonical as cron
from app.db.models.agent import AgentRunRecord, AgentTaskExecutionRecord
from tests.application.test_employee_cron_failure_notice import trusted_actor as trusted_actor
from tests.application.test_employee_cron_scoped_admission import enrolled
from tests.application.test_employee_runtime_scheduler import _reset_scheduler as _reset_scheduler
from tests.application.test_employee_runtime_scheduler import canonical_cron as canonical_cron
from tests.fixtures.task_admission import admission_sessions as admission_sessions


@pytest.mark.parametrize(
    "damage",
    [
        "occurrence",
        "missing_context",
        "context",
        "wrong_owner",
        "no_owner",
        "wrong_tenant",
        "wrong_record",
        "nested_registration",
    ],
)
def test_damaged_neighbor_preserves_due_owner(canonical_cron, monkeypatch, damage):
    case = canonical_cron
    neighbor = case.create_actor(tenant_id=99, role="admin")
    job = scheduler._jobs["daily-orchestrator"]
    receipt = cron.submit_occurrence(
        job,
        task=job.task,
        payload={},
        context=neighbor.context,
        scheduled_for=job.next_run_at,
        repository=case.repository,
        queue=case.queue,
    )
    prior = receipt["run_id"]
    job, _ = enrolled(case, monkeypatch)
    if damage == "nested_registration":
        cron.set_registration(job, neighbor.context, enabled=False, repository=case.repository)
    with case.repository.transaction() as db:
        row = db.get(AgentRunRecord, prior)
        data = json.loads(row.payload_json)
        metadata = data["metadata"]
        if damage == "occurrence":
            metadata["cron_occurrence"] = ["invalid"]
        elif damage == "missing_context":
            del metadata["runtime_context"]
        elif damage == "context":
            metadata["runtime_context"] = ["invalid"]
        elif damage == "wrong_owner":
            metadata["runtime_context"]["user_id"] = str(case.actor.user_id)
        elif damage == "wrong_tenant":
            metadata["runtime_context"]["tenant_id"] = "88"
        elif damage == "wrong_record":
            row.user_id = str(case.actor.user_id)
        elif damage == "no_owner":
            del metadata["runtime_context"]["user_id"]
        else:
            registration = cron._registration_record(db, job, neighbor.context)
            registration.preference_value = "[" * 12000 + "]" * 12000
        encoded = row.payload_json = json.dumps(data)
    expected = str(case.actor.user_id)
    contexts = cron.registered_contexts(job, case.repository)
    assert [str(item.get("user_id")) for item in contexts] == [expected]
    batch = cron.discover_due_candidates([job.job_id, "other"], case.repository)
    selected = batch[job.job_id]
    assert cron.registered_contexts(job, case.repository, selected) == contexts
    tick = scheduler.run_employee_cron_job(
        job.job_id, source="cron", _discovery_candidates=selected
    )
    assert tick["admitted"] and tick["registered_scopes"] == 1
    with case.repository.transaction(read_only=True) as db:
        assert db.get(AgentRunRecord, prior).payload_json == encoded
        assert db.query(AgentRunRecord).count() == 2
        other = db.query(AgentRunRecord).filter(AgentRunRecord.run_id != prior).one()
        assert other.user_id == expected
        assert db.get(AgentTaskExecutionRecord, other.run_id).execution_count == 0
        if damage == "nested_registration":
            registration = cron._registration_record(db, job, neighbor.context)
            assert registration.preference_value == "[" * 12000 + "]" * 12000
