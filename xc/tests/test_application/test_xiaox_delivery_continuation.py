"""Current host-request delivery identity across synchronous clarification continuations."""

from __future__ import annotations

import asyncio
import copy

import pytest
from sqlalchemy.exc import OperationalError

from app.application.agent_runtime import gateway
from tests.fixtures.backend_ci_isolation import conversation_storage as conversation_storage
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_http_runtime import dynamic_chat_runtime as dynamic_chat_runtime
from tests.fixtures.xiaox_http_runtime import fixture_goal_review
from tests.fixtures.xiaox_http_runtime import pre_receipt as pre_receipt
from tests.fixtures.xiaox_http_runtime import runtime_entry as runtime_entry
from tests.fixtures.xiaox_runtime import Store, Transport, receipt
from tests.fixtures.xiaox_runtime import setup_runtime as setup_runtime
from tests.test_application.test_xiaox_chat_delivery import (
    assert_only_delivery_changed,
    delivery_offline,
    delivery_receipt,
    queue_chat,
)


@pytest.mark.parametrize("lose_delivery_ack", [False, True])
def test_sync_clarification_result_requires_its_own_committed_delivery(
    dynamic_chat_runtime, monkeypatch, lose_delivery_ack, pre_receipt
):
    from app.application.agent_orchestrator.run_state_dimensions import run_state_dimensions
    from app.application.agent_runtime.chat import runtime_chat_payload
    from app.application.ai_chat import queued_chat_delivery
    from app.application.ai_chat.conversation_history import (
        persist_chat_turn,
        reconcile_queued_chat_reply,
    )
    from app.application.ai_chat.queued_chat_delivery import queued_delivery_status
    from app.db.models import AIConversation
    from app.domain.shared_services.conversation_service import ConversationService
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest, goal_answers

    state = dynamic_chat_runtime

    def script(binding, _text):
        if not goal_answers(binding.run):
            return state.bridge.invoke(
                state.token, "request_input", {"question": "请确认库存解释采用哪个口径？"}
            )["question"]
        return "可售库存表示当前可以出售的产品数量。"

    state.script = script
    state.inventory_kind = "reply"

    def review(prompt):
        from tests.fixtures.xiaox_goal_review import cite_review_sources

        report = fixture_goal_review(prompt, kind="reply")
        sources = prompt["source_batch"]
        answer = next(row for row in sources if row["source_id"].startswith("answer:"))
        assert "请按可售数量口径解释。" in answer["text"]
        report["goals"].append(
            {
                **report["goals"][0],
                "goal_id": "clarification",
                "source_id": answer["source_id"],
                "source": "请按可售数量口径解释。",
            }
        )
        return cite_review_sources(report, sources)

    state.review = review
    context, queued, ack = queue_chat(state, monkeypatch)
    waiting = state.drain(queued["run_id"])
    assert waiting.status == "waiting_user"
    assert queued_delivery_status(waiting) == "delivered"
    original_queue = copy.deepcopy(waiting.metadata["_xiaox_queued_request"])
    original_delivery = copy.deepcopy(delivery_receipt(waiting, context["turn_id"]))
    assert waiting.metadata["runtime_current_request_key"] == original_queue["request_key"]
    legacy_waiting = copy.deepcopy(waiting)
    legacy_waiting.metadata.pop("runtime_current_request_key")
    assert queued_delivery_status(legacy_waiting) == "delivered"

    answer_context = {
        **context,
        "turn_id": "synchronous-clarification-answer",
        "runtime_current_request_key": original_queue["request_key"],
    }
    result = gateway.run_runtime_task(
        run_id=waiting.run_id,
        task="请按可售数量口径解释。",
        system_prompt="回答问题",
        runtime_context=answer_context,
        completion_mode="reply",
        answer_to_waiting_input=True,
    )
    completed = state.repository.get(waiting.run_id)
    assert result["ok"] is True and result["run_id"] == waiting.run_id, result
    assert completed.status == "completed"
    transitions = [
        (event.data.get("from_status"), event.data.get("to_status"))
        for event in completed.events
        if event.event_type == "run.state_changed"
    ]
    assert ("waiting_user", "queued") in transitions
    assert transitions.index(("waiting_user", "queued")) < max(
        index for index, transition in enumerate(transitions) if transition == ("queued", "running")
    )
    assert goal_answers(completed)[-1]["answer"] == "请按可售数量口径解释。"
    assert run_state_dimensions(completed)["verification_status"] == ("passed" if pre_receipt else "not_required")
    assert completed.metadata["_xiaox_queued_request"] == original_queue
    answer_key = canonical_digest({"turn_id": answer_context["turn_id"], "owner": waiting.user_id})
    assert completed.metadata["runtime_current_request_key"] == answer_key
    assert completed.metadata["runtime_requests"][answer_key]["state"] == "returned"
    assert delivery_receipt(completed, context["turn_id"]) == original_delivery
    assert answer_key not in completed.metadata["delivery_receipts"]
    with monkeypatch.context() as outage:
        outage.setattr(ConversationService, "save_turn", delivery_offline)
        with pytest.raises(OperationalError):
            persist_chat_turn(
                waiting.user_id,
                "请按可售数量口径解释。",
                answer_context,
                runtime_chat_payload(result),
            )
    with state.actor.factory() as db:
        rows = db.query(AIConversation).order_by(AIConversation.id).all()
        assert [row.id for row in rows] == ack["message_ids"]
        assert rows[1].content == "请确认库存解释采用哪个口径？"
    assert len(state.transports) == 2 and len(state.model_requests) == int(pre_receipt)
    assert state.queue.get(waiting.run_id).execution_count == 1
    assert queued_delivery_status(completed) == "pending"
    assert run_state_dimensions(completed)["delivery_status"] == "pending"

    # A late whole-run save and a replay of the old request cannot move admission back.
    waiting.add_event("run.observed", "late observer")
    with pytest.raises(
        ValueError, match="active time accounting requires the original host transaction"
    ):
        state.repository.save(waiting)
    deduplicated = gateway.run_runtime_task(
        run_id=waiting.run_id,
        task="解释库存含义",
        system_prompt="回答问题",
        runtime_context=context,
        completion_mode="reply",
        start_queued=True,
    )
    assert deduplicated["deduplicated"] is True
    completed = state.repository.get(waiting.run_id)
    assert completed.metadata["runtime_current_request_key"] == answer_key
    assert queued_delivery_status(completed) == "pending"

    # Legacy multi-turn rows remain ambiguous even if both rendered outcomes match.
    legacy = copy.deepcopy(completed)
    legacy.metadata.pop("runtime_current_request_key")
    assert queued_delivery_status(legacy) != "delivered"
    original_result = legacy.metadata["runtime_requests"][original_queue["request_key"]]["result"]
    legacy.metadata["runtime_requests"][answer_key]["result"] = copy.deepcopy(original_result)
    legacy.final_output["xiaox_result"] = copy.deepcopy(original_result)
    assert queued_delivery_status(legacy) != "delivered"
    for key in (None, "missing-request", original_queue["request_key"]):
        invalid = copy.deepcopy(completed)
        invalid.metadata["runtime_current_request_key"] = key
        assert queued_delivery_status(invalid) != "delivered"
    admitted = copy.deepcopy(completed)
    admitted.metadata["runtime_requests"][answer_key]["state"] = "admitted"
    assert queued_delivery_status(admitted) != "delivered"

    with monkeypatch.context() as lost_ack:
        if lose_delivery_ack:
            lost_ack.setattr(
                queued_chat_delivery, "record_queued_chat_delivery", lambda *a, **k: None
            )
        saved = persist_chat_turn(
            waiting.user_id, "请按可售数量口径解释。", answer_context, runtime_chat_payload(result)
        )
    observed = state.repository.get(waiting.run_id)
    assert queued_delivery_status(observed) == ("pending" if lose_delivery_ack else "delivered")
    with state.actor.factory() as db:
        rows = db.query(AIConversation).order_by(AIConversation.id).all()
        assert [row.id for row in rows] == ack["message_ids"] + saved["message_ids"]
        assert rows[1].content == "请确认库存解释采用哪个口径？"
        assert rows[3].content == result["output"]
    # The existing recovery path reads the exact digest; no second message is written.
    assert not reconcile_queued_chat_reply(
        answer_context, answer_context["turn_id"], waiting.run_id
    )
    delivered = state.repository.get(waiting.run_id)
    assert_only_delivery_changed(delivered, completed)
    assert queued_delivery_status(delivered) == "delivered"
    assert run_state_dimensions(delivered)["delivery_status"] == "delivered"
    receipt = delivery_receipt(delivered, answer_context["turn_id"])
    assert receipt["result_digest"] == canonical_digest(
        completed.metadata["runtime_requests"][answer_key]["result"]
    )
    assert receipt["message_ids"] == [saved["message_ids"][1]]
    assert delivery_receipt(delivered, context["turn_id"]) == original_delivery
    assert len(state.transports) == 2 and len(state.model_requests) == int(pre_receipt)
    assert state.queue.get(waiting.run_id).execution_count == 1


