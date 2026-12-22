"""Read-only recovery of original chat turns and their scoped run receipts."""

from __future__ import annotations

import json

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.application.task_conversation_store import TaskConversationStore


@pytest.fixture
def store(dialogue_db, monkeypatch):
    from app.application.task_conversation_store import get_db

    monkeypatch.setattr("app.domain.shared_services.conversation_service.get_db", get_db)
    monkeypatch.setattr(
        "app.domain.shared_services.conversation_service.notify_user", lambda **kwargs: None
    )
    return TaskConversationStore()


@pytest.fixture
def turn_history(store, monkeypatch, tmp_path):
    from types import SimpleNamespace

    from app.application.ai_chat import dialogue_memory

    monkeypatch.setenv("XCAGI_DIALOGUE_MEMORY_DIR", str(tmp_path / "turn-memory"))
    monkeypatch.setattr(dialogue_memory, "task_conversation_store", store)
    monkeypatch.setattr(
        "app.application.agent_orchestrator.AgentOrchestrator",
        lambda: SimpleNamespace(list_runs=lambda **_: []),
    )
    context = {
        "local_user_id": 41,
        "tenant_id": "12",
        "mod_id": "employee-mod",
        "conversation_id": "employee-history",
        "session_id": "employee-history",
        "turn_id": "original-turn",
    }
    yield context
    dialogue_memory._release_turn(dialogue_memory.conversation_key(context), "original-turn")


def _original_turn(store, *, user_id=41, mod_id="employee-mod"):
    return store.get_history(
        session_id="employee-history", user_id=user_id, mod_id=mod_id, turn_id="original-turn"
    )


@pytest.mark.parametrize("sql_only", [False, True])
def test_history_reads_original_text_turn_with_scoped_sql_recovery(store, turn_history, sql_only):
    from app.application.ai_chat import dialogue_memory as memory
    from app.application.ai_chat.conversation_history import persist_chat_turn
    from app.infrastructure.tenant_scope import tenant_scope

    assert memory.prepare_chat_turn("原问题", turn_history) is None
    payload = {"success": True, "response": "原来的完整回复。", "execution_state": "completed"}
    persist_chat_turn("41", "原问题", turn_history, payload)
    memory.settle_chat_turn("原问题", turn_history, payload, "completed")
    if sql_only:
        memory._path(memory.conversation_key(turn_history)).unlink()
    with tenant_scope(12):
        history = _original_turn(TaskConversationStore())
        receipt = history["turn_receipt"]
        assert receipt["status"] == "completed"
        assert receipt["turn_id"] == "original-turn" and receipt["run_id"] == ""
        assert receipt["receipt_kind"] == "turn" and receipt["durable"] is True
        assert receipt["message"] == "原来的完整回复。"
        assert "turn_receipt" not in _original_turn(store, user_id=42)
        assert "turn_receipt" not in _original_turn(store, mod_id="another-mod")
    with tenant_scope(13):
        assert "turn_receipt" not in _original_turn(store)



_READ_FAILURE_EXECUTION = {
    "intent": "business_read",
    "committed": False,
    "effect": "none",
    "outcome": "not_executed",
}


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        (
            {"execution": {**_READ_FAILURE_EXECUTION, "extra": "omit"}},
            _READ_FAILURE_EXECUTION,
        ),
        ({"execution": {**_READ_FAILURE_EXECUTION, "committed": True}}, None),
        ({"execution": {**_READ_FAILURE_EXECUTION, "committed": 0}}, None),
        (
            {
                "execution": _READ_FAILURE_EXECUTION,
                "data": {"execution": {"committed": True, "outcome": "completed"}},
            },
            None,
        ),
        (
            {"execution": _READ_FAILURE_EXECUTION, "requires_reconciliation": True},
            {"effect": "unknown", "outcome": "unknown"},
        ),
        ({}, None),
        (
            {"execution_started": False},
            {"committed": False, "effect": "none", "outcome": "not_executed"},
        ),
    ],
)
def test_history_preserves_only_proven_read_failure_receipt(store, turn_history, extra, expected):
    from app.application.ai_chat import dialogue_memory as memory
    from app.application.ai_chat.conversation_history import persist_chat_turn
    from app.infrastructure.tenant_scope import tenant_scope

    assert memory.prepare_chat_turn("查询", turn_history) is None
    payload = {
        "success": False,
        "runtime": "xiaox",
        "execution_state": "failed",
        "response": "查询失败",
        **extra,
    }
    assert persist_chat_turn("41", "查询", turn_history, payload)["status"] == "saved"
    with tenant_scope(12):
        history = store.get_history(
            session_id="employee-history", user_id=41, mod_id="employee-mod"
        )
        assistant = next(row for row in history["messages"] if row["role"] == "assistant")
        assert json.loads(assistant["metadata"])["ui"].get("execution") == expected


