"""Explicit corrections on the original SQL queue, through its authenticated HTTP entry."""

from __future__ import annotations

import pytest

from app.application.agent_runtime import gateway
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_http_runtime import runtime_entry as runtime_entry
from tests.test_application.test_xiaox_queued_runtime import create, worker


def test_explicit_correction_without_question_stays_on_original_queue(runtime_entry):
    state = runtime_entry
    run_id = create(state)
    assert state.client.post(f"/api/agent/runs/{run_id}/pause").status_code == 200
    request = {"request_id": "feedback-before-start", "message": "剩余报表按客户分类"}
    resumed = state.client.post(f"/api/agent/runs/{run_id}/resume", json=request)
    assert resumed.status_code == 202, resumed.text
    pending = state.repository.get(run_id).metadata["_xiaox_queued_request"]
    assert pending["task"] == request["message"]
    assert pending["answer_to_waiting_input"] is True
    # Retry the original resume before the first worker claim. This is the
    # same queued turn, not a new correction to that turn.
    endpoint = f"/api/agent/runs/{run_id}/resume"
    before = state.repository.get(run_id).to_dict()
    duplicate = state.client.post(endpoint, json=request)
    assert duplicate.status_code == 202, duplicate.text
    assert duplicate.json()["runtime_result"]["deduplicated"] is True
    assert "feedback_receipt" not in duplicate.json()
    conflict = state.client.post(endpoint, json={**request, "message": "汇总全部报表"})
    assert conflict.status_code == 409
    assert state.repository.get(run_id).to_dict() == before
    assert state.calls == state.servers == []
    state.drain(run_id)
    assert len(state.calls) == 1
    assert state.calls[-1]["answer_to_waiting_input"] is True
    assert state.calls[-1]["task"] == request["message"]
    assert len(state.repository.list_recent()) == 1


def test_feedback_before_first_claim_reopens_with_original_queue_and_receipt(
    runtime_entry, monkeypatch
):
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.domain.task_lifecycle.agent_runtime_contract import goal_answers

    state = runtime_entry
    run_id = create(state)
    initial = state.repository.get(run_id)
    queue_before = state.queue.get(run_id).to_dict()
    endpoint = f"/api/agent/runs/{run_id}/resume"
    request = {"request_id": "queued-correction", "message": "请用中文为新员工解释"}
    response = state.client.post(endpoint, json=request)
    assert response.status_code == 202, response.text
    receipt = response.json()["feedback_receipt"]
    assert state.client.post(endpoint, json=request).json()["feedback_receipt"] == receipt
    assert state.client.post(endpoint, json={**request, "message": "另一项要求"}).status_code == 409
    assert state.client.post(endpoint, json={"message": "无固定请求标识"}).status_code == 409
    worker_id = initial.metadata["_xiaox_queued_request"]["worker_turn_id"]
    assert state.client.post(endpoint, json={**request, "request_id": worker_id}).status_code == 409

    reopened = SQLAlchemyAgentRunRepository(session_factory=state.actor.factory).get(run_id)
    assert reopened.message == initial.message
    assert reopened.status == "queued"
    assert reopened.metadata["_xiaox_queued_request"] == initial.metadata["_xiaox_queued_request"]
    assert (
        reopened.metadata["runtime_current_request_key"]
        == initial.metadata["runtime_current_request_key"]
    )
    assert goal_answers(reopened) == [
        {
            "source_id": "answer:" + receipt["event_id"],
            "question": None,
            "answer": request["message"],
            "input_data": None,
        }
    ]
    assert len([e for e in reopened.events if e.event_type == "observation.recorded"]) == 1
    assert state.queue.get(run_id).to_dict() == queue_before
    assert state.repository.latest_task_control(run_id) is None
    assert not state.calls

    execution = state.queue.claim("original-worker", lease_seconds=120)
    assert execution.run_id == run_id
    assert (
        state.client.post(endpoint, json={**request, "request_id": "too-late"}).status_code == 409
    )
    assert goal_answers(state.repository.get(run_id)) == goal_answers(reopened)
    assert state.repository.latest_task_control(run_id) is None
    runtime_io = gateway.run_xiaox_agent
    worker_answers = []

    async def capture_original_worker(**kwargs):
        worker_answers.extend(goal_answers(kwargs["binding_store"].get(kwargs["run_id"]).run))
        return await runtime_io(**kwargs)

    monkeypatch.setattr(gateway, "run_xiaox_agent", capture_original_worker)
    worker(state, execution, "original-worker")
    assert worker_answers == goal_answers(reopened)
    assert len(state.calls) == 1
    assert state.calls[0]["task"] == initial.message
    assert state.calls[0]["run_id"] == run_id


