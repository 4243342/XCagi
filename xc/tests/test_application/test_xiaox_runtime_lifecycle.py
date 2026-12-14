"""Native lifecycle facts must commit before host text and progress projections."""

from __future__ import annotations

import asyncio
import copy

import pytest

from app.application.agent_orchestrator.run_state_dimensions import run_state_dimensions
from app.infrastructure.xiaox import XiaoxTransportError
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_runtime import Store, Transport, completed, event
from tests.fixtures.xiaox_runtime import setup_runtime as setup_runtime


def test_repeated_lifecycle_events_publish_once_and_keep_terminal_item(setup_runtime):
    invoke, _ = setup_runtime
    store = Store(goal_kind="reply")
    start, message, finish = completed("已核对的答复")
    late_start = event(
        "item/started",
        {"item": {"id": "message-one", "type": "agentMessage", "text": ""}},
    )
    events = [start, copy.deepcopy(start), message, copy.deepcopy(message), late_start, finish]
    published = []
    result = asyncio.run(
        invoke(store, Transport(store, events), completion_mode="reply", on_event=published.append)
    )

    assert result["ok"] is True and result["output"] == "已核对的答复"
    assert [row["method"] for row in published] == [
        "turn/started",
        "item/completed",
        "turn/completed",
    ]
    native_events = [
        row
        for row in store.run.events
        if row.event_type
        in {
            "runtime.xiaox.turn.started",
            "runtime.xiaox.item.completed",
            "runtime.xiaox.turn.completed",
        }
    ]
    assert len(native_events) == 3
    assert len(result["trajectory"]) == 3
    assert all(
        row["turn_id"] == "turn-one" and row["host_attempt"] == 1 for row in result["trajectory"]
    )
    assert "已核对的答复" not in repr(native_events)


def test_conflicting_item_completion_cannot_replace_original_candidate(setup_runtime):
    invoke, _ = setup_runtime
    store = Store(goal_kind="reply")
    start, original, finish = completed("原始答复")
    conflicting = copy.deepcopy(original)
    conflicting["payload"]["item"]["text"] = "另一任务的伪造答复"
    published = []
    result = asyncio.run(
        invoke(
            store,
            Transport(store, [start, original, conflicting, finish]),
            completion_mode="reply",
            on_event=published.append,
        )
    )

    assert result["ok"] is False and result["reply_completed"] is False
    assert result["retryable"] is False
    assert result["reconciliation_required"] is True
    assert result["native_failure_code"] == "runtime_event_conflict"
    assert "另一任务的伪造答复" not in result["output"]
    assert [row["method"] for row in published] == ["turn/started", "item/completed"]
    assert (
        len([row for row in store.run.events if row.event_type == "runtime.xiaox.item.completed"])
        == 1
    )
    assert "runtime_goal_verification" not in store.run.metadata


@pytest.mark.parametrize("identity", ["threadId", "turnId", "itemId"])
def test_inner_event_identity_cannot_override_the_authenticated_envelope(setup_runtime, identity):
    invoke, _ = setup_runtime
    store = Store(goal_kind="reply")
    start, message, finish = completed("不能交付的跨身份答复")
    message["payload"][identity] = "foreign"
    result = asyncio.run(
        invoke(store, Transport(store, [start, message, finish]), completion_mode="reply")
    )

    assert result["ok"] is False and result["reply_completed"] is False
    assert not any(row.event_type == "runtime.xiaox.item.completed" for row in store.run.events)
    assert "不能交付的跨身份答复" not in result["output"]
    assert result["retryable"] is False


def test_identical_unsequenced_text_deltas_are_not_mistaken_for_duplicate_events(setup_runtime):
    invoke, _ = setup_runtime
    store = Store(goal_kind="reply")
    start, message, finish = completed("哈哈")
    delta = event("item/agentMessage/delta", {"delta": "哈"}, item_id="message-one")
    result = asyncio.run(
        invoke(
            store,
            Transport(store, [start, delta, copy.deepcopy(delta), message, finish]),
            completion_mode="reply",
        )
    )

    assert result["ok"] is True and result["output"] == "哈哈"
    assert len(result["trajectory"]) == 3