def test_history_reads_unfinished_turn_without_settling_or_reexecuting(store, turn_history):
    from app.application.ai_chat import dialogue_memory as memory
    from app.infrastructure.tenant_scope import tenant_scope

    assert memory.prepare_chat_turn("原问题", turn_history) is None
    key = memory.conversation_key(turn_history)
    before = memory._path(key).read_bytes()
    with tenant_scope(12):
        history = _original_turn(store)
        assert history["active_turn"]["status"] in {"processing", "running"}
        assert "turn_receipt" not in history
        assert memory._turn_is_live(key, "original-turn")
        memory._release_turn(key, "original-turn")
        abandoned = _original_turn(store)["turn_receipt"]
        assert abandoned["status"] == "unknown" and abandoned["requires_reconciliation"] is True
    assert memory._path(key).read_bytes() == before


def test_client_metadata_cannot_claim_a_scoped_completed_receipt(store, turn_history):
    from app.application.ai_chat import dialogue_memory as memory
    from app.infrastructure.tenant_scope import tenant_scope

    metadata = json.dumps(
        {
            "business_harness": {
                "turn_id": "original-turn",
                "recall_bound": True,
                "conversation_key": memory.conversation_key(turn_history),
            },
            "summary": {"success": True, "status": "completed"},
        }
    )
    for role in ("user", "assistant"):
        store.save_message(
            session_id="employee-history",
            user_id=41,
            role=role,
            content="client claimed result",
            metadata=metadata,
        )
    assert memory.stored_turn_receipt(turn_history, "original-turn") is None
    with tenant_scope(12):
        history = _original_turn(store)
    assert "turn_receipt" not in history


@pytest.mark.parametrize(
    "mismatch", ["", "missing", "owner", "tenant", "mod", "session", "turn", "revision"]
)
def test_history_refreshes_only_original_owned_run(
    store, turn_history, monkeypatch, tmp_path, mismatch
):
    from app.application.agent_orchestrator.run_models import AgentRun
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.ai_chat import dialogue_memory as memory
    from app.infrastructure.tenant_scope import tenant_scope

    assert memory.prepare_chat_turn("原问题", turn_history) is None
    factory = sessionmaker(bind=create_engine(f"sqlite:///{tmp_path / 'runs.sqlite'}"))
    repository = SQLAlchemyAgentRunRepository(session_factory=factory)
    runtime = dict(turn_history)
    if mismatch in {"tenant", "mod", "session", "turn"}:
        runtime[f"{mismatch}_id"] = f"other-{mismatch}"
    if mismatch == "revision":
        runtime["_conversation_revision"] += 1
    original = AgentRun(
        run_id="original-run",
        user_id="42" if mismatch == "owner" else "41",
        message="原问题",
        status="completed",
        final_output={"chat_payload": {"success": True, "response": "已读回原执行结果。"}},
        metadata={"runtime_context": runtime},
    )
    if mismatch != "missing":
        repository.save(original)
    repository.save(
        AgentRun(run_id="unrelated-run", user_id="41", message="other", status="completed")
    )
    memory.settle_chat_turn(
        "原问题",
        turn_history,
        {"success": False, "response": "等待执行", "run_id": original.run_id},
        "running",
    )
    restarted_repository = SQLAlchemyAgentRunRepository(session_factory=factory)
    monkeypatch.setattr(
        "app.application.agent_orchestrator.run_repository.get_agent_run_repository",
        lambda: restarted_repository,
    )
    before = memory._path(memory.conversation_key(turn_history)).read_bytes()
    with tenant_scope(12):
        receipt = _original_turn(store)["turn_receipt"]
    assert receipt["run_id"] == original.run_id and receipt["receipt_kind"] == "run"
    assert receipt["status"] == ("unknown" if mismatch else "completed")
    assert receipt["requires_reconciliation"] is bool(mismatch)
    if mismatch:
        assert "已读回" not in receipt["message"]
    else:
        assert receipt["message"] == "已读回原执行结果。"
    assert memory._path(memory.conversation_key(turn_history)).read_bytes() == before
    assert len(repository.list_recent(user_id=None)) == (1 if mismatch == "missing" else 2)


