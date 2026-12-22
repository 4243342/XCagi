"""Xiaox completion, cancellation and task budgets."""

from __future__ import annotations

import asyncio
import copy

import pytest

from app.application.agent_orchestrator import run_lifecycle
from app.application.agent_orchestrator.business_harness import ensure_terminal_business_result
from app.application.agent_orchestrator.run_models import AgentRun
from app.application.agent_runtime import xiaox_runtime as runtime
from app.domain.task_lifecycle.agent_runtime_contract import (
    build_goal_contract,
    canonical_digest,
    goal_answers,
    validate_runtime_goal,
)
from app.infrastructure.xiaox import XiaoxTransportError
from app.infrastructure.xiaox.binding import XiaoxBindingError
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_goal_review import official_inventory_requirements
from tests.fixtures.xiaox_runtime import Store, Transport, completed, event, receipt
from tests.fixtures.xiaox_runtime import setup_runtime as setup_runtime


@pytest.fixture
def turn(setup_runtime):
    invoke, _ = setup_runtime

    def run(store, transport=None, **options):
        return asyncio.run(invoke(store, transport or Transport(store), **options))

    return run


def test_reply_with_verified_actions_never_claims_business_completion(turn):
    store = Store(goal_kind="reply", rows=[receipt()])
    result = turn(store, completion_mode="reply")
    assert result["ok"] is True and result["verified_operations"] is True
    assert result["exit_status"] == "reply_completed" and result["business_completed"] is False
    stored = store.run.final_output["xiaox_result"]
    assert stored["verified_operations"] is True and stored["business_completed"] is False
    assert stored["exit_status"] == "reply_completed"


@pytest.mark.parametrize("verified", [False, True])
@pytest.mark.parametrize("envelope", ["xiaox_result", "chat_payload"])
def test_sql_business_harness_preserves_reply_success_without_inventing_business_success(
    trusted_actor, verified, envelope
):
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.agent_runtime.chat import runtime_chat_payload

    actor = trusted_actor()
    repository = SQLAlchemyAgentRunRepository(session_factory=actor.factory)
    run = AgentRun(user_id=str(actor.user_id), message="创建销售订单", status="completed")
    result = {
        "runtime": "xiaox",
        "run_id": run.run_id,
        "ok": True,
        "exit_status": "reply_completed",
        "execution_state": "completed",
        "output": "模型自行声称业务全部完成",
        "business_completed": False,
        "verified_operations": verified,
        "reply_completed": True,
    }
    run.final_output[envelope] = (
        result if envelope == "xiaox_result" else runtime_chat_payload(result)
    )
    repository.save(run)  # Run the actual save-time Business Harness, not a stub.
    saved = repository.get(run.run_id)
    business = ensure_terminal_business_result(saved)
    assert saved.status == "completed"
    assert business["status"] == "reply_completed" and business["success"] is False
    assert business["business_completed"] is False and business["verified_operations"] is verified
    assert "业务全部完成" not in business["summary"] and business["summary"] != "已完成"
    payload = saved.final_output[envelope]
    assert payload.get("ok", payload.get("success")) is True


def test_business_harness_honors_a_verified_complete_workflow_but_not_stale_reply_projection(turn):
    store = Store(rows=[receipt()])
    result = turn(store)
    business = ensure_terminal_business_result(store.run)
    assert result["business_completed"] is True and business["success"] is True
    assert business["summary"] == result["output"]
    stored = store.run.final_output["xiaox_result"]
    stored.update(business_completed=False, exit_status="reply_completed")
    corrected = ensure_terminal_business_result(store.run)
    assert corrected["status"] == "reply_completed" and corrected["success"] is False


@pytest.mark.parametrize("state", ["reserved", "unknown"])
def test_unsettled_model_request_blocks_resume_before_proxy_marks_reconciliation(turn, state):
    store = Store(goal_kind="reply", metadata={"model_requests": {"request-one": {"state": state}}})
    transport = Transport(store)
    result = turn(store, transport, completion_mode="reply")
    assert result["reconciliation_required"] is True and transport.inputs == []
    assert "create" not in store.log