def test_ordinary_save_cannot_inject_or_erase_current_request_identity():
    from app.application.agent_orchestrator.run_models import AgentRun
    from app.application.agent_orchestrator.run_repository import InMemoryAgentRunRepository

    repository = InMemoryAgentRunRepository()
    original = repository.save(AgentRun("owner", "original", status="running"))
    forged = copy.deepcopy(original)
    forged.metadata["runtime_current_request_key"] = "unadmitted"
    saved = repository.save(forged)
    assert "runtime_current_request_key" not in saved.metadata
    admitted = copy.deepcopy(saved)
    admitted.metadata["runtime_current_request_key"] = "admitted"
    assert repository.save_if_unchanged(admitted, saved)
    assert repository.save(original).metadata["runtime_current_request_key"] == "admitted"


@pytest.mark.parametrize("control", ["cancel", "pause"])
def test_control_after_answer_commit_prevents_synchronous_continuation(
    dynamic_chat_runtime, monkeypatch, control
):
    from app.domain.task_lifecycle.agent_runtime_contract import goal_answers
    from app.infrastructure.xiaox.binding import XiaoxBindingStore

    state = dynamic_chat_runtime
    state.inventory_kind = "reply"
    state.script = lambda binding, text: state.bridge.invoke(
        state.token, "request_input", {"question": "请确认库存解释采用哪个口径？"}
    )["question"]
    context, queued, _ = queue_chat(state, monkeypatch)
    waiting = state.drain(queued["run_id"])
    assert waiting.status == "waiting_user" and len(state.transports) == 1
    original_update = XiaoxBindingStore.update
    commands = []

    def update_then_control(store, run_id, mutation, **kwargs):
        binding = original_update(store, run_id, mutation, **kwargs)
        if run_id == waiting.run_id and not commands and goal_answers(binding.run):
            # The answer is durable, but the next queued checkpoint is not yet
            # admitted. A real SQL control command wins this exact interleaving.
            commands.append(
                state.repository.request_task_control(run_id, control, requested_by=waiting.user_id)
            )
        return binding

    monkeypatch.setattr(XiaoxBindingStore, "update", update_then_control)
    result = gateway.run_runtime_task(
        run_id=waiting.run_id,
        task="请按可售数量口径解释。",
        system_prompt="回答问题",
        runtime_context={**context, "turn_id": f"answer-before-{control}"},
        completion_mode="reply",
        answer_to_waiting_input=True,
    )
    stopped = state.repository.get(waiting.run_id)
    assert len(commands) == 1 and goal_answers(stopped)
    assert (
        stopped.status
        == result["execution_state"]
        == ("cancelled" if control == "cancel" else "paused")
    )
    assert not result["ok"]
    assert len(state.transports) == 1
    assert state.model_requests == [] and state.receipts == []
    assert not any(event.event_type == "runtime.continuation.queued" for event in stopped.events)
    assert state.queue.get(waiting.run_id).execution_count == 1