def test_concurrent_initial_queue_feedback_keeps_both_corrections(runtime_entry):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from app.domain.task_lifecycle.agent_runtime_contract import goal_answers

    state = runtime_entry
    run_id = create(state)
    barrier = Barrier(3)

    def submit(request_id):
        barrier.wait(timeout=10)
        response = state.client.post(
            f"/api/agent/runs/{run_id}/resume",
            json={"request_id": request_id, "message": "补充要求 " + request_id},
        )
        assert response.status_code == 202, response.text
        return response.json()["feedback_receipt"]["event_id"]

    with ThreadPoolExecutor(max_workers=3) as pool:
        first, second, retry = pool.map(submit, ("one", "two", "one"))
    assert first == retry and first != second
    assert {a["answer"] for a in goal_answers(state.repository.get(run_id))} == {
        "补充要求 one",
        "补充要求 two",
    }
    assert state.repository.latest_task_control(run_id) is None
    assert state.queue.get(run_id).execution_count == 0


def test_initial_queue_feedback_requires_original_live_owner_and_queue_scope(
    runtime_entry, trusted_actor
):
    from app.db.models.agent import AgentTaskExecutionRecord
    from app.db.models.user import Session as UserSession
    from app.domain.task_lifecycle.agent_runtime_contract import goal_answers

    state = runtime_entry
    run_id = create(state)
    endpoint = f"/api/agent/runs/{run_id}/resume"
    request = {"request_id": "scoped-feedback", "message": "请用中文"}
    other = trusted_actor(tenant_id=state.actor.tenant_id + 1)
    assert state.client.post(endpoint, json=request, headers=other.headers).status_code in {
        403,
        404,
    }
    with state.actor.factory.begin() as db:
        db.get(AgentTaskExecutionRecord, run_id).tenant_id = str(other.tenant_id)
    assert state.client.post(endpoint, json=request).status_code == 409
    with state.actor.factory.begin() as db:
        db.get(AgentTaskExecutionRecord, run_id).tenant_id = str(state.actor.tenant_id)
        db.delete(db.get(UserSession, state.actor.session_row_id))
    assert state.client.post(endpoint, json=request).status_code in {401, 403}
    assert not goal_answers(state.repository.get(run_id))
    assert state.repository.latest_task_control(run_id) is None
    assert state.queue.get(run_id).execution_count == 0