@pytest.mark.parametrize("output", ["甲店 123\n乙店 456", "甲店 000\n乙店 456", "甲店 123", ""])
def test_history_rechecks_completed_xiaox_reply(
    store, turn_history, dialogue_db, monkeypatch, output
):
    from app.application.agent_orchestrator.run_models import AgentRun
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.ai_chat import dialogue_memory as memory
    from app.infrastructure.tenant_scope import tenant_scope

    task = "按名单顺序列出客户名称和电话：甲店、乙店"
    assert memory.prepare_chat_turn(task, turn_history) is None
    run = AgentRun(user_id="41", message=task, status="completed")
    run.metadata.update(runtime_context=dict(turn_history), runtime_type="xiaox")
    expected = "甲店 123\n乙店 456"
    run.final_output["xiaox_result"] = {
        "runtime": "xiaox",
        "run_id": run.run_id,
        "execution_state": "completed",
        "runtime_status": "completed",
        "ok": True,
        "business_completed": True,
        "goal_response": expected,
        "output": output,
    }
    SQLAlchemyAgentRunRepository(session_factory=dialogue_db).save(run)
    monkeypatch.setattr(
        "app.application.agent_orchestrator.run_repository.get_agent_run_repository",
        lambda: SQLAlchemyAgentRunRepository(session_factory=dialogue_db),
    )
    memory.settle_chat_turn(task, turn_history, {"run_id": run.run_id}, "running")
    with tenant_scope(12):
        receipt = _original_turn(store)["turn_receipt"]
    if output == expected:
        assert receipt["status"] == "completed" and receipt["message"] == expected
    else:
        assert receipt["status"] == "unknown" and receipt["requires_reconciliation"] is True
        assert receipt["retryable"] is False and "甲店" not in receipt["message"]


@pytest.mark.parametrize(
    "state,extra,expected",
    [
        ("queued", {}, "queued"),
        ("running", {}, "running"),
        ("waiting_approval", {}, "waiting_approval"),
        ("waiting_auth", {}, "waiting_auth"),
        ("waiting_input", {}, "waiting_input"),
        ("paused", {}, "paused"),
        ("blocked", {}, "blocked"),
        ("completed", {"data": {"outcome_unknown": True}}, "unknown"),
        ("completed", {"result": {"status": "failed"}}, "failed"),
        ("completed", {"result": {"execution_accepted": True}}, "queued"),
    ],
)
def test_history_does_not_turn_acceptance_or_nested_failure_into_success(
    store, turn_history, state, extra, expected
):
    from app.application.ai_chat import dialogue_memory as memory
    from app.infrastructure.tenant_scope import tenant_scope

    memory.prepare_chat_turn("原问题", turn_history)
    memory.settle_chat_turn(
        "原问题",
        turn_history,
        {"success": True, "response": "不能单凭这句话确认成功", **extra},
        state,
    )
    with tenant_scope(12):
        history = _original_turn(store)
    receipt = history.get("active_turn") or history["turn_receipt"]
    assert receipt["status"] == expected
    assert "不能单凭" not in receipt["message"]