@pytest.mark.parametrize(
    "pending,result_flag",
    [("waiting_approval", "pending_approval"), ("unknown", "reconciliation_required")],
)
def test_answer_cannot_bypass_an_original_unsettled_receipt(setup_runtime, pending, result_flag):
    invoke, _ = setup_runtime
    question = {"question": "原任务补充信息"}
    store = Store(
        rows=[receipt(status=pending, verified=False, success=False)],
        metadata={
            "generation": 1,
            "coordinator_active": False,
            "runtime_status": "completed",
            "waiting_input": question,
        },
    )
    store.run.status = "waiting_user"
    original_rows = copy.deepcopy(store.rows)
    transport = Transport(store)
    result = asyncio.run(invoke(store, transport, answer_to_waiting_input=True))
    assert not result["ok"]
    assert result.get(result_flag) is True
    assert "create" not in store.log and transport.config is None
    assert store.run.status == "waiting_user"
    assert store.run.metadata["xiaox_runtime"]["waiting_input"] == question
    assert store.rows == original_rows
    assert not any(event.event_type == "runtime.continuation.queued" for event in store.run.events)


@pytest.mark.parametrize("changed", [False, True])
def test_same_text_repair_requires_current_complete_public_result(changed):
    from app.application.agent_orchestrator.run_models import AgentRun
    from app.application.ai_chat.queued_chat_delivery import queued_delivery_result
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

    run = AgentRun("owner", "original task", status="completed")
    original_key = canonical_digest({"turn_id": "original", "owner": run.user_id})
    repair_key = canonical_digest({"turn_id": "repair", "owner": run.user_id})
    original = {"run_id": run.run_id, "ok": False, "execution_state": "blocked"}
    repair = {
        "run_id": run.run_id,
        "ok": True,
        "execution_state": "completed",
        "output": "same text",
        "business_completed": True,
    }
    run.final_output["xiaox_result"] = {**repair, "business_completed": not changed}
    run.metadata.update(
        _xiaox_input_data={},
        runtime_current_request_key=repair_key,
        _xiaox_queued_request={
            "request_key": repair_key,
            "task": run.message,
            "input_data": {},
            "answer_to_waiting_input": False,
        },
        runtime_requests={
            original_key: {"turn_id": "original", "state": "returned", "result": original},
            repair_key: {"turn_id": "repair", "state": "returned", "result": repair},
        },
    )
    assert queued_delivery_result(run, "original") == (
        (original, False) if changed else (repair, True)
    )