def test_chat_feedback_is_bound_to_its_queue_turn_and_cannot_resume_a_paused_task(runtime_entry):
    from app.domain.task_lifecycle.agent_runtime_contract import goal_answers

    state = runtime_entry
    run_id = create(state, request_id="original-turn")
    endpoint = f"/api/agent/runs/{run_id}/resume"
    body = {
        "request_id": "feedback",
        "message": "请用中文",
        "runtime_context": {"queued_feedback_for_turn": "old-turn"},
    }
    before = state.repository.get(run_id).to_dict()
    for wrong in ("old-turn", None, "", 9):
        assert (
            state.client.post(
                endpoint, json={**body, "runtime_context": {"queued_feedback_for_turn": wrong}}
            ).status_code
            == 409
        )
    assert state.repository.get(run_id).to_dict() == before
    assert state.repository.latest_task_control(run_id) is None
    body["runtime_context"] = {"queued_feedback_for_turn": "original-turn"}
    response = state.client.post(endpoint, json=body)
    assert response.status_code == 202, response.text
    receipt = response.json()["feedback_receipt"]
    assert state.client.post(endpoint, json=body).json()["feedback_receipt"] == receipt
    conflict = state.client.post(endpoint, json={**body, "message": "重填内容不同"})
    assert conflict.status_code == 409
    assert conflict.json()["error_code"] == "feedback_content_conflict"
    assert body["message"] not in conflict.text and "重填内容不同" not in conflict.text
    assert state.client.post(endpoint, json=body).json()["feedback_receipt"] == receipt
    assert len(goal_answers(state.repository.get(run_id))) == 1
    assert state.client.post(f"/api/agent/runs/{run_id}/pause").status_code == 200
    paused = state.repository.get(run_id).to_dict()
    assert state.client.post(endpoint, json=body).json()["feedback_receipt"] == receipt
    command = state.repository.latest_task_control(run_id).to_dict()
    result = state.client.post(endpoint, json={**body, "request_id": "feedback-after-pause"})
    assert result.status_code == 409 and result.json()["success"] is False
    assert state.repository.get(run_id).to_dict() == paused
    assert state.repository.latest_task_control(run_id).to_dict() == command
    assert state.queue.get(run_id).execution_count == 0


def test_chat_feedback_cannot_resume_an_unrelated_non_xiaox_run(runtime_entry):
    from app.application.agent_orchestrator.run_models import AgentRun

    state = runtime_entry
    parent = AgentRun(
        user_id=str(state.actor.user_id),
        message="legacy task",
        status="paused",
        metadata={"runtime_context": state.actor.context},
    )
    state.repository.save(parent)
    before = state.repository.get(parent.run_id).to_dict()
    result = state.client.post(
        f"/api/agent/runs/{parent.run_id}/resume",
        json={
            "request_id": "new",
            "message": "改变目标",
            "runtime_context": {"queued_feedback_for_turn": "original"},
        },
    )
    assert result.status_code == 409
    assert result.json()["error_code"] == "binding_conflict"
    assert state.repository.get(parent.run_id).to_dict() == before
    assert state.repository.latest_task_control(parent.run_id) is None


def test_full_feedback_ledger_rejects_new_text_but_replays_the_original_receipt(runtime_entry):
    state = runtime_entry
    run_id = create(state, request_id="original-turn")
    endpoint = f"/api/agent/runs/{run_id}/resume"
    body = {
        "request_id": "last-feedback",
        "message": "按日期排序",
        "runtime_context": {"queued_feedback_for_turn": "original-turn"},
    }
    run = state.repository.get(run_id)
    requests = run.metadata["runtime_requests"]
    for index in range(254 - len(requests)):
        requests[f"previous-{index}"] = {"state": "completed"}
    assert state.repository.save_if_unchanged(run, state.repository.get(run_id))
    assert len(state.repository.get(run_id).metadata["runtime_requests"]) == 254
    accepted = state.client.post(endpoint, json=body)
    assert accepted.status_code == 202, accepted.text
    before = state.repository.get(run_id).to_dict()
    refused = state.client.post(endpoint, json={**body, "request_id": "over-limit"})
    assert refused.status_code == 409
    assert refused.json()["error_code"] == "request_limit"
    assert "上限" in refused.json()["message"] and body["message"] not in refused.text
    assert "feedback_receipt" not in refused.json()
    retry = state.client.post(endpoint, json=body)
    assert retry.json()["feedback_receipt"] == accepted.json()["feedback_receipt"]
    assert state.repository.get(run_id).to_dict() == before
    assert state.queue.get(run_id).execution_count == 0
    assert state.repository.latest_task_control(run_id) is None