@pytest.mark.parametrize("with_item_start", [False, True])
def test_completed_turn_cannot_publish_delta_without_item_completion(setup_runtime, with_item_start):
    invoke, _ = setup_runtime
    store = Store(goal_kind="reply")
    start, _, finish = completed()
    events = [start]
    if with_item_start:
        events.append(
            event("item/started", {"item": {"id": "message-one", "type": "agentMessage"}})
        )
    events.extend(
        [event("item/agentMessage/delta", {"delta": "未经核验的正文"}, item_id="message-one"), finish]
    )
    transport = Transport(store, events)
    result = asyncio.run(invoke(store, transport, completion_mode="reply"))

    assert not result["ok"] and not result["reply_completed"] and not result["runtime_completed"]
    assert result["error_code"] == "runtime_event_reconciliation_required"
    assert result["reconciliation_required"] and not result["retryable"]
    assert store.run.status == "blocked" and len(transport.started) == 1
    assert "未经核验的正文" not in result["output"]
    assert "未经核验的正文" not in store.run.final_output["xiaox_result"]["output"]
    assert any(row.event_type == "runtime.xiaox.turn.completed" for row in store.run.events)
    assert not any(row.event_type == "runtime.xiaox.item.completed" for row in store.run.events)
    exit_event = next(row for row in store.run.events if row.event_type == "runtime.xiaox.finished")
    assert exit_event.data["native_terminal_observed"] is True
    assert exit_event.data["native_item_completion_missing"] is True


def test_missing_native_end_never_publishes_partial_message(setup_runtime):
    invoke, _ = setup_runtime
    store = Store(goal_kind="reply")
    start = completed()[0]
    message = event("item/started", {"item": {"id": "message-one", "type": "agentMessage"}})
    delta = event("item/agentMessage/delta", {"delta": "未核验的部分答复"}, item_id="message-one")
    transport = Transport(store, [start, message, delta])

    async def bounded():
        return await asyncio.wait_for(
            invoke(store, transport, completion_mode="reply"), timeout=5
        )

    result = asyncio.run(bounded())
    assert not result["ok"] and not result["reply_completed"]
    assert result["execution_state"] == "unknown"
    assert store.run.status == "blocked"
    assert store.run.metadata["xiaox_runtime"]["revoked"] is True
    assert store.run.metadata["xiaox_runtime"]["coordinator_active"] is False
    assert len(transport.inputs) == 1
    assert "exit" in store.log
    assert result["error_code"] == "runtime_event_reconciliation_required"
    assert result["reconciliation_required"] and not result["retryable"]
    assert "未核验的部分答复" not in result["output"]
    assert not any(row.event_type == "runtime.xiaox.turn.completed" for row in store.run.events)
    exit_event = next(row for row in store.run.events if row.event_type == "runtime.xiaox.finished")
    assert exit_event.data["native_terminal_observed"] is False
    metadata = store.run.metadata["xiaox_runtime"]
    turn = metadata["lifecycle"]["turns"]["turn-one"]
    assert turn["state"] == "interrupted" and turn["native_status"] == "inProgress"
    assert turn["items"]["message-one"]["state"] == "interrupted"
    assert turn["items"]["message-one"]["native_status"] == "inProgress"
    from app.infrastructure.xiaox.lifecycle import native_attempt_unsettled

    assert native_attempt_unsettled(metadata)
    assert any(row.event_type == "runtime.xiaox.attempt.interrupted" for row in store.run.events)