@pytest.mark.parametrize("delivery_state", ["pending", "failed", "delivered"])
def test_verified_child_receipt_continuation_repairs_original_turn(delivery_state):
    from app.application.agent_orchestrator.run_models import AgentRun
    from app.application.ai_chat.queued_chat_delivery import (
        queued_delivery_result,
        queued_delivery_status,
    )
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

    run = AgentRun("owner", "生成一份今日经营分析 Word 报告", status="completed")
    original_key = canonical_digest({"turn_id": "original", "owner": run.user_id})
    continuation_key = "receipt_" + "a" * 64
    original = {"run_id": run.run_id, "ok": False, "execution_state": "waiting_user"}
    completion = {
        "run_id": run.run_id,
        "ok": True,
        "execution_state": "completed",
        "output": "报告已生成，下载链接见附件。",
        "business_completed": True,
    }
    run.final_output["xiaox_result"] = completion
    run.metadata.update(
        _xiaox_input_data={},
        runtime_current_request_key=continuation_key,
        _xiaox_queued_request={
            "request_key": continuation_key,
            "task": run.message + "\n\n【子任务最新回执】\n- generate_office_document / execute：completed",
            "input_data": {},
            "answer_to_waiting_input": False,
        },
        runtime_requests={
            original_key: {"turn_id": "original", "state": "returned", "result": original},
            continuation_key: {
                "source": "verified_child_receipts",
                "state": "returned",
                "result": completion,
            },
        },
    )
    assert queued_delivery_result(run, "original") == (completion, True)
    unrelated = copy.deepcopy(run)
    unrelated.metadata["_xiaox_queued_request"]["task"] = "另一项无关任务"
    assert queued_delivery_result(unrelated, "original") == (original, False)

    scope = {
        "user_id": run.user_id,
        "tenant_id": "tenant",
        "mod_id": "mod",
        "session_id": "session",
        "conversation_revision": 1,
    }
    run.metadata.update(
        runtime_type="xiaox",
        runtime_context={
            "turn_id": "original",
            "tenant_id": "tenant",
            "mod_id": "mod",
            "session_id": "session",
            "_conversation_revision": 1,
        },
        delivery_receipts={
            original_key: {
                "run_id": run.run_id,
                "turn_id": "original",
                "scope": scope,
                "result_digest": canonical_digest(completion),
                "state": delivery_state,
                "message_ids": [7] if delivery_state == "delivered" else [],
            },
        },
    )
    before = copy.deepcopy(run.to_dict())
    for _ in range(2):
        assert queued_delivery_status(run) == delivery_state
    assert run.to_dict() == before

    # A repaired result is not itself evidence of delivery.
    for field, value in (
        ("result_digest", canonical_digest(original)),
        ("scope", {**scope, "tenant_id": "other"}),
        ("scope", {**scope, "conversation_revision": True}),
        ("message_ids", []),
    ):
        invalid = copy.deepcopy(run)
        invalid.metadata["delivery_receipts"][original_key][field] = value
        expected = (
            delivery_state
            if field == "message_ids" and delivery_state != "delivered"
            else "pending"
        )
        assert queued_delivery_status(invalid) == expected

    for key in (None, "unknown", original_key):
        invalid = copy.deepcopy(run)
        invalid.metadata["runtime_current_request_key"] = key
        assert queued_delivery_status(invalid) != "delivered"
    legacy = copy.deepcopy(run)
    legacy.metadata.pop("runtime_current_request_key")
    assert queued_delivery_status(legacy) != "delivered"
    for field, value in (("source", "unverified"), ("state", "admitted")):
        invalid = copy.deepcopy(run)
        invalid.metadata["runtime_requests"][continuation_key][field] = value
        assert queued_delivery_status(invalid) is None
    unrelated = copy.deepcopy(run)
    unrelated.metadata["_xiaox_queued_request"]["task"] = "另一项无关任务"
    assert queued_delivery_status(unrelated) is None