@pytest.mark.parametrize(
    "damage",
    [
        "missing",
        "unrelated",
        "wrong-turn",
        "lost-request",
        "malformed",
        "digest",
        "ledger",
        "missing-source",
        "other-source-turn",
        "observation-owner",
        "observation-answer",
        "observation-unlinked",
        "question-changed",
    ],
)
def test_lost_feedback_receipt_never_acknowledges_or_repeats_inconsistent_input(
    runtime_entry, damage
):
    state = runtime_entry
    run_id = create(state, request_id="original-turn")
    endpoint = f"/api/agent/runs/{run_id}/resume"
    body = {
        "request_id": "lost-feedback",
        "message": "只显示合计",
        "runtime_context": {"queued_feedback_for_turn": "original-turn"},
    }
    response = state.client.post(endpoint, json=body)
    assert response.status_code == 202
    event_id = response.json()["feedback_receipt"]["event_id"]
    saved = state.repository.get(run_id)
    requests = saved.metadata["runtime_requests"]
    key = next(k for k, row in requests.items() if row.get("feedback_event_id") == event_id)
    source_key = requests[key]["feedback_source_key"]
    observation = next(
        event
        for event in saved.events
        if event.event_type == "observation.recorded" and event.data["source_id"] == event_id
    )
    if damage == "missing-source":
        del requests[source_key]
    elif damage == "other-source-turn":
        requests[source_key]["turn_id"] = "unrelated"
    elif damage == "observation-owner":
        observation.data["owner_id"] = "another-owner"
    elif damage == "observation-answer":
        observation.data["evidence_refs"][0]["content_sha256"] = "0" * 64
    elif damage == "observation-unlinked":
        observation.data["source_id"] = "another-event"
    elif damage == "question-changed":
        next(event for event in saved.events if event.event_id == event_id).data["question"] = (
            "确认？"
        )
    elif damage == "missing":
        requests[key]["feedback_event_id"] = "missing-event"
    elif damage == "unrelated":
        requests[key]["feedback_event_id"] = saved.events[0].event_id
    elif damage == "wrong-turn":
        requests[key]["turn_id"] = "unrelated"
    elif damage == "ledger":
        saved.metadata["runtime_requests"] = ["incomplete"]
    elif damage == "digest":
        requests[key]["digest"] = "0" * 64
    elif damage == "malformed":
        requests[key] = ["bad-record"]
    else:
        del requests[key]
    if damage.startswith("observation-") or damage == "question-changed":
        # Ordinary saves retain immutable ledger events. Corrupt only the matching
        # event in this test's isolated SQL snapshot and verify the reload.
        import json

        from app.db.models.agent import AgentRunRecord

        target = (
            observation
            if damage.startswith("observation-")
            else next(event for event in saved.events if event.event_id == event_id)
        )
        with state.actor.factory.begin() as db:
            record = db.get(AgentRunRecord, run_id)
            payload = json.loads(record.payload_json)
            [entry] = [e for e in payload["events"] if e["event_id"] == target.event_id]
            assert entry["data"] != target.data
            entry["data"] = target.data
            record.payload_json = json.dumps(payload)
        assert (
            next(
                e.data for e in state.repository.get(run_id).events if e.event_id == target.event_id
            )
            == target.data
        )
    else:
        assert state.repository.save_if_unchanged(saved, state.repository.get(run_id))
    state.actor.factory.kw["bind"].dispose()
    before = state.repository.get(run_id).to_dict()
    result = state.client.post(endpoint, json=body)
    assert result.status_code == 409, result.status_code
    assert result.json()["error_code"] == "reconciliation_required"
    assert "feedback_receipt" not in result.json()
    assert state.repository.get(run_id).to_dict() == before
    assert state.repository.latest_task_control(run_id) is None
    assert state.queue.get(run_id).execution_count == 0


def test_new_feedback_requires_a_consistent_original_turn(runtime_entry):
    state = runtime_entry
    run_id = create(state, request_id="original-turn")
    saved = state.repository.get(run_id)
    source = saved.metadata["_xiaox_queued_request"]["request_key"]
    saved.metadata["runtime_requests"][source]["turn_id"] = "other-turn"
    assert state.repository.save_if_unchanged(saved, state.repository.get(run_id))
    before = state.repository.get(run_id).to_dict()
    response = state.client.post(
        f"/api/agent/runs/{run_id}/resume",
        json={
            "request_id": "new-feedback",
            "message": "只显示合计",
            "runtime_context": {"queued_feedback_for_turn": "original-turn"},
        },
    )
    assert response.status_code == 409
    assert response.json()["error_code"] == "reconciliation_required"
    assert "feedback_receipt" not in response.json()
    assert state.repository.get(run_id).to_dict() == before
    assert state.repository.latest_task_control(run_id) is None
    assert state.queue.get(run_id).execution_count == 0