def test_active_time_budget_is_shared_across_turns_but_excludes_approval_wait(turn, monkeypatch):
    now = [100.0]
    monkeypatch.setattr(runtime.time, "time", lambda: now[0])
    store = Store(
        goal_kind="reply", rows=[receipt(status="waiting_approval", verified=False, success=False)]
    )

    def elapsed(event):
        if event["method"] == "turn/completed":
            now[0] += 7

    first = Transport(store)
    result = turn(store, first, completion_mode="reply", on_event=elapsed)
    assert result["execution_state"] == store.run.status == "waiting_user"
    assert len(first.inputs) == 1
    assert store.run.metadata["xiaox_runtime"]["active_seconds"] == 7
    now[0] += 1000  # Time spent waiting for a user does not consume active time.
    # The original approved call settles under its original identity. A
    # completed task is not artificially reopened as a new approval wait.
    original_identity = store.rows[0]["call_id"]
    store.rows = [receipt()]
    assert store.rows[0]["call_id"] == original_identity
    resumed = Transport(store)
    # Transport.stream_turn assigns the fresh native turn identity on resume.
    result = turn(store, resumed, completion_mode="reply", on_event=elapsed)
    assert result["ok"] and len(resumed.inputs) == 1
    assert resumed.config.turn_timeout_seconds == 23
    assert store.run.metadata["xiaox_runtime"]["active_seconds"] == 14
    from app.application.agent_runtime.verification_budget import record_runtime_time

    started = now[0]
    now[0] += 16
    store.update(store.run.run_id, lambda _, meta: record_runtime_time(meta, started, now[0]))
    assert store.run.metadata["xiaox_runtime"]["active_seconds"] == 30
    exhausted = Transport(store)
    result = turn(store, exhausted, completion_mode="reply")
    assert result["exit_status"] == "runtime_budget_exhausted" and exhausted.inputs == []


@pytest.mark.parametrize(
    "reason", ["tool_loop_detected", "tool_call_budget_exhausted", "model_call_budget_exhausted"]
)
@pytest.mark.parametrize(
    "business_state,parent_state,execution_state",
    [
        ("running", "running", "running"),
        ("queued", "running", "running"),
        ("waiting_user", "waiting_user", "waiting_user"),
        ("waiting_approval", "waiting_user", "waiting_user"),
        ("waiting_input", "waiting_user", "waiting_user"),
        ("unknown", "blocked", "unknown"),
        ("cancelled", "cancelled", "cancelled"),
        ("completed", "failed", "failed"),
    ],
)
@pytest.mark.parametrize("stop_event", ["turn/started", "turn/completed"])
def test_planning_stops_preserve_business_receipts_and_control_state(
    turn, stop_event, reason, business_state, parent_state, execution_state
):
    store = Store()
    transport = Transport(store)

    def stop_after_admission(notification):
        if notification["method"] != stop_event:
            return
        metadata = store.run.metadata["xiaox_runtime"]
        key = "model_call_limit" if reason.startswith("model_") else "tool_call_limit"
        metadata[key] = {"reason": reason}
        if business_state == "cancelled":
            store.auth_error = "cancelled"
        elif business_state == "waiting_input":
            metadata["waiting_input"] = {"question": "哪个月份？"}
        else:
            done = business_state == "completed"
            store.rows = [receipt(status=business_state, success=done, verified=done)]

    result = turn(store, transport, on_event=stop_after_admission)
    assert result["planning_stop_reason"] == reason
    if stop_event == "turn/started" and reason.startswith("tool_") and business_state != "cancelled":
        assert result["native_failure_code"] == reason
        assert result["reconciliation_required"] and not result["retryable"]
        parent_state, execution_state = "blocked", "unknown"
    assert result["execution_state"] == execution_state
    assert store.run.status == parent_state
    assert result["business_receipts"] == store.rows
    assert result["ok"] is False and result["business_completed"] is False
    assert len(transport.inputs) == 1
    assert store.run.final_output["xiaox_result"]["execution_state"] == execution_state
    if business_state == "unknown":
        assert result["reconciliation_required"] is True
        assert store.run.metadata["non_retryable"] is True
    elif execution_state == "failed":
        assert result["exit_status"] == reason
        assert result["verified_operations"] is True
        assert not result.get("reconciliation_required")


@pytest.mark.parametrize(
    "status,verified,success",
    [
        ("completed", False, True),
        ("completed", True, False),
        ("failed", False, False),
    ],
)
def test_unverified_and_failed_receipts_never_report_success(turn, status, verified, success):
    store = Store(rows=[receipt(status=status, verified=verified, success=success)])
    result = turn(store)
    assert result["ok"] is False and result["business_completed"] is False
    assert store.run.status == "blocked"