def test_completed_turn_with_open_message_requires_original_readback(setup_runtime):
    invoke, _ = setup_runtime
    store = Store(goal_kind="reply")
    start, _, finish = completed()
    message = event("item/started", {"item": {"id": "message-one", "type": "agentMessage"}})
    result = asyncio.run(invoke(store, Transport(store, [start, message, finish]), completion_mode="reply"))
    assert not result["ok"] and not result["reply_completed"]
    assert result["error_code"] == "runtime_event_reconciliation_required"
    assert result["reconciliation_required"] and not result["retryable"]


@pytest.mark.parametrize("started", [False, True])
@pytest.mark.parametrize(
    "failure,expected_code",
    [
        (ConnectionResetError("reset"), "xiaox_connection_lost"),
        (EOFError("closed pipe"), "xiaox_connection_lost"),
        (TimeoutError("read timeout"), "xiaox_timeout"),
        (
            XiaoxTransportError("xiaox_new_transport_error", "lost", outcome_unknown=True),
            "xiaox_new_transport_error",
        ),
    ],
)
def test_transport_interruption_has_durable_unknown_terminal(
    setup_runtime, started, failure, expected_code
):
    invoke, _ = setup_runtime
    store = Store(goal_kind="reply")
    events = []
    if started:
        events = [
            completed()[0],
            event("item/started", {"item": {"id": "message-one", "type": "agentMessage"}}),
            event("item/agentMessage/delta", {"delta": "未核验的断线草稿"}, item_id="message-one"),
        ]
    transport = Transport(store, events, error=failure)
    result = asyncio.run(invoke(store, transport, completion_mode="reply"))

    assert store.run.status == "blocked"
    assert result["error_code"] == "runtime_event_reconciliation_required"
    assert result["native_failure_code"] == expected_code
    assert result["execution_state"] == result["exit_status"] == "unknown"
    assert result["reconciliation_required"] is True and result["retryable"] is False
    assert not result["ok"] and not result["runtime_completed"] and not result["reply_completed"]
    assert result["state_dimensions"]["execution_status"] == "unknown"
    assert store.run.final_output["xiaox_result"]["state_dimensions"]["execution_status"] == "unknown"
    assert "未核验的断线草稿" not in result["output"]
    assert store.run.metadata["non_retryable"] is True
    assert store.run.metadata["xiaox_runtime"]["coordinator_active"] is False
    assert len(transport.inputs) == 1
    assert not any(row.event_type == "runtime.xiaox.turn.completed" for row in store.run.events)
    finished = next(row for row in store.run.events if row.event_type == "runtime.xiaox.finished")
    assert finished.data["native_terminal_observed"] is False

    assert run_state_dimensions(store.run)["execution_status"] == "unknown"

@pytest.mark.parametrize("phase", ["final_answer", "commentary"])
def test_late_delta_cannot_change_completed_message_or_block_final_answer(setup_runtime, phase):
    invoke, _ = setup_runtime
    store = Store(goal_kind="reply")
    start, message, finish = completed("原始完整答复")
    message["payload"]["item"]["phase"] = phase
    late_delta = event(
        "item/agentMessage/delta", {"delta": "迟到且未经核验的内容"}, item_id="message-one"
    )
    notices = [start, message, late_delta, copy.deepcopy(message)]
    if phase == "commentary":
        notices.append(
            event(
                "item/completed",
                {"item": {"id": "final", "type": "agentMessage", "text": "原始完整答复"}},
            )
        )
    notices.append(finish)
    result = asyncio.run(
        invoke(store, Transport(store, notices), completion_mode="reply")
    )
    assert result["ok"] and result["output"] == "原始完整答复"
    assert "迟到且未经核验" not in repr(store.run.final_output)
    completions = [
        row for row in store.run.events if row.event_type == "runtime.xiaox.item.completed"
    ]
    assert len(completions) == (2 if phase == "commentary" else 1)
    assert completions[0].data["item_id"] == "message-one"