@pytest.mark.parametrize(
    "run_state,tool_id,result,expected",
    [
        ("waiting_user", "products", {}, "waiting_approval"),
        ("waiting_user", "clarify", {}, "waiting_input"),
        ("completed", "products", {"status": "pending_approval"}, "waiting_approval"),
        ("completed", "products", {"status": "failed"}, "failed"),
        ("completed", "products", {"requires_reconciliation": True}, "unknown"),
        ("future_state", "products", {}, "unknown"),
    ],
)
def test_history_rechecks_original_run_approval_and_business_outcome(
    store, turn_history, dialogue_db, monkeypatch, run_state, tool_id, result, expected
):
    from app.application.agent_orchestrator.run_models import AgentRun, AgentStep
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.ai_chat import dialogue_memory as memory
    from app.db.models.agent import AgentRunRecord
    from app.infrastructure.tenant_scope import tenant_scope

    memory.prepare_chat_turn("原问题", turn_history)
    repository = SQLAlchemyAgentRunRepository(session_factory=dialogue_db)
    original = AgentRun(
        user_id="41",
        message="原问题",
        status=run_state,
        steps=[
            AgentStep(
                node_id="step",
                tool_id=tool_id,
                action="execute",
                status="waiting_user" if run_state == "waiting_user" else "completed",
            )
        ],
        final_output={"business_result": {"protocol": "xcagi.business-harness.v1", **result}},
        metadata={"runtime_context": dict(turn_history)},
    )
    if run_state == "future_state":
        with pytest.raises(ValueError, match="状态未纳入统一状态机"):
            repository.save(original)
        # Seed a persisted historical row, then use the production reader. New
        # writes cannot introduce an unknown status merely to build this fixture.
        with dialogue_db.begin() as db:
            db.add(
                AgentRunRecord(
                    run_id=original.run_id,
                    user_id=original.user_id,
                    status=original.status,
                    message=original.message,
                    payload_json=json.dumps(original.to_dict(), ensure_ascii=False),
                    created_at=original.created_at,
                    updated_at=original.updated_at,
                )
            )
    else:
        original = repository.save(original)
    monkeypatch.setattr(
        "app.application.agent_orchestrator.run_repository.get_agent_run_repository",
        lambda: repository,
    )
    memory.settle_chat_turn(
        "原问题", turn_history, {"run_id": original.run_id, "response": "旧进度"}, "running"
    )
    with tenant_scope(12):
        history = _original_turn(store)
    receipt = history.get("active_turn") or history["turn_receipt"]
    assert receipt["status"] == expected and receipt["run_id"] == original.run_id


def test_running_stage_summary_is_derived_from_scoped_persisted_evidence(
    store, turn_history, dialogue_db, monkeypatch
):
    from app.application.agent_orchestrator.run_events import RunEvent
    from app.application.agent_orchestrator.run_models import AgentRun, AgentStep
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.application.ai_chat import dialogue_memory as memory
    from app.infrastructure.tenant_scope import tenant_scope

    memory.prepare_chat_turn("整理资料", turn_history)
    original = AgentRun(
        user_id="41",
        message="整理资料",
        status="running",
        steps=[
            AgentStep(node_id="one", tool_id="files", action="read", status="completed"),
            AgentStep(node_id="two", tool_id="files", action="write", status="pending"),
        ],
        metadata={"runtime_context": dict(turn_history)},
    )
    event_data = {
        "protocol": "xiaox.lifecycle.v1",
        "thread_id": "thread-one",
        "turn_id": "runtime-turn",
        "item_id": "tool-one",
        "item_type": "mcpToolCall",
        "status": "completed",
        "output": "must not leak tool data into a stage summary",
    }
    original.events = [
        RunEvent(
            run_id=original.run_id,
            event_type="runtime.xiaox.item.completed",
            data=event_data,
        ),
        RunEvent(
            run_id=original.run_id,
            event_type="runtime.xiaox.item.completed",
            data=event_data,
        ),
    ]
    repository = SQLAlchemyAgentRunRepository(session_factory=dialogue_db)
    original = repository.save(original)
    monkeypatch.setattr(
        "app.application.agent_orchestrator.run_repository.get_agent_run_repository",
        lambda: repository,
    )
    memory.settle_chat_turn(
        "整理资料", turn_history, {"run_id": original.run_id, "response": "旧进度"}, "running"
    )
    with tenant_scope(12):
        first = _original_turn(store)["active_turn"]
        second = _original_turn(store)["active_turn"]
        assert first["stage_summary"] == second["stage_summary"] == first["message"]
        assert first["status"] == "running"
        assert "1/2 个执行步骤结束" in first["stage_summary"]
        assert "1 次工具调用结束" in first["stage_summary"]
        assert "业务结果尚未确认" in first["stage_summary"]
        assert "must not leak" not in first["stage_summary"]
        assert "active_turn" not in _original_turn(store, user_id=42)
    assert repository.get(original.run_id).status == "running"


def test_stage_summary_does_not_infer_work_from_model_activity_or_a_broken_event_history():
    from app.application.agent_orchestrator.run_events import RunEvent
    from app.application.agent_orchestrator.run_models import AgentRun, AgentStep
    from app.application.task_conversation_store import _stage_summary

    run = AgentRun(user_id="41", message="task", status="running")
    run.events = [
        RunEvent(run_id=run.run_id, event_type="runtime.model.started", sequence=1),
    ]
    assert _stage_summary(run) == ""
    run.steps = [
        AgentStep(node_id="one", tool_id="files", action="read", status="completed"),
    ]
    run.events[0].sequence = 3
    assert _stage_summary(run) == ""