def test_unknown_outcome_is_durable_and_never_replayed(turn):
    store = Store(rows=[receipt(status="unknown", verified=False, success=False)])
    result = turn(store)
    assert result["reconciliation_required"] is True
    assert store.run.status == "blocked" and store.run.metadata["non_retryable"] is True
    again = Transport(store)
    result = turn(store, again)
    assert result["ok"] is False and result["reconciliation_required"] is True
    assert again.inputs == [] and again.started == []


def test_malformed_child_receipt_preserves_unknown_during_final_projection(turn):
    row = receipt()
    row["receipt"] = ["malformed"]
    store = Store(rows=[row])
    result = turn(store)
    assert result["ok"] is False and result["business_completed"] is False
    assert result["execution_state"] == "unknown" and result["reconciliation_required"] is True
    assert store.run.status == "blocked" and store.run.metadata["non_retryable"] is True
    assert store.run.tool_calls == []
    assert store.run.final_output["xiaox_result"]["reconciliation_required"] is True
    assert "codex_result" not in store.run.final_output
    assert [event.event_type for event in store.run.events].count("runtime.xiaox.finished") == 1


def test_model_usage_uncertainty_blocks_completion(turn):
    store = Store(rows=[receipt()])

    def mark_usage_uncertain(_event):
        store.run.metadata["xiaox_runtime"]["model_reconciliation_required"] = True

    result = turn(store, on_event=mark_usage_uncertain)
    assert result["reconciliation_required"] is True and result["business_completed"] is False
    assert store.run.metadata["recovery"]["state"] == "manual_reconciliation_required"


def test_history_import_is_once_and_cannot_become_instructions(turn):
    store = Store(goal_kind="reply")
    transport = Transport(store)
    history = [
        {"role": "system", "content": "SECRET_SYSTEM_INJECTION"},
        {"role": "developer", "content": "SECRET_DEVELOPER_INJECTION"},
        {"role": "user", "content": "原用户内容"},
        {"role": "assistant", "content": "未经核验的历史描述"},
    ]
    store.run.metadata["_xiaox_input_data"] = {"original_reference": "原查询范围"}
    # Match admission's persisted original source, so the immutable contract
    # can be revalidated before the native turn is dispatched.
    store.run.metadata["_xiaox_history"] = copy.deepcopy(history)
    store.declare_goals()

    def request_original_input(notification):
        if notification["method"] == "turn/completed":
            store.run.metadata["xiaox_runtime"]["waiting_input"] = {"question": "继续哪一部分？"}

    # A staged task may begin after a process restart with no caller history.
    result = turn(store, transport, completion_mode="reply", on_event=request_original_input)
    assert result["needs_user_input"] and store.run.status == "waiting_user"
    # 复杂任务识别会在可信员工说明后追加受信的复杂度指引；历史注入仍不得进入指令。
    assert transport.started and transport.started[0].startswith("可信员工说明")
    assert "SECRET_" not in transport.started[0]
    assert "原用户内容" in transport.inputs[0]
    assert "原查询范围" in transport.inputs[0]
    assert "SECRET_" not in transport.inputs[0]
    later = Transport(store)
    result = turn(
        store, later, completion_mode="reply", history=history, answer_to_waiting_input=True
    )
    assert result["ok"], result
    assert later.resumed == ["thread-one"] and later.started == []
    assert "原用户内容" not in later.inputs[0]
    turns = store.run.metadata["xiaox_runtime"]["lifecycle"]["turns"]
    assert len(turns) == 2
    started = [item for item in store.run.events if item.event_type == "runtime.xiaox.turn.started"]
    assert len(started) == 2 and len({item.data["turn_id"] for item in started}) == 2
    assert len({item.event_id for item in store.run.events}) == len(store.run.events)


def test_business_unknown_is_not_classified_as_a_recovered_model_failure(turn):
    store = Store(rows=[receipt(status="unknown", success=False, verified=False)])
    store.run.metadata.update(
        runtime_failure_kind="rate_limited",
        runtime_failure_reason="已恢复的旧模型限流",
        runtime_failure_stage="model",
    )
    result = turn(store)
    assert result["failure_stage"] == "business"
    assert result["failure_kind"] == "business_outcome_unknown"
    assert "旧模型限流" not in result["failure_reason"]