@pytest.mark.parametrize("readback", ["success", "eof", "disconnect"])
def test_native_terminal_commits_before_optional_message_readback(setup_runtime, readback):
    invoke, _ = setup_runtime
    store = Store(goal_kind="reply")
    start, message, finish = completed("原始快照的答复")
    opened = event(
        "item/started",
        {"item": {"id": "message-one", "type": "agentMessage", "text": ""}},
    )
    finish["terminal_readback_pending"] = True
    message["observation_source"] = "native_snapshot"

    class ReadbackTransport(Transport):
        async def stream_turn(self, text, *, goal_feedback=None, output_schema=None):
            async for row in super().stream_turn(
                text, goal_feedback=goal_feedback, output_schema=output_schema
            ):
                yield row
            turn = self.store.run.metadata["xiaox_runtime"]["lifecycle"]["turns"]["turn-one"]
            assert turn["state"] == "completed"
            assert turn["items"]["message-one"]["state"] == "running"
            if readback == "success":
                yield message
            elif readback == "disconnect":
                raise ConnectionResetError("readback disconnected after terminal")

    published = []
    transport = ReadbackTransport(store, [start, opened, finish])
    result = asyncio.run(
        invoke(store, transport, completion_mode="reply", on_event=published.append)
    )
    assert len(transport.inputs) == 1
    terminal_events = [
        row for row in store.run.events if row.event_type == "runtime.xiaox.turn.completed"
    ]
    assert len(terminal_events) == 1
    assert terminal_events[0].data["next_status"] == "completed"
    assert [row["method"] for row in published][:3] == [
        "turn/started", "item/started", "turn/completed",
    ]
    if readback == "success":
        assert result["ok"] and result["reply_completed"]
        assert result["output"] == "原始快照的答复"
        assert published[-1]["method"] == "item/completed"
    else:
        assert not result["ok"] and not result["reply_completed"]
        assert result["error_code"] == "runtime_event_reconciliation_required"
        assert result["reconciliation_required"] and not result["retryable"]
        assert store.run.status == "blocked"
        assert not any(row.event_type == "runtime.xiaox.item.completed" for row in store.run.events)
    exit_event = next(row for row in store.run.events if row.event_type == "runtime.xiaox.finished")
    assert exit_event.data["native_terminal_observed"] is True


def test_feedback_projection_uses_committed_item_status_and_event_identity(setup_runtime):
    invoke, _ = setup_runtime
    store = Store(goal_kind="reply")
    start, message, finish = completed("原任务已核对")
    # Extra turn metadata must not override the actual completed item.
    message["payload"]["turn"] = {"id": "turn-one", "status": "inProgress"}
    published = []
    result = asyncio.run(
        invoke(
            store,
            Transport(store, [start, message, copy.deepcopy(message), finish]),
            completion_mode="reply",
            on_event=published.append,
        )
    )

    assert result["reply_completed"] and result["output"] == "原任务已核对"
    assert len(published) == len(result["trajectory"]) == 3
    originals = {row.event_id: row for row in store.run.events}
    for projection, trajectory in zip(published, result["trajectory"], strict=True):
        original = originals[projection["event_id"]]
        assert projection["event_id"] == trajectory["event_id"]
        assert projection["run_id"] == original.run_id
        assert projection["task_id"] == original.data["task_id"]
        assert projection["lifecycle_sequence"] == original.data["sequence"]
        assert trajectory["status"] == original.data["status"]
    assert published[1]["payload"]["item"]["status"] == "completed"
    assert "原任务已核对" not in repr(published)


