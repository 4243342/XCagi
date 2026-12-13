"""The original question's answer and expiry contend on real, independent SQL sessions."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Barrier

import pytest
from sqlalchemy.orm import sessionmaker

from app.application.agent_orchestrator import clarification_deadlines, run_sql_repository
from app.application.agent_orchestrator.clarification import (
    ClarificationAnswerError,
    pause_for_clarification,
)
from app.application.agent_orchestrator.orchestrator import AgentOrchestrator
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.application.agent_orchestrator.task_execution_sql_repository import (
    SQLAlchemyTaskExecutionRepository,
)
from app.application.workflow.clarification_node import build_clarify_node
from app.application.workflow.workflow_types import PlanGraph, WorkflowNode
from app.domain.task_lifecycle.control import SessionBook
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor


@pytest.mark.parametrize(
    "case",
    [
        "race",
        "resumed_answer",
        "resumed_expiry",
        "legacy_resumed_answer",
        "conflicting_queue",
        "committed_answer",
        "outstanding_effect",
        "already_unknown",
        "history",
        "revoked",
    ],
)
def test_original_read_question_settles_once(
    isolated_business_engine, monkeypatch, trusted_actor, case
):
    from app.db.models.user import Session as UserSession

    actor = trusted_actor(user_id=7, tenant_id=7, role="admin")
    factory = sessionmaker(bind=isolated_business_engine)
    repo = SQLAlchemyAgentRunRepository(session_factory=factory)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=factory)
    host = AgentOrchestrator(repository=repo)
    monkeypatch.setenv(
        "XCAGI_NATIVE_READ_CLARIFICATION_DEADLINES", "0" if case == "history" else "1"
    )
    clarify = build_clarify_node(
        "请提供原文",
        ambient={
            "target_node_id": "read",
            "clarification": {"reason": "missing_required", "missing_fields": ["text"]},
        },
    )
    run = host.start_run_from_plan(
        user_id="7",
        message="提取原文",
        runtime_context=actor.context,
        auto_execute=False,
        execution_queue=queue,
        plan=PlanGraph(
            plan_id="read",
            intent="read",
            nodes=[
                clarify,
                WorkflowNode("read", "ocr", "extract", {}),
            ],
        ),
    )
    run.status = "running"
    repo.save(run)
    assert pause_for_clarification(run, run.steps[0])
    repo.save(run)
    assert queue.transition(run.run_id, "waiting_input", expected_run=run).state == "waiting_input"
    durable = SQLAlchemyAgentRunRepository(session_factory=factory)
    waiting = durable.get(run.run_id)
    question = waiting.final_output["clarification"]

    def scan():
        return clarification_deadlines.reconcile_input_deadlines(
            repository=durable, stopped=lambda: False, cursor={}
        )

    def answer():
        try:
            return (
                host.stage_clarification_answer(
                    run.run_id,
                    step_id=question["step_id"],
                    parameters={"text": "交付原文"},
                    requested_by="7",
                    queue=queue,
                )
                is not None
            )
        except ClarificationAnswerError:
            return False

    if case == "history":
        monkeypatch.setenv("XCAGI_NATIVE_READ_CLARIFICATION_DEADLINES", "1")
        durable.save(waiting)
        assert "input_deadline" not in durable.get(run.run_id).final_output["clarification"]
        assert not scan()
        return
    deadline = datetime.fromisoformat(question["input_deadline"]["at"])
    early = (deadline - timedelta(microseconds=1)).isoformat()
    monkeypatch.setattr(run_sql_repository, "utc_now_iso", lambda: early)
    monkeypatch.setattr(clarification_deadlines, "utc_now_iso", lambda: deadline.isoformat())
    if case == "conflicting_queue":
        from app.db.models.agent import AgentTaskExecutionRecord

        with factory.begin() as db:
            db.get(AgentTaskExecutionRecord, run.run_id).state = "waiting_approval"
        with pytest.raises(ClarificationAnswerError, match="独立核验"):
            host.stage_clarification_answer(
                run.run_id,
                step_id=question["step_id"],
                parameters={"text": "交付原文"},
                requested_by="7",
                queue=queue,
            )
        assert queue.get(run.run_id).state == "waiting_approval"
        assert durable.get(run.run_id).to_dict() == waiting.to_dict()
        return
    if case == "legacy_resumed_answer":
        from app.db.models.agent import AgentTaskExecutionRecord

        assert host.pause_run(run.run_id, requested_by="7").status == "paused"
        paused_history = queue.lifecycle(run.run_id)
        host.resume_run(
            run.run_id, requested_by="7", runtime_context=actor.context, execution_queue=queue
        )
        # Older resumes wrote the wrong queue state without a resume history entry.
        with factory.begin() as db:
            db.get(AgentTaskExecutionRecord, run.run_id).state = "waiting_approval"
            SessionBook(db).put("agent", "7", run.run_id, paused_history)
        with pytest.raises(ClarificationAnswerError, match="暂停并恢复原任务"):
            host.stage_clarification_answer(
                run.run_id,
                step_id=question["step_id"],
                parameters={"text": "交付原文"},
                requested_by="7",
                queue=queue,
            )
        assert queue.get(run.run_id).state == "waiting_approval"
        assert queue.lifecycle(run.run_id) == paused_history
    if case.startswith("resumed_") or case == "legacy_resumed_answer":
        assert host.pause_run(run.run_id, requested_by="7").status == "paused"
        assert queue.get(run.run_id).state == "paused"
        resumed = host.resume_run(
            run.run_id, requested_by="7", runtime_context=actor.context, execution_queue=queue
        )
        assert resumed.status == "waiting_user"
        assert durable.get(run.run_id).final_output["clarification"] == question
        assert queue.get(run.run_id).state == "waiting_input"
        if case.endswith("resumed_answer"):
            assert answer()
        else:
            assert scan() == 1
    elif case == "revoked":
        with actor.factory.begin() as db:
            state = db.query(UserSession).filter_by(session_id=actor.session_id).one()
            db.delete(state)
        assert not answer()
        assert queue.get(run.run_id).state == "waiting_input"
        assert scan() == 1
    elif case == "committed_answer":
        assert answer()
        assert scan() == 0
    elif case in {"outstanding_effect", "already_unknown"}:
        with factory.begin() as db:
            book = SessionBook(db)
            history = book.get("agent", "7", run.run_id)
            history["effects"] = ["previous-unsettled-action"]
            book.put("agent", "7", run.run_id, history)
        if case == "already_unknown":
            from app.db.models.agent import AgentTaskExecutionRecord

            with factory.begin() as db:
                pending = db.get(AgentTaskExecutionRecord, run.run_id)
                pending.state = "unknown"
                pending.last_error_code = "needs_verification"
        assert not answer()
        assert scan() == 1
        assert queue.get(run.run_id).state == "unknown"
        with factory.begin() as db:
            assert SessionBook(db).get("agent", "7", run.run_id)["effects"] == [
                "previous-unsettled-action"
            ]
    else:
        start = Barrier(2)

        def together(action):
            start.wait(timeout=10)
            return action()

        with ThreadPoolExecutor(max_workers=2) as workers:
            reply = workers.submit(together, answer)
            expiry = workers.submit(together, scan)
            assert int(reply.result(timeout=25)) + expiry.result(timeout=25) == 1

    settled = durable.get(run.run_id)
    decisions = [
        e.event_type
        for e in settled.events
        if e.event_type
        in {
            "step.clarification_answered",
            "step.clarification_expired",
        }
    ]
    assert len(decisions) == 1
    assert not scan()
    assert not answer()
    assert settled.tool_calls == []
    if decisions == ["step.clarification_answered"]:
        assert settled.status == queue.get(run.run_id).state == "queued"
        assert settled.steps[1].params == {"text": "交付原文"}
    else:
        assert settled.status == "blocked"
        assert settled.final_output["error_code"] == "input_expired"
        assert settled.steps[1].status == "pending"
        assert queue.get(run.run_id).state in {"unknown", "blocked"}


def _two_waits(isolated_business_engine, monkeypatch, trusted_actor):
    monkeypatch.setenv("XCAGI_NATIVE_READ_CLARIFICATION_DEADLINES", "1")
    factory = sessionmaker(bind=isolated_business_engine)
    repo = SQLAlchemyAgentRunRepository(session_factory=factory)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=factory)
    runs = []
    for tenant, user in ((7, "7"), (8, "8")):
        actor = trusted_actor(user_id=int(user), tenant_id=tenant, role="admin")
        host = AgentOrchestrator(repository=repo)
        clarify = build_clarify_node(
            "请提供原文",
            ambient={
                "target_node_id": "read",
                "clarification": {"reason": "missing_required", "missing_fields": ["text"]},
            },
        )
        run = host.start_run_from_plan(
            user_id=user,
            message="提取原文",
            runtime_context=actor.context,
            auto_execute=False,
            execution_queue=queue,
            plan=PlanGraph(
                plan_id=f"read-{tenant}",
                intent="read",
                nodes=[clarify, WorkflowNode("read", "ocr", "extract", {})],
            ),
        )
        run.status = "running"
        repo.save(run)
        assert pause_for_clarification(run, run.steps[0])
        repo.save(run)
        assert (
            queue.transition(run.run_id, "waiting_input", expected_run=run).state == "waiting_input"
        )
        runs.append(repo.get(run.run_id))

    runs.sort(key=lambda item: item.run_id)
    return factory, repo, runs


@pytest.mark.parametrize(
    "bad_clarification",
    ["bad", ["bad"], 1, True, "nonfinite-target-param", "surrogate-target-param"],
)
def test_malformed_event_clarification_does_not_starve_healthy_deadlines(
    isolated_business_engine, monkeypatch, trusted_actor, bad_clarification
):
    from app.db.models.agent import AgentRunRecord

    factory, repo, runs = _two_waits(isolated_business_engine, monkeypatch, trusted_actor)
    bad, healthy = runs
    deadline = datetime.fromisoformat(healthy.final_output["clarification"]["input_deadline"]["at"])
    monkeypatch.setattr(clarification_deadlines, "utc_now_iso", lambda: deadline.isoformat())

    with factory.begin() as db:
        record = db.get(AgentRunRecord, bad.run_id)
        payload = json.loads(record.payload_json)
        event = next(
            event
            for event in payload["events"]
            if event["event_type"] == "step.clarification_required"
        )
        if bad_clarification == "nonfinite-target-param":
            payload["steps"][1]["params"]["text"] = "__overflow_probe__"
            record.payload_json = json.dumps(payload, sort_keys=True).replace(
                '"__overflow_probe__"', "1e309"
            )
        elif bad_clarification == "surrogate-target-param":
            payload["steps"][1]["params"]["text"] = "\ud800"
            record.payload_json = json.dumps(payload, ensure_ascii=True, sort_keys=True)
        else:
            event["data"]["clarification"] = bad_clarification
            record.payload_json = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        bad_payload = record.payload_json

    durable = SQLAlchemyAgentRunRepository(session_factory=factory)
    cursor = {}
    assert (
        clarification_deadlines.reconcile_input_deadlines(
            repository=durable, stopped=lambda: False, cursor=cursor
        )
        == 1
    )
    assert cursor["after"] == healthy.run_id
    assert durable.get(healthy.run_id).status == "blocked"
    unchanged = durable.get(bad.run_id)
    assert unchanged.status == "waiting_user"
    with factory.begin() as db:
        assert db.get(AgentRunRecord, bad.run_id).payload_json == bad_payload
    assert (
        clarification_deadlines.reconcile_input_deadlines(
            repository=durable, stopped=lambda: False, cursor=cursor
        )
        == 0
    )
    assert cursor == {}
    assert (
        clarification_deadlines.reconcile_input_deadlines(
            repository=durable, stopped=lambda: False, cursor=cursor
        )
        == 0
    )
    assert durable.get(bad.run_id).status == "waiting_user"
    current = durable.get(bad.run_id)
    previous = durable.get(bad.run_id)
    clarification_deadlines.publish_deadline(None, current, previous)
    assert current.status == "waiting_user"


@pytest.mark.parametrize(
    "fault",
    [
        "queue",
        "run",
        "history",
        "json",
        "shape",
        "effects",
        "duplicate",
        "surrogate",
        "overflow",
        "nested",
    ],
)
def test_deadline_scan_preserves_unavailable_receipts_and_continues(
    isolated_business_engine, monkeypatch, trusted_actor, fault
):
    from app.application.agent_orchestrator.task_models import tenant_id_of_run
    from app.db.models.agent import AgentRunRecord, AgentTaskExecutionRecord
    from app.db.models.task_lifecycle import TaskLifecycleRecord

    sqlite = isolated_business_engine.dialect.name == "sqlite"
    if sqlite and fault in {"history", "run"}:
        pytest.skip("SQLite write locks cover the database")
    factory, repo, (first, peer) = _two_waits(isolated_business_engine, monkeypatch, trusted_actor)
    deadline = max(r.final_output["clarification"]["input_deadline"]["at"] for r in (first, peer))
    monkeypatch.setattr(clarification_deadlines, "utc_now_iso", lambda: deadline)
    cursor = {}

    def scan():
        return clarification_deadlines.reconcile_input_deadlines(
            repository=repo, stopped=lambda: False, cursor=cursor
        )

    key = ("agent", tenant_id_of_run(first), first.run_id)
    damaged = {"json": "{", "shape": "[]", "effects": '{"effects":{},"history":[]}'}
    damaged.update(
        duplicate='{"effects":["unsettled"],"effects":[],"history":[]}',
        surrogate='{"effects":[],"history":[{"code":"\\ud800"}]}',
        overflow='{"effects":[],"history":[{"at":1e309}]}',
        nested='{"effects":[],"history":[{"code":"original","code":"changed"}]}',
    )
    if fault in damaged:
        with factory.begin() as db:
            db.get(TaskLifecycleRecord, key).body_json = damaged[fault]
        assert scan() == 1
        with factory() as db:
            assert db.get(TaskLifecycleRecord, key).body_json == damaged[fault]
            assert db.get(AgentTaskExecutionRecord, first.run_id).state == "waiting_input"
        assert repo.get(first.run_id).status == "waiting_user"
        assert repo.get(peer.run_id).status == "blocked"
        return

    with ThreadPoolExecutor(max_workers=1) as worker:
        with factory.begin() as db:
            if sqlite:
                db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            elif fault == "history":
                row = db.get(TaskLifecycleRecord, key, with_for_update=True)
                body = json.loads(row.body_json)
                body["effects"] = ["unsettled"]
                row.body_json = json.dumps(body)
                db.flush()
            else:
                table = AgentRunRecord if fault == "run" else AgentTaskExecutionRecord
                assert db.get(table, first.run_id, with_for_update=True)
            assert worker.submit(scan).result(timeout=2) == (0 if sqlite else 1)
            assert repo.get(first.run_id).status == "waiting_user"
            assert repo.get(peer.run_id).status == ("waiting_user" if sqlite else "blocked")
    assert scan() == 0
    assert scan() == (2 if sqlite else 1)
    assert scan() == 0
    with factory() as db:
        state = db.get(AgentTaskExecutionRecord, first.run_id).state
        assert state == ("unknown" if fault == "history" else "blocked")
        if fault == "history":
            assert json.loads(db.get(TaskLifecycleRecord, key).body_json)["effects"] == [
                "unsettled"
            ]
    for original in (first, peer):
        settled = repo.get(original.run_id)
        assert not settled.tool_calls
        assert sum(e.event_type == "step.clarification_expired" for e in settled.events) == 1


@pytest.mark.parametrize(
    "damaged",
    [
        "{",
        "[]",
        '{"history":{},"effects":[]}',
        '{"history":[],"effects":{}}',
        '{"history":[],"effects":["unsettled"],"effects":[]}',
        '{"history":[{"code":"original","code":"changed"}],"effects":[]}',
        '{"history":[{"at":1e309}],"effects":[]}',
    ],
)
def test_answer_preserves_unreadable_history_and_allows_peer(
    isolated_business_engine, monkeypatch, trusted_actor, damaged
):
    from app.application.agent_orchestrator.task_models import tenant_id_of_run
    from app.db.models.task_lifecycle import TaskLifecycleRecord

    factory, repo, (first, peer) = _two_waits(isolated_business_engine, monkeypatch, trusted_actor)
    queue = SQLAlchemyTaskExecutionRepository(session_factory=factory)
    host = AgentOrchestrator(repository=repo)

    def answer(run):
        return host.stage_clarification_answer(
            run.run_id,
            step_id=run.final_output["clarification"]["step_id"],
            parameters={"text": "交付原文"},
            requested_by=run.user_id,
            queue=queue,
        )

    key = ("agent", tenant_id_of_run(first), first.run_id)
    with factory.begin() as db:
        row = db.get(TaskLifecycleRecord, key)
        original = row.body_json
        row.body_json = damaged
    with pytest.raises(ClarificationAnswerError, match="原任务执行回执"):
        answer(first)
    assert repo.get(first.run_id).to_dict() == first.to_dict()
    assert queue.get(first.run_id).state == "waiting_input"
    assert answer(peer).status == "queued"
    with factory.begin() as db:
        row = db.get(TaskLifecycleRecord, key)
        assert row.body_json == damaged
        row.body_json = original
    assert answer(first).status == "queued"
    assert not repo.get(first.run_id).tool_calls