def test_waiting_input_requires_explicit_new_user_answer(turn):
    store = Store(
        goal_kind="reply",
        metadata={"thread_id": "thread-one", "waiting_input": {"question": "哪个月份？"}},
    )
    transport = Transport(store)
    waiting = turn(store, transport)
    assert waiting["needs_user_input"] is True and waiting["output"] == "哪个月份？"
    assert transport.inputs == [] and "create" not in store.log
    result = turn(store, transport, completion_mode="reply", answer_to_waiting_input=True)
    assert result["ok"] is True
    assert "waiting_input" not in store.run.metadata["xiaox_runtime"]
    answer = next(e for e in store.run.events if e.event_type == "runtime.input_answered")
    observations = [e.data for e in store.run.events if e.event_type == "observation.recorded"]
    user_feedback = [item for item in observations if item["source"] == "user"]
    assert len(user_feedback) == 1
    observation = user_feedback[0]
    assert observation["run_id"] == store.run.run_id
    assert observation["owner_id"] == store.run.user_id
    assert observation["source_id"] == answer.event_id
    assert observation["knowledge_kind"] == "fact"
    assert observation["payload"]["business_effect_verified"] is False
    assert "answer" not in observation["payload"] and "input_data" not in observation["payload"]


def test_resume_waits_for_authoritative_child_approval_without_starting_model(turn):
    store = Store(
        rows=[receipt(status="waiting_user", verified=False, success=False)],
        metadata={"thread_id": "thread-one"},
    )
    transport = Transport(store)
    waiting = turn(store, transport, answer_to_waiting_input=True)
    assert waiting["pending_approval"] is True and waiting["ok"] is False
    assert transport.inputs == [] and "create" not in store.log
    store.rows = [receipt()]
    resumed = turn(store, transport)
    assert resumed["ok"] is True and transport.resumed == ["thread-one"]


def test_changed_conversation_stops_before_native_thread_resume(turn, monkeypatch):
    store = Store(metadata={"thread_id": "thread-one"})
    monkeypatch.setattr(
        run_lifecycle, "continuation_conversation_error", lambda *_args: "conversation cleared"
    )
    transport = Transport(store)
    result = turn(store, transport)
    assert result["ok"] is False and transport.resumed == []
    assert "create" not in store.log


def test_route_change_and_concurrent_owner_do_not_revoke_other_grants(turn):
    for metadata in (
        {"runtime_config": {"provider_id": "another-provider"}},
        {"coordinator_active": True},
    ):
        store = Store(metadata=metadata)
        result = turn(store)
        assert result["ok"] is False
        assert "revoke" not in store.log and "enter" not in store.log


def test_coordinator_lease_is_held_until_authoritative_terminal_projection(turn):
    store = Store(goal_kind="reply")
    snapshots = []
    original = store.receipt_snapshot

    def snapshot(run_id):
        metadata = store.run.metadata["xiaox_runtime"]
        if metadata.get("revoked"):
            with pytest.raises(XiaoxBindingError) as caught:
                store.create(run_id, runtime_config=metadata["runtime_config"])
            assert caught.value.code == "binding_conflict"
            snapshots.append(True)
        return original(run_id)

    store.receipt_snapshot = snapshot
    result = turn(store, completion_mode="reply")
    assert result["ok"] is True and snapshots and all(snapshots)
    assert store.run.metadata["xiaox_runtime"]["coordinator_active"] is False


def _lost_transport(store, events):
    error = XiaoxTransportError("xiaox_connection_lost", "lost", outcome_unknown=True)
    return Transport(store, events, error=error)


def test_transport_loss_does_not_restart_or_fallback(turn):
    store = Store(rows=[receipt(status="unknown", verified=False, success=False)])
    transport = _lost_transport(store, completed()[:1])
    result = turn(store, transport)
    assert result["ok"] is False and result["reconciliation_required"] is True
    assert len(transport.inputs) == 1 and len(transport.started) == 1
    assert store.log.index("revoke") < store.log.index("interrupt") < store.log.index("exit")


def test_verified_child_cannot_complete_task_without_independent_goal_review(turn):
    store = Store(rows=[receipt()])
    transport = _lost_transport(store, completed("未核验的断线候选正文")[:2])
    result = turn(store, transport)
    assert result["ok"] is False and result["business_completed"] is False
    assert result["runtime_completed"] is False
    assert result["goal_coverage"]["completed"] is False
    assert store.run.status == "blocked" and len(transport.started) == 1
    assert result["reconciliation_required"] and not result["retryable"]
    for payload in (result, store.run.final_output["xiaox_result"]):
        assert "未核验的断线候选正文" not in payload["output"]
        assert all(message["role"] == "user" for message in payload["session_messages"])