@pytest.mark.parametrize(
    "context, expected_session",
    [
        ({"session_id": "s", "_conversation_revision": 1}, "s"),
        ({"conversation_id": "s", "_conversation_revision": 0}, "s"),
        ({"session_id": "s", "conversation_id": "s", "_conversation_revision": 1}, "s"),
        ({"session_id": "s", "conversation_id": "other", "_conversation_revision": 1}, None),
        ({"session_id": "s", "_conversation_revision": True}, None),
        ({"session_id": "s", "_conversation_revision": "1"}, None),
        ({"_conversation_revision": 1}, None),
        (["malformed"], None),
    ],
)
def test_delivery_scope_projection_preserves_saved_identity(context, expected_session):
    from app.application.agent_orchestrator.run_models import AgentRun
    from app.application.ai_chat.chat_delivery_validation import _delivery_scope
    from app.application.ai_chat.queued_chat_delivery import _delivery_scope as delivery_scope

    run = AgentRun("owner", "task")
    run.metadata["runtime_context"] = context
    before = copy.deepcopy(run.to_dict())
    assert delivery_scope is _delivery_scope
    expected = (
        {
            "user_id": "owner",
            "tenant_id": "",
            "mod_id": "",
            "session_id": expected_session,
            "conversation_revision": context["_conversation_revision"],
        }
        if expected_session is not None
        else None
    )
    assert delivery_scope(run) == expected
    assert run.to_dict() == before