@pytest.mark.parametrize("damage", ["pending", "requests", "source", "turn", "key", "feedback"])
def test_status_read_does_not_offer_damaged_feedback_target(runtime_entry, monkeypatch, damage):
    import json

    from app.db.models.agent import AgentRunRecord
    from tests.test_application.test_xiaox_chat_delivery import queue_chat

    state = runtime_entry
    context, queued, _ = queue_chat(state, monkeypatch)
    run_id = queued["run_id"]
    url = f"/api/agent/runs/{run_id}"
    valid = state.client.get(url)
    assert valid.status_code == 200, valid.text
    target = valid.json()["feedback_target"]
    assert target["turn_id"] == context["turn_id"]
    with state.actor.factory.begin() as db:
        row = db.get(AgentRunRecord, run_id)
        original = row.payload_json
        payload = json.loads(original)
        meta = payload["metadata"]
        key = meta["runtime_current_request_key"]
        if damage == "pending":
            meta["_xiaox_queued_request"] = ["damaged"]
        elif damage == "requests":
            meta["runtime_requests"] = ["damaged"]
        elif damage == "source":
            meta["runtime_requests"][key] = ["damaged"]
        elif damage == "key":
            meta["runtime_current_request_key"] = meta["_xiaox_queued_request"]["request_key"] = [
                key
            ]
        elif damage == "feedback":
            meta["runtime_requests"][key]["feedback_event_id"] = "other"
        else:
            meta["runtime_requests"][key]["turn_id"] = "other"
        damaged = row.payload_json = json.dumps(payload)
    for _ in range(2):
        page = state.client.get(url)
        assert page.status_code == 200, page.text
        assert page.json()["data"]["run_id"] == run_id
        assert "feedback_target" not in page.json()
    with state.actor.factory.begin() as db:
        row = db.get(AgentRunRecord, run_id)
        assert row.payload_json == damaged
        row.payload_json = original
    assert state.client.get(url).json()["feedback_target"] == target
    assert state.calls == [] and state.queue.get(run_id).execution_count == 0