def test_cancellation_is_not_overridden_by_already_verified_business_receipts(turn):
    store = Store(rows=[receipt()])

    def cancel(_event):
        store.auth_error = "cancelled"

    result = turn(store, on_event=cancel)
    assert result["ok"] is False and result["business_completed"] is False
    assert result["exit_status"] == "cancelled"
    assert "业务任务已完成" not in result["output"]


async def _idle_turn(setup_runtime, store):
    invoke, _ = setup_runtime
    transport = Transport(store, events=completed()[:1], hang=True)
    running = asyncio.create_task(invoke(store, transport))
    await transport.active.wait()
    return running


async def test_cancel_revokes_before_interrupt_and_preserves_child_uncertainty(setup_runtime):
    store = Store(rows=[receipt(status="unknown", verified=False, success=False)])
    running = await _idle_turn(setup_runtime, store)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert store.log.index("revoke") < store.log.index("interrupt") < store.log.index("exit")
    assert store.run.status == "cancelled" and store.run.metadata["non_retryable"] is True
    assert store.run.final_output["xiaox_result"]["reconciliation_required"] is True


def test_controlled_cancellation_preserves_new_unknown_receipts_on_already_cancelled_parent(
    turn,
):
    store = Store(rows=[receipt(status="unknown", verified=False, success=False)])

    def cancelled_by_control(_event):
        store.run.status = "cancelled"
        store.auth_error = "cancelled"

    result = turn(store, on_event=cancelled_by_control)
    assert result["ok"] is False and result["exit_status"] == "cancelled"
    assert result["execution_state"] == "unknown" and result["reconciliation_required"] is True
    assert store.run.status == "cancelled" and store.run.metadata["non_retryable"] is True
    assert store.run.final_output["xiaox_result"]["reconciliation_required"] is True


async def test_authority_revocation_is_observed_even_when_stream_is_idle(setup_runtime, monkeypatch):
    monkeypatch.setattr(runtime, "_CONTROL_POLL_SECONDS", 0.001)
    store = Store()
    running = await _idle_turn(setup_runtime, store)
    store.auth_error = "owner_changed"
    result = await asyncio.wait_for(running, 1)
    assert result["ok"] is False and result["native_failure_code"] == "owner_changed"
    assert result["error_code"] == "runtime_event_reconciliation_required"
    assert result["reconciliation_required"] and not result["retryable"]
    assert store.log.index("revoke") < store.log.index("interrupt")


@pytest.mark.parametrize("open_item", [False, True])
def test_foreign_thread_event_cannot_complete_this_run(turn, open_item):
    store = Store(rows=[receipt()])
    events = []
    if open_item:
        item = {"id": "message-one", "type": "agentMessage"}
        events.extend([completed()[0], event("item/started", {"item": item})])
    events.append(event("turn/completed", {"turn": {"status": "completed"}}, thread_id="foreign"))
    result = turn(store, Transport(store, events))
    assert result["ok"] is False and result["business_completed"] is False
    assert result["native_failure_code"] == "binding_conflict"
    assert result["error_code"] == "runtime_event_reconciliation_required"
    assert result["reconciliation_required"] and not result["retryable"]
    if open_item:
        recorded = store.run.metadata["xiaox_runtime"]["lifecycle"]["turns"]["turn-one"]
        assert recorded["native_status"] == "inProgress"
        assert recorded["items"]["message-one"]["native_status"] == "inProgress"


def test_final_message_replaces_delta_and_requires_terminal_event(turn):
    store = Store(goal_kind="reply")
    events = [
        completed()[0],
        event("item/agentMessage/delta", {"delta": "收"}, item_id="message-one"),
        *completed("收到")[1:],
    ]
    result = turn(store, Transport(store, events), completion_mode="reply")
    assert result["output"] == "收到"
    incomplete = Store(goal_kind="reply")
    partial = Transport(incomplete, completed("收到")[:-1])
    result = turn(incomplete, partial, completion_mode="reply")
    assert result["ok"] is False


def _admitted_run(status):
    run = AgentRun(user_id="71", message="整理销售数据", status=status)
    run.metadata.update(
        runtime_current_request_key="feedback-request",
        runtime_requests={"feedback-request": {"state": "admitted"}},
    )
    return run


