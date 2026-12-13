"""Feedback on a particular verified workbook on the original worker lease."""

import copy

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.application.agent_orchestrator.artifact_files import artifact_path
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_runtime.instructions import _input_text
from app.db.models.user import Session
from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest, goal_answers
from app.fastapi_routes.domains.agent.artifact_routes import router
from app.infrastructure.xiaox.lifecycle import begin_runtime_attempt
from app.infrastructure.xiaox.queued_runtime import (
    _ClaimedRuntimeRepository,
    admit_runtime_request,
    bind_worker_feedback_window,
    stage_queued_request,
)
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_workbook_runtime import workbook_runtime as workbook_runtime


@pytest.mark.parametrize("workbook_runtime", [(1, "version-feedback")], indirect=True)
def test_original_worker_receives_only_the_selected_verified_workbook(
    workbook_runtime, trusted_actor
):
    state = workbook_runtime
    run_id = state.parent.run_id
    root = state.repository.get(run_id)
    root.metadata["runtime_context"]["chat_approval_mode"] = "auto"
    state.repository.save(root)
    versions, original_calls = [], {}
    for width in (22, 28):
        params = copy.deepcopy(state.params)
        params["input"]["plan"]["phases"] = [
            {"phase": "set_column_width", "sheet": "Data", "column": "B", "width": width}
        ]
        result = state.invoke(f"original-{width}", params)
        if result.get("pending_approval"):
            child = state.approve(result)
            rows = state.store.receipt_snapshot(run_id)
            receipt = next(r["receipt"] for r in rows if r["child_run_id"] == child.run_id)
        else:
            receipt = result

        assert receipt.get("verified"), receipt
        [file] = receipt["artifacts"]
        versions.append(
            {
                "run_id": receipt["run_id"],
                "artifact_id": file["artifact_id"],
                "sha256": file["metadata"]["sha256"],
            }
        )
        original_calls[receipt["run_id"]] = [
            call.to_dict() for call in state.repository.get(receipt["run_id"]).tool_calls
        ]
    first, second = versions
    assert first["sha256"] != second["sha256"]

    parent = state.repository.get(run_id)
    turn = parent.metadata["runtime_context"]["turn_id"]
    key = canonical_digest({"turn_id": turn, "owner": parent.user_id})
    admit_runtime_request(parent, key, "original", turn)
    stage_queued_request(parent, key, {})
    parent.metadata["_xiaox_system_prompt"] = "继续原任务"
    state.queue.enqueue(parent, requested_by=parent.user_id)
    lease = state.queue.claim("version-feedback-worker", lease_seconds=300)
    assert lease.run_id == run_id
    worker_turn = parent.metadata["_xiaox_queued_request"]["worker_turn_id"]
    worker_key = canonical_digest({"turn_id": worker_turn, "owner": parent.user_id})
    admit_runtime_request(parent, worker_key, "worker", worker_turn)
    ledger = parent.metadata["xiaox_runtime"]
    parent.status = "running"
    ledger.update(coordinator_active=True, runtime_status="running")
    begin_runtime_attempt(parent, ledger, generation=ledger["generation"], host_attempt=1)
    bind_worker_feedback_window(
        _ClaimedRuntimeRepository(state.repository, lease, lease.lease_owner),
        ledger,
        ledger["generation"],
        1,
    )
    assert state.repository.save_if_unchanged(parent, state.repository.get(run_id))
    persisted = state.repository.get(run_id)
    pending = persisted.metadata.get("_xiaox_queued_request") or {}
    assert pending.get("state") == "queued"
    assert pending.get("request_key") == persisted.metadata.get("runtime_current_request_key")
    assert persisted.metadata["runtime_requests"][key]["state"] == "queued"
    assert not persisted.metadata["runtime_context"].get(
        "parent_run_id"
    ) and not persisted.metadata.get("subtask_contract")
    endpoint = f"/api/agent/runs/{run_id}/resume"
    app = FastAPI()
    app.include_router(router)
    with TestClient(app, headers=state.actor.headers) as client:

        def submit(
            version,
            *,
            source_turn=turn,
            request="correct-first",
            message="将这一版改为蓝色",
            headers=None,
        ):
            return client.post(
                endpoint,
                headers=headers,
                json={
                    "request_id": request,
                    "message": message,
                    "runtime_context": {
                        "queued_feedback_for_turn": source_turn,
                        "artifact_version": version,
                    },
                },
            )

        other = trusted_actor(tenant_id=state.actor.tenant_id + 1)
        assert submit(first, headers=other.headers).status_code in {403, 404}
        assert submit(first, source_turn="obsolete").status_code == 409
        for invalid in (
            None,
            {**first, "name": "client-supplied name"},
            {**first, "sha256": second["sha256"]},
            {**first, "run_id": second["run_id"]},
        ):
            assert submit(invalid).status_code == 409
        assert not goal_answers(state.repository.get(run_id))
        accepted = submit(first)
        assert accepted.status_code == 202, accepted.text
        receipt = accepted.json()["feedback_receipt"]
        assert receipt["artifact_version"] == first
        assert submit(first).json()["feedback_receipt"] == receipt
        assert submit(second).status_code == 409
        state.actor.factory.kw["bind"].dispose()
        renewed = SQLAlchemyAgentRunRepository(
            session_factory=state.actor.factory, auto_create=False
        ).get(run_id)
        from app.infrastructure.xiaox.queue_feedback import read_queue_feedback_receipt

        assert read_queue_feedback_receipt(renewed, "correct-first") == receipt
        detail = f"/api/agent/runs/{run_id}"
        params = {"feedback_request_id": "correct-first"}
        forbidden = client.get(detail, params=params, headers=other.headers)
        assert forbidden.status_code in {403, 404}
        assert "feedback_receipt" not in forbidden.json()
        [answer] = goal_answers(renewed)
        selected = answer["input_data"]["artifact_version"]
        assert {k: selected[k] for k in first} == first
        assert answer["source_id"] == "answer:" + receipt["event_id"]
        assert selected["uri"].endswith("/" + first["artifact_id"])
        worker_input = _input_text(
            renewed.message,
            [],
            None,
            goal=renewed.metadata["runtime_goal_contract"],
            answers=goal_answers(renewed),
        )
        assert first["sha256"] in worker_input and second["sha256"] not in worker_input
        assert client.get(selected["uri"]).headers["X-Artifact-SHA256"] == first["sha256"]
        assert renewed.metadata["xiaox_runtime"]["user_feedback_window"]["received"]
        # A lost HTTP acknowledgement can be retried even if the accepted
        # workbook has since changed or disappeared. New input still needs it.
        original = artifact_path(first["run_id"], first["artifact_id"])
        original.write_bytes(b"changed after feedback")
        retried = submit(first)
        assert retried.status_code == 202, retried.text
        assert retried.json()["feedback_receipt"] == receipt
        assert submit(first, message="改成红色").status_code == 409
        assert submit(first, source_turn="obsolete").status_code == 409
        assert submit(first, request="changed-file").status_code == 409
        original.unlink()
        state.actor.factory.kw["bind"].dispose()
        retried = submit(first)
        assert retried.status_code == 202, retried.text
        assert retried.json()["feedback_receipt"] == receipt
        assert submit(first, request="missing-file").status_code == 409
        assert submit(first, headers=other.headers).status_code in {403, 404}
        assert goal_answers(state.repository.get(run_id)) == [answer]
        assert state.queue.get(run_id).execution_count == 1
        for child_id, calls in original_calls.items():
            assert [c.to_dict() for c in state.repository.get(child_id).tool_calls] == calls
        artifact_path(second["run_id"], second["artifact_id"]).write_bytes(
            b"changed after verification"
        )
        assert submit(second, request="damaged").status_code == 409
        with state.actor.factory.begin() as db:
            db.delete(db.get(Session, state.actor.session_row_id))
        assert submit(first).status_code in {401, 403}
        assert goal_answers(state.repository.get(run_id)) == [answer]
