"""Direct process-loss recovery must retain the original publication authority."""

from datetime import datetime

import pytest

from app.application.agent_runtime.verification_budget import JOB_KEY
from app.db.models.user import Session as UserSession
from app.infrastructure.xiaox.binding import XiaoxBindingError, XiaoxBindingStore
from app.infrastructure.xiaox.queued_runtime import recover_abandoned_goal_verification
from tests.test_application.test_goal_verification_recovery import (
    _forbid_execution,
    _restore_last_pre_crash_commit,
)
from tests.test_application.test_goal_verification_recovery import (
    dynamic_chat_runtime as dynamic_chat_runtime,
)
from tests.test_application.test_goal_verification_recovery import (
    pending_business_review as pending_business_review,
)
from tests.test_application.test_goal_verification_recovery import runtime_entry as runtime_entry
from tests.test_application.test_goal_verification_recovery import trusted_actor as trusted_actor


@pytest.mark.parametrize(
    "pending_business_review", ["direct_process_loss_after_verified"], indirect=True
)
@pytest.mark.parametrize("revoke", [False, True])
def test_direct_verified_recovery_rechecks_original_login(
    pending_business_review, monkeypatch, revoke
):
    state = pending_business_review
    _restore_last_pre_crash_commit(state)
    _forbid_execution(monkeypatch)
    assert state.crash_queue is None
    assert state.crash_run.metadata[JOB_KEY]["state"] == "verified"
    store = XiaoxBindingStore(state.repository)
    receipt_snapshot = store.receipt_snapshot
    before = {}

    def refresh_then_revoke(run_id):
        rows = receipt_snapshot(run_id)
        if revoke:
            # Original preflight is complete. Revoke the same persisted login
            # before the direct recovery write transaction acquires its fence.
            with state.actor.factory.begin() as db:
                login = db.get(UserSession, state.actor.session_row_id)
                login.expires_at = datetime(2000, 1, 1)
        before["run"] = state.repository.get(run_id).to_dict()
        return rows

    monkeypatch.setattr(store, "receipt_snapshot", refresh_then_revoke)
    if revoke:
        with pytest.raises(XiaoxBindingError) as rejected:
            recover_abandoned_goal_verification(store, state.parent_id)
        assert rejected.value.code == "owner_changed"
        assert state.repository.get(state.parent_id).to_dict() == before["run"]
    else:
        assert recover_abandoned_goal_verification(store, state.parent_id)
        saved = state.repository.get(state.parent_id)
        assert saved.status == "completed"
        assert saved.final_output["xiaox_result"]["business_completed"] is True
    assert len(state.transports) == len(state.model_requests) == len(state.dispatches) == 1
    assert state.names() == ["verification-only-customer"]