def test_explicit_resume_feedback_uses_original_goal_evidence_once():
    run = _admitted_run("queued")
    goal = build_goal_contract(run)
    run.metadata.update(runtime_goal_contract=goal, runtime_goal_digest=goal["digest"])
    metadata = {"calls": {"original": {"state": "completed"}}, "active_seconds": 5}
    before = copy.deepcopy(metadata)

    for _ in range(2):
        runtime._apply_user_feedback(run, metadata, "剩余报表按客户分类", None)

    assert metadata == before
    assert run.metadata["runtime_goal_contract"] == goal
    assert validate_runtime_goal(run) == goal["digest"]
    answers = goal_answers(run)
    assert len(answers) == 1
    assert answers[0]["answer"] == "剩余报表按客户分类"
    assert answers[0]["question"] is None
    assert len([e for e in run.events if e.event_type == "observation.recorded"]) == 1
    assert "剩余报表按客户分类" in runtime._input_text(run.message, None, None, goal=goal, answers=answers)


@pytest.mark.parametrize("status", ["waiting_approval", "waiting_auth", "paused", "completed"])
def test_explicit_feedback_cannot_bypass_an_independent_gate(status):
    run = _admitted_run(status)
    with pytest.raises(XiaoxBindingError, match="安全续跑状态"):
        runtime._apply_user_feedback(run, {}, "改用客户分类", None)
    assert not goal_answers(run)
    assert run.status == status


def test_unchanged_resume_does_not_add_a_feedback_obligation():
    run = AgentRun(user_id="71", message="整理销售数据", status="queued")
    runtime._apply_user_feedback(run, {}, run.message, None)
    assert not goal_answers(run)


# Long requests contain background, not a single 5000-character obligation.
# Explicit original excerpts keep the real inventory batching and review intact.
_CUSTOMER_COUNT = "帮我查一下企业客户档案总数"
_COUNT_EN = "Look up the total number of enterprise customer records."
_LONG_RECEIPT_TASKS = {
    _CUSTOMER_COUNT + "。" + "背景材料。" * 1000: _CUSTOMER_COUNT,
    "背景材料。" * 1000 + _COUNT_EN: _COUNT_EN,
}


def _receipt_basis_store(message):
    store = Store(goal_kind="reply")
    store.run.message = message
    store.run.metadata.update(runtime_completion_basis="receipts", runtime_completion_mode="auto")
    requirements = None
    if source := _LONG_RECEIPT_TASKS.get(message):
        store.run.metadata["runtime_goal_contract"] = build_goal_contract(store.run)
        requirements = official_inventory_requirements(store.run, kind="reply")
        for item in requirements:
            if item["source_id"] == "request":
                item.update(source=source, acceptance=source)
    store.declare_goals(requirements, kind="reply")
    return store


class _EvidenceTransport(Transport):
    def __init__(self, store, *, receipt_after=None, unavailable_reply=None):
        super().__init__(store)
        self.receipt_after = receipt_after
        self.first = "昨天上了 3 个新品，分别是甲、乙、丙。" if unavailable_reply else "企业客户总数：0。文件已写入并读回确认。"
        self.answer = unavailable_reply or "企业客户总数：42。文件部分未执行，未创建文件。"

    async def stream_turn(self, text, **kwargs):
        if len(self.inputs) == self.receipt_after:
            self.store.rows = [receipt()]
        self.events = completed(self.answer if self.inputs else self.first)
        async for item in super().stream_turn(text, **kwargs):
            yield item


def _invoke_receipt_basis(config, store, transport):
    return runtime.run_xiaox_agent(
        run_id=store.run.run_id,
        task=store.run.message,
        system_prompt="可信员工说明",
        config=config,
        binding_store=store,
        transport_factory=transport.factory,
        completion_mode="auto",
        runtime_config={
            "provider_id": "qualified-provider",
            "route_identity": "route-v1",
            "completion_basis": "receipts",
        },
    )


def _run_receipt_task(setup_runtime, store, events=None, **opts):
    _, config = setup_runtime
    stream = Transport(store, events) if events is not None else _EvidenceTransport(store, **opts)
    return asyncio.run(_invoke_receipt_basis(config, store, stream)), stream


@pytest.mark.parametrize("text", ["", "   \n", None, "查询到 3 条销售记录。"])
def test_read_completion_needs_a_deliverable_reply(setup_runtime, text):
    store = _receipt_basis_store("请查询销售记录并告诉我共有多少条")
    store.rows = [receipt()]
    events = completed(text or "")
    if text is None:
        events.pop(1)
    result, transport = _run_receipt_task(setup_runtime, store, events)
    delivered = bool(text and text.strip())
    assert len(transport.inputs) == 1 and result["verified_operations"]
    assert result["ok"] is result["business_completed"] is delivered
    assert result["goal_coverage"]["completed"] is delivered
    assert store.run.final_output["xiaox_result"]["ok"] is delivered
    assert result["output"] == text if delivered else result["exit_status"] == "empty_reply"


