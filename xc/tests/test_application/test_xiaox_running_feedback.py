"""Exercise explicit user corrections while the original SQL worker is executing."""

import pytest

from app.infrastructure.xiaox.binding import XiaoxBindingError
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_http_runtime import dynamic_chat_runtime as dynamic_chat_runtime
from tests.fixtures.xiaox_http_runtime import runtime_entry as runtime_entry


def test_active_worker_reads_committed_correction_on_same_thread_before_review(
    dynamic_chat_runtime, monkeypatch
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.db.models.agent import AgentTaskExecutionRecord
    from app.domain.task_lifecycle.agent_runtime_contract import goal_answers
    from tests.fixtures.xiaox_goal_review import cite_review_sources
    from tests.fixtures.xiaox_http_runtime import fixture_goal_review
    from tests.test_application.test_xiaox_chat_delivery import queue_chat

    state = dynamic_chat_runtime
    context, queued, _ = queue_chat(state, monkeypatch)
    run_id = queued["run_id"]
    url = f"/api/agent/runs/{run_id}/resume"
    correction = "请用可售库存举例"
    body = {
        "message": correction,
        "request_id": "active-correction",
        "runtime_context": {"queued_feedback_for_turn": context["turn_id"]},
    }
    entered, release = Event(), Event()
    turns = []

    def script(binding, text):
        turns.append((binding.run_id, binding.thread_id, text))
        if len(turns) == 1:
            entered.set()
            assert release.wait(30)
            with pytest.raises(XiaoxBindingError, match="原任务已收到补充"):
                binding_store = state.bridge.store
                binding_store.admit_tool_invocation(
                    run_id, "request_input", {}, generation=binding.metadata["generation"]
                )
            return "旧答案"
        assert correction in text and "解释库存含义" in text
        return "库存是当前保有的商品数量。例如，有十件商品且两件已预留，可售库存为八件。"

    def review(prompt):
        sources = prompt["source_batch"]
        assert any(correction in source["text"] for source in sources)
        report = fixture_goal_review(prompt, kind="reply")
        answer = next(source for source in sources if source["source_id"].startswith("answer:"))
        report["goals"].append(
            {
                **report["goals"][0],
                "goal_id": "feedback",
                "source_id": answer["source_id"],
                "source": correction,
            }
        )
        return cite_review_sources(report, sources)

    state.script = script
    state.inventory_kind = "reply"
    state.review = review
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(state.drain, run_id)
        try:
            assert entered.wait(120), future.result() if future.done() else "worker did not start"
            assert (
                state.client.post(
                    url, json={**body, "runtime_context": {"queued_feedback_for_turn": "stale"}}
                ).status_code
                == 409
            )
            original = state.client.get(f"/api/agent/runs/{run_id}").json()
            assert original["data"]["status"] == "running"
            assert original["feedback_target"] == {
                "session_id": context["conversation_id"],
                "turn_id": context["turn_id"],
            }
            with state.actor.factory.begin() as db:
                lease = db.get(AgentTaskExecutionRecord, run_id)
                owner, attempt = lease.lease_owner, lease.execution_count
                lease.lease_owner, lease.execution_count = "replacement", attempt + 1
            try:
                assert state.client.post(url, json=body).status_code == 409
                assert not goal_answers(state.repository.get(run_id))
            finally:
                with state.actor.factory.begin() as db:
                    lease = db.get(AgentTaskExecutionRecord, run_id)
                    lease.lease_owner, lease.execution_count = owner, attempt
            first = state.client.post(url, json=body)
            assert first.status_code == 202, first.text
            receipt = first.json()["feedback_receipt"]
            assert state.client.post(url, json=body).json()["feedback_receipt"] == receipt
            assert (
                state.client.post(url, json={**body, "message": "改写已接收的更正"}).status_code
                == 409
            )
            run = SQLAlchemyAgentRunRepository(session_factory=state.actor.factory).get(run_id)
            assert [(a["source_id"], a["answer"]) for a in goal_answers(run)] == [
                ("answer:" + receipt["event_id"], correction)
            ]
            assert state.repository.latest_task_control(run_id) is None
            assert state.queue.get(run_id).execution_count == 1
        finally:
            release.set()
        run = future.result()
    assert run.status == "completed", run.final_output.get("xiaox_result")
    assert len(turns) == 2 and len({entry[:2] for entry in turns}) == 1
    assert "feedback_target" not in state.client.get(f"/api/agent/runs/{run_id}").json()
    assert len(state.model_requests) == 1
    assert state.queue.get(run_id).execution_count == 1
    assert state.client.post(url, json=body).json()["feedback_receipt"] == receipt
    assert (
        state.client.post(url, json={**body, "request_id": "terminal-correction"}).status_code
        == 409
    )


def test_feedback_target_is_only_advertised_for_the_current_root_request():
    from types import SimpleNamespace

    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
    from app.fastapi_routes.domains.agent.route_support import _feedback_target

    key = canonical_digest({"turn_id": "turn", "owner": "1"})
    metadata = {
        "runtime_type": "xiaox",
        "runtime_context": {"conversation_id": "original"},
        "runtime_current_request_key": key,
        "_xiaox_queued_request": {"request_key": key, "state": "queued"},
        "runtime_requests": {key: {"turn_id": "turn", "state": "queued"}},
    }

    def target(meta):
        return _feedback_target(SimpleNamespace(user_id="1", status="running", metadata=meta))

    assert target(metadata) == {"turn_id": "turn", "session_id": "original"}
    for change in (
        {"runtime_context": {"conversation_id": "original", "parent_run_id": "parent"}},
        {"subtask_contract": {"root_task_id": "parent"}},
        {"runtime_current_request_key": "new-request"},
        {"runtime_context": {"conversation_id": "original", "session_id": "different"}},
        {"runtime_context": {"session_id": "  "}},
        {"runtime_type": "external"},
    ):
        assert target({**metadata, **change}) is None


def test_concurrent_feedback_and_duplicate_share_original_worker_and_verification(
    dynamic_chat_runtime, monkeypatch
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, Event

    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.domain.task_lifecycle.agent_runtime_contract import goal_answers
    from tests.fixtures.xiaox_goal_review import cite_review_sources
    from tests.fixtures.xiaox_http_runtime import fixture_goal_review
    from tests.test_application.test_xiaox_chat_delivery import queue_chat

    state = dynamic_chat_runtime
    context, queued, _ = queue_chat(state, monkeypatch)
    run_id = queued["run_id"]
    url = f"/api/agent/runs/{run_id}/resume"
    edits = {"inventory-example": "用十件库存举例", "reserve": "说明预留两件后的可售数量"}
    entered, release = Event(), Event()
    start = Barrier(3, timeout=15)
    turns = []
    expected = {}
    reviewed = []

    def submit(key):
        start.wait()
        return state.client.post(
            url,
            json={
                "message": edits[key],
                "request_id": key,
                "runtime_context": {"queued_feedback_for_turn": context["turn_id"]},
            },
        )

    def script(binding, text):
        turns.append((binding.run_id, binding.thread_id))
        if len(turns) == 1:
            entered.set()
            assert release.wait(45)
            return "旧答案"
        assert "解释库存含义" in text and all(edit in text for edit in edits.values())
        return "库存是当前保有的商品数量。十件库存预留两件后的可售数量为八件。"

    def review(prompt):
        sources = prompt["source_batch"]
        answers = {
            s["source_id"]: s["text"] for s in sources if s["source_id"].startswith("answer:")
        }
        reviewed.append(set(answers))
        assert set(answers) == set(expected)
        report = fixture_goal_review(prompt, kind="reply")
        for index, (source_id, answer) in enumerate(expected.items()):
            assert answer in answers[source_id]
            report["goals"].append(
                {
                    **report["goals"][0],
                    "goal_id": f"edit-{index}",
                    "source_id": source_id,
                    "source": answer,
                }
            )
        return cite_review_sources(report, sources)

    state.script = script
    state.inventory_kind = "reply"
    state.review = review
    with ThreadPoolExecutor(4) as pool:
        worker = pool.submit(state.drain, run_id)
        try:
            assert entered.wait(120), worker.result() if worker.done() else "worker did not start"
            first, second, duplicate = list(pool.map(submit, [*edits, "inventory-example"]))
            for response in (first, second, duplicate):
                assert response.status_code == 202, response.text
            assert first.json()["feedback_receipt"] == duplicate.json()["feedback_receipt"]
            for response in (first, second):
                receipt = response.json()["feedback_receipt"]
                expected["answer:" + receipt["event_id"]] = edits[receipt["request_id"]]
            assert len(expected) == 2
            reopened = SQLAlchemyAgentRunRepository(session_factory=state.actor.factory).get(run_id)
            answers = goal_answers(reopened)
            assert len(answers) == 2
            assert {a["source_id"]: a["answer"] for a in answers} == expected
        finally:
            release.set()
        run = worker.result()
    assert run.status == "completed", run.final_output.get("xiaox_result")
    assert len(turns) == 2 and len(set(turns)) == 1
    assert reviewed == [set(expected)]
    assert len(state.model_requests) == 1
    assert state.queue.get(run_id).execution_count == 1
    assert state.repository.latest_task_control(run_id) is None
