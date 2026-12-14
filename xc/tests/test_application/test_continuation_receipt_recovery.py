"""A continuation may only consume readable evidence from its original task."""

import pytest

from app.application.agent_orchestrator.approval_grant import ApprovalGrantError
from app.application.agent_orchestrator.resume_transaction import (
    resume_and_enqueue,
    retry_and_enqueue,
)
from app.application.agent_orchestrator.verification_recovery import recover_stopped_verification
from app.db.models.task_lifecycle import TaskLifecycleRecord
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_native_task_recovery import _repositories, _run
from tests.test_application.test_native_task_recovery_readback import (
    pending_read_checkpoint as pending_read_checkpoint,
)
from tests.test_application.verification_observer_fixtures import pending_receipt as pending_receipt

DAMAGED = [
    pytest.param('{"effects":["unsettled"],"effects":[]}', id="duplicate"),
    pytest.param('{"effects":{}}', id="shape"),
    pytest.param('{"effects":[{}]}', id="entry"),
    pytest.param('{"history":[{"code":"\\ud800"}]}', id="unicode"),
]


@pytest.mark.parametrize("payload", DAMAGED)
@pytest.mark.parametrize("operation", ["resume", "retry"])
def test_damaged_receipt_cannot_requeue_explicit_continuation(trusted_actor, operation, payload):
    actor = trusted_actor(role="admin")
    runs, queue = _repositories(actor)
    retry = operation == "retry"
    run = _run(actor, status="failed" if retry else "paused", completed_write=retry)
    runs.save(run)
    queue.enqueue(run)
    if retry:
        queue.transition(run.run_id, "failed", error_code="tool_failed")
    key = ("agent", str(actor.tenant_id), run.run_id)
    with actor.factory.begin() as db:
        row = db.get(TaskLifecycleRecord, key)
        original = row.body_json
        row.body_json = payload
    before = runs.get(run.run_id).to_dict()
    execution = queue.get(run.run_id).to_dict()

    def continue_task():
        kwargs = {
            "run_id": run.run_id,
            "principal_id": str(actor.user_id),
            "runtime_context": actor.context,
            "authenticated_binding": actor.principal.mod_authorization,
        }
        return (
            retry_and_enqueue(runs, **kwargs)
            if retry
            else resume_and_enqueue(runs, queue, **kwargs)
        )

    with pytest.raises(ApprovalGrantError, match="核对"):
        continue_task()
    assert runs.get(run.run_id).to_dict() == before
    assert queue.get(run.run_id).to_dict() == execution
    assert runs.latest_task_control(run.run_id) is None
    with actor.factory.begin() as db:
        row = db.get(TaskLifecycleRecord, key)
        assert row.body_json == payload
        row.body_json = original
    assert continue_task().status == "queued"
    assert queue.claim("first", lease_seconds=60).run_id == run.run_id
    assert queue.claim("second", lease_seconds=60) is None


@pytest.mark.parametrize("payload", DAMAGED)
def test_observer_leaves_damaged_receipt_unclaimed_until_restored(pending_receipt, payload):
    state = pending_receipt
    run_id = state.run.run_id
    key = ("agent", str(state.actor.tenant_id), run_id)
    with state.actor.factory.begin() as db:
        row = db.get(TaskLifecycleRecord, key)
        original = row.body_json
        row.body_json = payload
    before = state.repo.get(run_id).to_dict()
    execution = state.queue.get(run_id).to_dict()
    assert recover_stopped_verification(run_id, repository=state.repo, now=1000) is None
    assert state.observed == []
    assert state.repo.get(run_id).to_dict() == before
    assert state.queue.get(run_id).to_dict() == execution
    with state.actor.factory.begin() as db:
        row = db.get(TaskLifecycleRecord, key)
        assert row.body_json == payload
        row.body_json = original
    assert (
        recover_stopped_verification(run_id, repository=state.repo, now=1001)["status"] == "queued"
    )
    assert len(state.observed) == 1


@pytest.mark.parametrize("payload", DAMAGED)
def test_restart_skips_damaged_checkpoint_without_blocking_peer(pending_read_checkpoint, payload):
    from datetime import UTC, datetime, timedelta

    from app.application.agent_orchestrator.run_models import AgentRun
    from app.application.agent_orchestrator.stale_run_reconciler import reconcile_stale_running_runs
    from app.db.models.agent import AgentRunRecord

    actor, run, repo, queue = pending_read_checkpoint
    peer = AgentRun(user_id="peer", message="independent", status="running")
    repo.save(peer)
    key = ("agent", str(actor.tenant_id), run.run_id)
    with actor.factory.begin() as db:
        db.get(AgentRunRecord, peer.run_id).updated_at = (
            datetime.now(UTC) - timedelta(seconds=300)
        ).isoformat()
        row = db.get(TaskLifecycleRecord, key)
        original = row.body_json
        row.body_json = payload
    before = repo.get(run.run_id).to_dict()
    execution = queue.get(run.run_id).to_dict()
    assert reconcile_stale_running_runs() == 1
    assert repo.get(peer.run_id).status == "failed"
    assert repo.get(run.run_id).to_dict() == before
    assert queue.get(run.run_id).to_dict() == execution
    with actor.factory.begin() as db:
        row = db.get(TaskLifecycleRecord, key)
        assert row.body_json == payload
        row.body_json = original
    assert reconcile_stale_running_runs() == 1
    assert reconcile_stale_running_runs() == 0
    assert queue.get(run.run_id).execution_count == 1