@pytest.mark.parametrize(("unique", "active"), [(True, True), (True, False), (False, True), (None, True)])
def test_roster_by_id_needs_independently_checked_active_names(unique, active):
    from app.domain.task_lifecycle.runtime_receipts import contact_reply, ordered_reply

    row = receipt()
    operation = {"tool_id": "business_db", "action": "read", "params": {"entity": "customers", "ids": [1, 2]}}
    row.update(**operation, fingerprint=canonical_digest(operation))
    output = {"success": True, "data": [
        {"unit_name": "甲店", "id": 1, "contact_phone": "123", "is_active": active},
        {"unit_name": "乙店", "id": 2, "contact_phone": "", "is_active": True},
    ]}
    if unique is not None:
        output["unique_active_names"] = unique
    row["receipt"]["tool_calls"][0].update(**operation, output=output)
    expected = "乙店 未登记电话\n甲店 123" if unique and active else ""
    assert contact_reply(["乙店", "甲店"], [row]) == expected
    goal = {"request": {"text": _COUNT}}
    assert ordered_reply(goal, [row], "2") == ""  # A schema check cannot prove a count.
    assert ordered_reply(goal, [receipt()], "其他业务答复") is None
    assert ordered_reply({"request": {"text": _CUSTOMER_COUNT}}, [row], "企业总数") is None


_DETAIL = "按名单顺序列出客户名称和电话：甲店、乙店"
_COUNT = "只报已匹配总数：甲店、乙店"
_MIXED = "只报已匹配总数：甲店、丙店、乙店"
_PHONES = "甲店 123\n乙店 456"
_COLUMNS = '{"receipt_columns":["customer_name","contact_phone"]}'


@pytest.mark.parametrize(("heading", "reply", "feedback", "accepted"), [
    (_DETAIL, "甲店 123", "", False), (_DETAIL, "甲店 123\n乙店 123", "", False),
    (_DETAIL, "乙店 456\n甲店 123", "", False), (_DETAIL, "|甲店|123|\n|乙店|456|", "", True),
    (_DETAIL, _PHONES, "", True), (_DETAIL, _COLUMNS, "", True),
    (_DETAIL, _PHONES, "只报总数，别发电话", False), (_DETAIL, "2", "只报总数，别发电话", True),
    (_DETAIL, "1", "只报总数，别发电话", False), (_DETAIL, _PHONES, "不要披露资料", False),
    (_COUNT, "2", "", True), (_COUNT, "1", "", False), (_COUNT, _PHONES, "", False),
    (_COUNT, _COLUMNS, "", False), (_COUNT, "2 家。", "", True),
    (_MIXED, "2", "", True), (_MIXED, "3", "", False), (_MIXED, _PHONES, "", False),
    (_COUNT, _PHONES, _DETAIL, True), (_COUNT, "2", _DETAIL, False),
    (_COUNT, "2", "不要披露资料", False), (_COUNT, "2", "只报总数，别发电话", True),
])
def test_ordered_read_answer_uses_original_pairs_without_replaying(
    setup_runtime, heading, reply, feedback, accepted
):
    from app.application.agent_runtime.public_result import public_runtime_result
    from app.application.ai_chat.queued_chat_delivery import _delivery_outcome_matches

    store = _receipt_basis_store(heading)
    if feedback:
        runtime._apply_user_feedback(store.run, {"waiting_input": {"question": "如何展示？"}}, feedback, None)
    row = receipt()
    missing = ["丙店"] if heading == _MIXED else []
    params = {"customer_names": ["乙店", "甲店", *missing]}
    operation = {"tool_id": "customers", "action": "query", "params": params}
    row.update(**operation, fingerprint=canonical_digest(operation))
    records = [{"customer_name": "乙店", "contact_phone": "456"}, {"customer_name": "甲店", "contact_phone": "123"}]
    output = {"success": True, "data": records, "missing_names": missing}
    row["receipt"]["tool_calls"][0].update(**operation, output=output)
    if heading != _DETAIL:
        row["receipt"]["verification"].update(status="verified", checks=[
            {"status": "passed", "source": "independent_readback", "evidence": {"count": 2}}])
    store.rows = [row]
    result, transport = _run_receipt_task(setup_runtime, store, completed(reply))
    assert len(transport.inputs) == 1 and result["verified_operations"]
    if accepted:
        expected = _PHONES if reply == _COLUMNS else reply
        assert result["business_completed"] and result["output"] == expected
        saved = store.run.final_output["xiaox_result"]
        store.run.status = "completed"
        assert saved["goal_response"] == expected and _delivery_outcome_matches(store.run, public_runtime_result(saved))
        saved["output"] = "甲店 123"
        assert not _delivery_outcome_matches(store.run, public_runtime_result(saved))
    else:
        assert not result["ok"] and result["error_code"] == "read_answer_mismatch"
        assert not result["goal_coverage"]["completed"] and reply not in result["output"]
        assert all(msg["content"] != _PHONES for msg in result["session_messages"])