@pytest.mark.parametrize("damage", ["none", "owner", "source", "digest", "event", "orphan"])
def test_original_feedback_receipt_is_read_only_and_bound_to_live_target(
    runtime_entry, monkeypatch, damage
):
    from tests.test_application.test_xiaox_chat_delivery import queue_chat

    state = runtime_entry
    context, queued, _ = queue_chat(state, monkeypatch)
    run_id = queued["run_id"]
    url = f"/api/agent/runs/{run_id}"
    request_id = "feedback_read_1"
    params = {"feedback_request_id": request_id}
    body = {
        "request_id": request_id,
        "runtime_context": {"queued_feedback_for_turn": context["turn_id"]},
        "message": "按客户分类",
    }
    missing = state.client.get(url, params=params).json()
    assert "feedback_receipt" not in missing
    assert "feedback_reconciliation_required" not in missing
    assert missing["feedback_target"]["turn_id"] == context["turn_id"]
    receipt = state.client.post(url + "/resume", json=body).json()["feedback_receipt"]
    assert "feedback_receipt" not in state.client.get(url).json()
    assert (
        "feedback_receipt"
        not in state.client.get(url, params={"feedback_request_id": "feedback_other"}).json()
    )
    valid = state.client.get(url, params=params).json()
    assert valid.get("feedback_receipt") == receipt
    run = state.repository.get(run_id)
    requests = run.metadata["runtime_requests"]
    entry = next(row for row in requests.values() if row.get("turn_id") == request_id)
    if damage == "owner":
        event = next(e for e in run.events if e.data.get("source_id") == receipt["event_id"])
        event.data["owner_id"] = "other"
    elif damage == "source":
        entry["feedback_source_key"] = "foreign"
    elif damage == "digest":
        entry["digest"] = "0" * 64
    elif damage == "event":
        entry["feedback_event_id"] = "missing"
    if damage in {"owner", "orphan"}:
        import json

        from app.db.models.agent import AgentRunRecord

        with state.actor.factory.begin() as db:
            row = db.get(AgentRunRecord, run_id)
            payload = json.loads(row.payload_json)
            if damage == "owner":
                [record] = [e for e in payload["events"] if e["event_id"] == event.event_id]
                record["data"] = event.data
            else:
                saved = payload["metadata"]["runtime_requests"]
                del saved[next(k for k, v in saved.items() if v.get("turn_id") == request_id)]
            row.payload_json = json.dumps(payload)
    elif damage != "none":
        assert state.repository.save_if_unchanged(run, state.repository.get(run_id))
    state.actor.factory.kw["bind"].dispose()
    before = state.repository.get(run_id).to_dict()
    for _ in range(2):
        result = state.client.get(url, params=params)
        assert result.status_code == 200
        assert result.json().get("feedback_receipt") == (receipt if damage == "none" else None)
        if damage == "none":
            assert "feedback_reconciliation_required" not in result.json()
        else:
            assert result.json().get("feedback_reconciliation_required") is True
            assert "feedback_target" not in result.json()
    assert state.client.get(url).json()["feedback_target"] == missing["feedback_target"]
    assert state.repository.get(run_id).to_dict() == before
    assert state.calls == [] and state.queue.get(run_id).execution_count == 0


@pytest.mark.parametrize("collision", ["answer", "observation", "shared"])
def test_feedback_event_identity_must_be_unique_on_lookup_and_retry(
    runtime_entry, monkeypatch, collision
):
    import json

    from app.db.models.agent import AgentRunRecord
    from tests.test_application.test_xiaox_chat_delivery import queue_chat

    state = runtime_entry
    context, queued, _ = queue_chat(state, monkeypatch)
    run_id = queued["run_id"]
    url = f"/api/agent/runs/{run_id}"
    body = {
        "request_id": "feedback_identity",
        "runtime_context": {"queued_feedback_for_turn": context["turn_id"]},
        "message": "保留原有顺序",
    }
    receipt = state.client.post(url + "/resume", json=body).json()["feedback_receipt"]
    params = {"feedback_request_id": body["request_id"]}
    with state.actor.factory.begin() as db:
        record = db.get(AgentRunRecord, run_id)
        original = record.payload_json
        payload = json.loads(original)
        events = payload["events"]
        observation = next(e for e in events if e["data"].get("source_id") == receipt["event_id"])
        other = next(
            e for e in events if e["event_id"] not in (observation["event_id"], receipt["event_id"])
        )
        if collision == "shared":
            observation["event_id"] = receipt["event_id"]
        else:
            other["event_id"] = (receipt if collision == "answer" else observation)["event_id"]
        damaged = record.payload_json = json.dumps(payload)
    state.actor.factory.kw["bind"].dispose()
    for _ in range(2):
        status = state.client.get(url, params=params).json()
        assert status.get("feedback_reconciliation_required") is True
        assert "feedback_receipt" not in status and "feedback_target" not in status
        retry = state.client.post(url + "/resume", json=body)
        assert retry.status_code == 409
        assert retry.json()["error_code"] == "reconciliation_required"
        assert "feedback_receipt" not in retry.json()
    with state.actor.factory.begin() as db:
        record = db.get(AgentRunRecord, run_id)
        assert record.payload_json == damaged
        record.payload_json = original
    assert state.client.get(url, params=params).json()["feedback_receipt"] == receipt
    assert state.client.post(url + "/resume", json=body).json()["feedback_receipt"] == receipt
    assert state.calls == [] and state.queue.get(run_id).execution_count == 0
