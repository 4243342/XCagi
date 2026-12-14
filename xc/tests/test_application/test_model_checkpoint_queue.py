"""A lost host-model reply waits on its original receipt across real SQL worker claims."""

import copy
import json
from dataclasses import replace

import httpx
import pytest

from app.application.agent_runtime.goal_admission import INVENTORY_KEY
from app.application.agent_runtime.goal_verification_task import enqueue_pending_goal_verifications
from app.application.agent_runtime.verification_budget import JOB_KEY
from app.application.market_llm.protocols import Connection
from app.infrastructure.xiaox.receipt_projection import refresh_xiaox_receipts
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_http_runtime import dynamic_chat_runtime as dynamic_chat_runtime
from tests.fixtures.xiaox_http_runtime import fixture_goal_review
from tests.fixtures.xiaox_http_runtime import runtime_entry as runtime_entry
from tests.fixtures.xiaox_qualification import synthetic_qualification
from tests.test_application.test_model_original_receipt_reconciliation import (
    _original_billing_receipt,
)


def _interrupt_saved_legacy_extraction(state, monkeypatch):
    """Recreate an older coordinator's persisted pre-delivery contract and original POST."""
    from fastapi.testclient import TestClient

    from app.application.agent_runtime import goal_admission
    from app.domain.task_lifecycle.agent_runtime_contract import build_goal_contract
    from app.infrastructure.xiaox import lifecycle
    from app.infrastructure.xiaox.binding import XiaoxBindingStore
    from app.infrastructure.xiaox.model_gateway import MODEL_PATH

    create = XiaoxBindingStore.create
    token = []

    def save_token(store, *args, **kwargs):
        grant = create(store, *args, **kwargs)
        token.append(grant.model_token)
        return grant

    def legacy_goal(binding, *, history=None, repository=None):
        return goal_admission.RuntimeGoal(build_goal_contract(binding.run, history=history))

    def start_legacy_phase(metadata):
        original_check(metadata)
        app = state.servers[-1]
        store, run_id = app.state.xiaox_binding_store, app.state.xiaox_run_id
        binding = store.update(run_id, goal_admission.prepare_goal_inventory)
        job = binding.run.metadata[INVENTORY_KEY]
        with TestClient(app) as client:
            reply = client.post(
                MODEL_PATH,
                headers={
                    "authorization": "Bearer " + token[-1],
                    goal_admission.INVENTORY_HEADER: job["job_id"],
                },
                json={"model": state.settings.route.model, **job["request"]},
            )
        assert reply.status_code == 502
        raise TimeoutError("legacy coordinator did not receive the original inventory response")

    original_check = lifecycle.require_settled_runtime_attempt
    monkeypatch.setattr(XiaoxBindingStore, "create", save_token)
    monkeypatch.setattr(goal_admission, "prepare_runtime_goal", legacy_goal)
    monkeypatch.setattr(lifecycle, "require_settled_runtime_attempt", start_legacy_phase)