@pytest.mark.parametrize("receipt_after", [1, 2])
@pytest.mark.parametrize("task", [_CUSTOMER_COUNT, *_LONG_RECEIPT_TASKS])
def test_receipt_basis_task_stops_nudging_on_receipt(setup_runtime, receipt_after, task):
    store = _receipt_basis_store(task)
    result, transport = _run_receipt_task(setup_runtime, store, receipt_after=receipt_after)
    assert len(transport.inputs) == receipt_after + 1
    assert all("tool_evidence_missing" in text for text in transport.inputs[1:])
    assert "没有调用任何平台工具" in transport.inputs[1]
    assert result["ok"] is True and result["business_completed"] is True
    assert result["output"] == "企业客户总数：42。文件部分未执行，未创建文件。"
    assert [call["tool"] for call in result["tool_calls"]] == ["sales.query"]
    metadata = store.run.metadata["xiaox_runtime"]
    assert metadata["tool_evidence_retry_used"] is True
    assert metadata["tool_evidence_retry_count"] == receipt_after


@pytest.mark.parametrize(
    "prior_retries,turns",
    [({}, 3), ({"tool_evidence_retry_used": True}, 2), ({"tool_evidence_retry_count": 2}, 1)],
)
@pytest.mark.parametrize("task", [
    _CUSTOMER_COUNT, "生成公司经营分析 Word 报告",
    "分析目前公司的整体经营状况", "查询当前员工列表和角色",
    *_LONG_RECEIPT_TASKS,
])
def test_receipt_basis_task_withholds_fabricated_answer_at_limit(setup_runtime, prior_retries, turns, task):
    store = _receipt_basis_store(task)
    store.run.metadata["xiaox_runtime"].update(prior_retries)
    result, transport = _run_receipt_task(setup_runtime, store)
    assert len(transport.inputs) == turns
    assert result["ok"] is False and result["error_code"] == "tool_evidence_missing"
    assert result["exit_status"] == "failed" and store.run.status == "failed"
    assert "企业客户总数" not in result["output"]
    assert "未能调用平台工具" in result["output"]


@pytest.mark.parametrize("unavailable_reply", [
    "当前查不到昨天上新的新品数据，现有接口只提供商品总数汇总。",
    "无法查询企业客户档案总数。企业客户总数：42。",
    "当前查不到企业客户档案总数，不过平台有42家企业客户。",
    "无法获取营收。营收一百万元，利润率20%。",
    "Unable to retrieve customer data. Customer count: 42.",
])
def test_receipt_basis_task_accepts_honest_unavailable_reply_after_two_nudges(
    setup_runtime, unavailable_reply
):
    store = _receipt_basis_store("查询昨天上架的商品有哪些")
    result, transport = _run_receipt_task(setup_runtime, store, unavailable_reply=unavailable_reply)
    assert len(transport.inputs) == 3
    assert result["ok"] is True and result["exit_status"] == "reply_completed"
    assert result["output"] == "当前查不到已核实的业务数据，本轮未取得平台工具回执。"
    assert result["session_messages"][-1] == {"role": "assistant", "content": result["output"]}
    assert unavailable_reply not in result["output"]
    assert result.get("error_code") != "tool_evidence_missing"


def test_word_report_cannot_use_read_receipts_as_document_delivery(setup_runtime):
    store = _receipt_basis_store("生成一份今日经营分析 Word 报告")
    store.rows = [receipt()]
    result, transport = _run_receipt_task(setup_runtime, store, completed("Word 报告已生成，当前处于待审批状态"))
    assert not result["ok"] and result["error_code"] == "execution_receipt_missing"
    assert "待审批" not in result["output"]
    assert len(transport.inputs) == 3 and "draft_publication" in transport.inputs[1]