@pytest.mark.parametrize(
    ("info", "code", "message"),
    [
        ("contextWindowExceeded", "xiaox_context_limit", "上下文"),
        ("rateLimitExceeded", "xiaox_rate_limit", "限流"),
        ("serverOverloaded", "xiaox_overloaded", "过载"),
        ({"responseStreamDisconnected": {"httpStatusCode": 502}}, "xiaox_stream_lost", "断开"),
        ({"httpConnectionFailed": {"httpStatusCode": 403}}, "xiaox_connection_failed", "连接"),
    ],
)
def test_native_error_category_reaches_chat_without_raw_error_or_replay(
    setup_runtime, info, code, message
):
    from app.application.agent_runtime.chat import runtime_chat_payload
    from app.application.agent_runtime.public_result import public_runtime_result

    invoke, _ = setup_runtime
    store = Store(goal_kind="reply")
    start, _, end = completed()
    end["payload"]["turn"].update(
        status="failed", error={"codexErrorInfo": info, "message": "private-provider-detail"}
    )
    transport = Transport(store, [start, end])
    result = asyncio.run(invoke(store, transport, completion_mode="reply"))
    assert not result["ok"] and result["execution_state"] == "failed"
    assert result["failure_kind"] == store.run.metadata["runtime_failure_kind"] == code
    assert message in runtime_chat_payload(public_runtime_result(result))["data"]["text"]
    assert "private-provider-detail" not in repr((result, store.run.events))
    assert len(transport.inputs) == 1


def test_native_capability_rejection_uses_existing_blocked_task_contract(setup_runtime):
    from app.application.agent_orchestrator.task_execution_models import xiaox_queue_outcome

    invoke, _ = setup_runtime
    store = Store(goal_kind="reply")
    start, _, end = completed()
    end["payload"]["turn"].update(
        status="failed",
        error={
            "codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 422}},
            "message": (
                'unexpected status 422: {"detail":{"code":"model_capability_unverified",'
                '"required":["schema","tools"],"message":"private-model-detail"}}'
            ),
        },
    )
    result = asyncio.run(invoke(store, Transport(store, [start, end]), completion_mode="reply"))
    assert result["execution_state"] == "blocked", result
    assert result["error_code"] == "runtime_qualification_required"
    assert result["failure_stage"] == "runtime_setup"
    assert result["retryable"] is False and result["resume_required"] is False, {
        key: result.get(key)
        for key in (
            "retryable",
            "resume_required",
            "verification_state",
            "terminal_code",
            "reconciliation_required",
            "execution_started",
        )
    }
    assert xiaox_queue_outcome(result) == ("blocked", "runtime_qualification_required")
    assert result["state_dimensions"]["execution_status"] == "blocked"
    assert not store.run.metadata.get("model_requests")
    assert "private-model-detail" not in repr(result)


def test_capability_rejection_cannot_hide_prior_unsettled_model_receipt(setup_runtime):
    invoke, _ = setup_runtime
    store = Store(goal_kind="reply")
    start, _, end = completed()
    end["payload"]["turn"].update(
        status="failed",
        error={
            "codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 422}},
            "message": '{"detail":{"code":"model_capability_unverified","required":["tools"]}}',
        },
    )

    def pending(_event):
        store.run.metadata["xiaox_runtime"]["model_requests"] = {
            "original-request": {"state": "unknown"}
        }

    result = asyncio.run(
        invoke(store, Transport(store, [start, end]), completion_mode="reply", on_event=pending)
    )
    assert result.get("error_code") != "runtime_qualification_required"
    assert result["reconciliation_required"] is True
    assert result["retryable"] is False


def test_native_error_does_not_override_unsettled_usage(setup_runtime):
    invoke, _ = setup_runtime
    store = Store(goal_kind="reply")
    start, _, end = completed()
    end["payload"]["turn"].update(status="failed", error={"codexErrorInfo": "rateLimitExceeded"})

    def pending(_event):
        store.run.metadata["xiaox_runtime"]["model_reconciliation_required"] = True

    result = asyncio.run(
        invoke(store, Transport(store, [start, end]), completion_mode="reply", on_event=pending)
    )
    assert result["reconciliation_required"] is True
    assert result["failure_kind"] == "model_usage_unknown"
    assert result["retryable"] is False