@pytest.mark.parametrize(
    ("lost_phase", "outcome"),
    [
        ("extract_original_goal_obligations", "completed"),
        ("verify_runtime_goal", "completed"),
        ("verify_runtime_goal", "rejected"),
        ("verify_runtime_goal", "incomplete"),
    ],
)
def test_worker_resumes_only_after_original_checkpoint_response(
    dynamic_chat_runtime, monkeypatch, lost_phase, outcome
):
    state = dynamic_chat_runtime
    route = replace(
        state.settings.route,
        model="enterprise/local-agent",
        provider_id="enterprise",
        gateway_kind="market",
        credential="fixture-session",
        route_token="fixture-route",
        config_revision="rev-1",
        key_source="platform",
    )
    state.settings = replace(state.settings, route=route)
    qualification = state.settings.qualification_file
    qualification.write_text(json.dumps(synthetic_qualification(route, qualification.parent)))
    state.script = lambda _binding, _message: "库存表示当前持有的货物数量。"
    state.inventory_kind = "reply"

    def review(prompt):
        from tests.fixtures.xiaox_goal_review import cite_review_sources

        report = fixture_goal_review(prompt, kind="reply")
        return (
            cite_review_sources(report, prompt["source_batch"])
            if prompt.get("source_batch")
            else report
        )

    state.review = review
    posted = []
    lost = {}

    def decorate(request, phase, payload):
        # Attach the original receipt before the fixture encodes JSON or a Responses stream.
        key = request.headers["idempotency-key"]
        posted.append((phase, key))
        payload.update(
            model=route.response_model, xcagi=_original_billing_receipt(key, payload["usage"])
        )
        headers = {"X-XCMax-Upstream-Attempts": "1", "X-XCMax-Upstream-Fallbacks": "0"}
        if phase == lost_phase:
            assert not lost, "the worker submitted the original checkpoint twice"
            lost.update(client_request_id=key, state="completed", response=payload, headers=headers)
            raise httpx.ReadTimeout("original response lost", request=request)
        return headers

    state.decorate_model_response = decorate
    response = state.client.post(
        "/api/agent/runs",
        json={"message": "请解释库存的含义", "request_id": f"host-model-{lost_phase}-{outcome}"},
    )
    assert response.status_code == 202, response.text
    run_id = response.json()["data"]["run_id"]
    with monkeypatch.context() as initial:
        if lost_phase == "extract_original_goal_obligations":
            _interrupt_saved_legacy_extraction(state, initial)
        stopped = state.drain(run_id)
    assert lost, (
        stopped.status,
        stopped.error,
        str(stopped.final_output),
        str(state.queue.get(run_id)),
    )
    checkpoint = stopped.final_output["xiaox_result"]
    assert checkpoint.get("pending_model_checkpoint") == lost["client_request_id"], checkpoint
    assert checkpoint["retryable"] is False
    assert state.queue.get(run_id).state == stopped.status == "blocked"
    assert enqueue_pending_goal_verifications(repository=state.repository) == 0

    reads = []
    real_client = httpx.Client

    def read(request):
        assert request.method == "GET" and request.url.path.endswith(
            "/" + lost["client_request_id"]
        )
        reads.append(request.url.path)
        if outcome == "rejected":
            return httpx.Response(
                200,
                json={
                    "client_request_id": lost["client_request_id"],
                    "state": "completed",
                    "rejection": {
                        "code": "CODEX_UPSTREAM_CONTEXT_LIMIT",
                        "model": "local-agent",
                        "provider": "enterprise",
                        "response_model": route.response_model,
                        "key_source": "platform",
                        "config_revision": "rev-1",
                        "billing_status": "released",
                    },
                },
            )
        return httpx.Response(
            200, json={**lost, "response": {**lost["response"], "status": outcome}}
        )

    with monkeypatch.context() as scoped:
        scoped.setattr(
            "app.application.agent_runtime.configuration._account_connection",
            lambda owner: Connection(
                route.base_url.removesuffix("/v1"), "fixture-session", None, 5
            ),
        )
        scoped.setattr(
            httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(read), **kw)
        )
        settled = refresh_xiaox_receipts(stopped, repository=state.repository)
        refresh_xiaox_receipts(settled, repository=state.repository)
    assert len(reads) == 1
    if outcome != "completed":
        result = settled.final_output["xiaox_result"]
        assert result.get("settled_model_checkpoint") == lost["client_request_id"], result
        assert not result.get("pending_model_checkpoint") and not result["retryable"]
        assert result["exit_status"] == "model_checkpoint_failed"
        assert result["error_code"] == (
            "model_input_over_budget" if outcome == "rejected" else "model_checkpoint_failed"
        )
        assert state.queue.get(run_id).state == settled.status == "blocked"
        assert enqueue_pending_goal_verifications(repository=state.repository) == 0
        assert [phase for phase, _ in posted].count(lost_phase) == 1
        return
    job_key = INVENTORY_KEY if lost_phase == "extract_original_goal_obligations" else JOB_KEY
    job_id = settled.metadata[job_key]["job_id"]
    with monkeypatch.context() as clock:
        if job_key == JOB_KEY:
            from types import SimpleNamespace

            from app.application.agent_runtime import goal_verification_task

            due = settled.metadata[JOB_KEY]["next_attempt_at"]
            clock.setattr(goal_verification_task, "time", SimpleNamespace(time=lambda: due - 1))
            assert enqueue_pending_goal_verifications(repository=state.repository) == 0
            clock.setattr(goal_verification_task, "time", SimpleNamespace(time=lambda: due + 1))
        assert enqueue_pending_goal_verifications(repository=state.repository) == 1
        assert enqueue_pending_goal_verifications(repository=state.repository) == 0
    from app.infrastructure.xiaox.binding import XiaoxBindingError
    from app.infrastructure.xiaox.model_checkpoint import queued_checkpoint_source

    queued = state.repository.get(run_id)
    assert queued.metadata[job_key]["job_id"] == job_id
    verification_only = job_key == JOB_KEY
    assert queued_checkpoint_source(queued, verification_only=verification_only)
    missing = copy.deepcopy(queued)
    missing.metadata.pop(job_key)
    drifted = copy.deepcopy(queued)
    drifted.metadata["_xiaox_queued_request"]["request_key"] = "unrelated"
    for changed in (missing, drifted):
        with pytest.raises(XiaoxBindingError):
            queued_checkpoint_source(changed, verification_only=False)
    if verification_only:
        with pytest.raises(XiaoxBindingError):
            queued_checkpoint_source(queued, verification_only=False)
    else:
        changed = copy.deepcopy(queued)
        changed.metadata["runtime_goal_contract"]["request"]["review_at_delivery"] = True
        with pytest.raises(XiaoxBindingError):
            queued_checkpoint_source(changed, verification_only=False)
    finished = state.drain(run_id)
    assert finished.status == "completed", finished.final_output["xiaox_result"]
    if lost_phase == "extract_original_goal_obligations":
        assert finished.metadata[INVENTORY_KEY]["state"] == "frozen"
        assert finished.metadata[INVENTORY_KEY]["job_id"] == job_id
        assert [phase for phase, _ in posted] == [
            lost_phase,
            "review_original_goal_obligations",
            "verify_runtime_goal",
        ]
    assert state.queue.get(run_id).state == "succeeded"
    assert not finished.tool_calls
    assert [phase for phase, _ in posted].count(lost_phase) == 1
    assert (
        len([call for call in finished.llm_calls if call.call_id == lost["client_request_id"]]) == 1
    )
