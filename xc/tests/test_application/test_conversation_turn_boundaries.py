"""Real SQL fences across compat dispatch, transcript replay and save-only repair."""

from __future__ import annotations

import asyncio
import copy
import json
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.application.ai_chat import dialogue_memory as memory
from app.application.ai_chat.compat import entry as compat
from app.application.ai_chat.compat.models import XcagiCompatChatBody
from app.application.ai_chat.conversation_history import persist_chat_turn, retry_stored_chat_turn
from app.application.task_conversation_store import task_conversation_store as store
from app.db.models import AIConversation, AIConversationSession
from app.domain.shared_services.conversation_service import ConversationRevisionError
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_http_runtime import dynamic_chat_runtime as dynamic_chat_runtime
from tests.fixtures.xiaox_http_runtime import fixture_goal_review
from tests.fixtures.xiaox_http_runtime import runtime_entry as runtime_entry
from tests.test_application.test_task_conversation_store import store as history_store


@pytest.fixture
def runtime(dynamic_chat_runtime, monkeypatch, tmp_path):
    from app.application.ai_chat.compat import helpers as facade
    from app.application.ai_chat_app_service import AIChatApplicationService
    from app.domain.shared_services.conversation_service import ConversationService

    actor = dynamic_chat_runtime.actor
    monkeypatch.setenv("XCAGI_DIALOGUE_MEMORY_DIR", str(tmp_path / "memory"))
    monkeypatch.setattr(
        "app.application.attachment_artifacts.store._default_root", lambda: tmp_path / "artifacts"
    )

    @contextmanager
    def db():
        with actor.factory() as session:
            yield session

    monkeypatch.setattr("app.application.task_conversation_store.get_db", db)
    monkeypatch.setattr("app.domain.shared_services.conversation_service.get_db", db)
    monkeypatch.setattr(
        "app.domain.shared_services.conversation_service.notify_user", lambda **kw: None
    )
    conversation = ConversationService()
    monkeypatch.setattr("app.services.get_conversation_service", lambda: conversation)
    service = AIChatApplicationService.__new__(AIChatApplicationService)
    service._inject_excel_vector_context = lambda **kw: kw["context"]
    service._inject_wechat_contact_context = lambda **kw: kw["context"]
    service._persist_recallable_chat_turn = lambda **kw: None
    assert not hasattr(AIChatApplicationService, "_try_handle_dynamic_workflow")
    monkeypatch.setattr("app.application.get_ai_chat_app_service", lambda: service)
    monkeypatch.setattr("app.application.chat_turn_guard.admit_chat_turn", lambda *args: None)
    monkeypatch.setattr(
        "app.application.ai_chat.chat_evidence.prepare_chat_evidence",
        lambda request, context, message: dict(context),
    )
    for name in ("neuro_notify_chat_received", "neuro_notify_chat_completed"):
        monkeypatch.setattr(f"app.neuro_bus.application_neuro_bridge.{name}", lambda *a: None)
    trace = lambda payload, **kw: {**payload, "run_id": "boundary-run"}
    monkeypatch.setattr(
        "app.application.agent_orchestrator.chat_trace.attach_chat_trace_run", trace
    )
    monkeypatch.setattr(compat, "attach_chat_trace_run", trace)
    monkeypatch.setattr(facade, "attach_chat_trace_run", trace)
    monkeypatch.setattr(compat.PersonaEnricher, "enrich", AsyncMock())
    for module in (compat, facade):
        monkeypatch.setattr(
            module, "_ensure_chat_db_read_authorized", lambda *a, **kw: (True, None)
        )
        monkeypatch.setattr(module, "_message_requires_db_read_token", lambda message: False)
        monkeypatch.setattr(module, "planner_workflow_interrupt_reply", lambda message: None)
    monkeypatch.setattr(compat, "assert_p2_elevated_claim_or_raise", lambda request: None)
    monkeypatch.setattr(compat, "resolve_ai_tier", lambda request: "standard")
    yield SimpleNamespace(
        actor=actor, service=service, conversation=conversation, compiled=dynamic_chat_runtime
    )
    for lease in tuple(memory._INFLIGHT.values()):
        lease.release()
    memory._INFLIGHT.clear()


def _script_reply(runtime, message, reply):
    runtime.compiled.inventory_kind = "reply"
    runtime.compiled.actions = []
    runtime.compiled.reply = reply
    runtime.compiled.review = lambda prompt: fixture_goal_review(
        prompt, kind="reply", source=message
    )


async def _dispatch(runtime, body, streaming):
    if not streaming:
        return await compat.execute_compat_chat(runtime.actor.request, body)
    chunks = [chunk async for chunk in compat.compat_chat_stream_async(runtime.actor.request, body)]
    events = (
        json.loads(line[6:]) for line in b"".join(chunks).splitlines() if line.startswith(b"data: ")
    )
    return next(event["result"] for event in events if event.get("type") == "done")


def _body(**overrides):
    values = {
        "message": "  完整原文\n",
        "mode": "online",
        "context": {
            "conversation_id": "boundary-session",
            "turn_id": "boundary-turn",
            "memory_capture_enabled": False,
            "_conversation_revision": 999,
            "_conversation_input_fingerprint": "caller-chosen",
        },
    }
    values.update(overrides)
    return XcagiCompatChatBody(**values)


def _rows(runtime):
    with runtime.actor.factory() as db:
        return [
            (row.role, row.content) for row in db.query(AIConversation).order_by(AIConversation.id)
        ]


def _withdraw_anchor():
    message_id = store.save_message(
        session_id="boundary-session", user_id=1, role="user", content="withdraw-anchor"
    )
    assert (
        store.delete_messages_from(session_id="boundary-session", user_id=1, message_id=message_id)
        == 1
    )


def test_personal_plan_basic_chat_uses_authenticated_actor(runtime, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.db.models.user import User
    from app.fastapi_routes.domains.conversation.chat_routes import router
    from app.infrastructure.mods.mod_auth import ModContextMiddleware

    with runtime.actor.factory.begin() as db:
        db.get(User, runtime.actor.user_id).account_tier = "personal"
    answer = AsyncMock(return_value={"success": True, "response": "你好，有什么可以帮你？"})
    monkeypatch.setattr(compat, "_execute_ai_chat_mainline", answer)
    application = FastAPI()
    application.add_middleware(ModContextMiddleware)
    application.include_router(router, prefix="/api")
    with TestClient(application) as client:
        response = client.post(
            "/api/ai/chat",
            headers=runtime.actor.headers,
            json={
                "message": "你好",
                "mode": "online",
                "context": {"conversation_id": "personal-chat"},
            },
        )
    assert response.status_code == 200, response.text
    assert response.json()["response"] == "你好，有什么可以帮你？"
    assert answer.await_count == 1
    assert answer.call_args.args[1]["local_user_id"] == runtime.actor.user_id


def test_ingress_replaces_client_epoch_but_prepare_never_advances_it(runtime, trusted_actor):
    body = compat._prepare_compat_chat_body(runtime.actor.request, _body())
    assert body.context["_conversation_revision"] == 0
    assert body.context["_conversation_input_fingerprint"] != "caller-chosen"
    _withdraw_anchor()
    with pytest.raises(ConversationRevisionError):
        memory.prepare_chat_turn(body.message, body.context)
    assert body.context["_conversation_revision"] == 0 and _rows(runtime) == []
    other = trusted_actor(user_id=2, tenant_id=runtime.actor.tenant_id)
    with pytest.raises(PermissionError):
        compat._prepare_compat_chat_body(other.request, _body())


@pytest.mark.parametrize("status", ["saved", "failed", "invalidated"])
def test_existing_inner_acknowledgement_is_never_persisted_again(runtime, status):
    body = compat._prepare_compat_chat_body(runtime.actor.request, _body())
    _withdraw_anchor()
    acknowledgement = {"status": status, "revision": 0, "retry": "none"}
    payload = {"success": True, "response": "late", "history_persistence": acknowledgement}
    runtime.service._persist_chat_turn = Mock(side_effect=AssertionError("duplicate persistence"))
    compat._persist_compat_chat_turn(body, payload)
    runtime.service._persist_chat_turn.assert_not_called()
    assert payload["history_persistence"] is acknowledgement and _rows(runtime) == []


def test_missing_epoch_cannot_default_to_unfenced_sql(runtime):
    body = compat._prepare_compat_chat_body(runtime.actor.request, _body())
    body.context.pop("_conversation_revision")
    payload = {"success": True, "response": "late"}
    compat._persist_compat_chat_turn(body, payload)
    assert payload["history_persistence"] == {"status": "invalidated", "retry": "none"}
    assert _rows(runtime) == []


@pytest.mark.parametrize("settled_by", ["worker", "ack", "history", "withdrawn"])
def test_queued_turn_preserves_one_durable_assistant_id(runtime, monkeypatch, settled_by):
    from app.application.agent_orchestrator.run_models import AgentRun
    from app.application.agent_runtime.chat import runtime_chat_payload
    from app.application.ai_chat.chat_evidence import _prepare_history
    from app.application.ai_chat.conversation_history import reconcile_queued_chat_reply
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
    from app.infrastructure.tenant_scope import tenant_scope

    body = compat._prepare_compat_chat_body(runtime.actor.request, _body())
    context = body.context
    turn = context["turn_id"]
    owner = str(runtime.actor.user_id)
    request_key = canonical_digest({"turn_id": turn, "owner": owner})
    run = AgentRun(user_id=owner, message=body.message, run_id="queued-run")
    receipt = {"state": "queued", "turn_id": turn}
    run.metadata.update(
        runtime_context=context,
        runtime_type="xiaox",
        runtime_requests={request_key: receipt},
    )
    run.final_output["xiaox_result"] = {"ok": True, "output": "其他轮次的结果"}
    repository = runtime.compiled.repository
    queued = runtime_chat_payload(
        {"run_id": run.run_id, "execution_state": "queued", "output": "队列确认"}
    )
    finished = {
        "state": "returned",
        "result": {
            "run_id": run.run_id,
            "execution_state": "completed",
            "ok": True,
            "output": "本轮结果",
        },
    }
    if settled_by == "ack":
        receipt.update(finished)
    repository.save(run)
    ack = persist_chat_turn(owner, body.message, context, queued)
    if settled_by != "ack":
        evidence = _prepare_history(store, context, "boundary-session", runtime.actor.user_id)
        assert evidence["_chat_history_ids"] == ack["message_ids"][:1]
        previous = repository.get(run.run_id)
        run = copy.deepcopy(previous)
        run.metadata["runtime_requests"][request_key].update(finished)
        assert repository.save_if_unchanged(run, previous)
        assert repository.get(run.run_id).metadata["runtime_requests"][request_key] == {
            "turn_id": turn,
            **finished,
        }
    if settled_by == "withdrawn":
        assert (
            store.delete_messages_from(
                session_id="boundary-session",
                user_id=runtime.actor.user_id,
                message_id=ack["message_ids"][0],
            )
            == 2
        )
        assert not reconcile_queued_chat_reply(context, turn, run.run_id)
        assert _rows(runtime) == []
        return
    if settled_by == "worker":
        assert not reconcile_queued_chat_reply({**context, "tenant_id": 999}, turn, run.run_id)
        assert not reconcile_queued_chat_reply(
            {**context, "_conversation_revision": 1}, turn, run.run_id
        )
        assert reconcile_queued_chat_reply(context, turn, run.run_id)
    with tenant_scope(runtime.actor.tenant_id):
        history = store.get_history(
            session_id="boundary-session", user_id=runtime.actor.user_id, turn_id=turn
        )
    assert _rows(runtime) == [("user", body.message), ("assistant", "本轮结果")]
    assert history["message_count"] == 2
    assert history["turn_receipt"]["message_id"] == ack["message_ids"][1]
    assert [row["id"] for row in history["messages"]] == ack["message_ids"]
    assert (
        persist_chat_turn(owner, body.message, context, queued)["message_ids"] == ack["message_ids"]
    )
    assert _rows(runtime) == [("user", body.message), ("assistant", "本轮结果")]


@pytest.mark.parametrize("settlement", ["retry", "historical"])
def test_same_input_retry_repairs_original_chat_reply(runtime, monkeypatch, settlement):
    from app.application.agent_orchestrator.run_models import AgentRun
    from app.application.agent_runtime.chat import runtime_chat_payload
    from app.application.ai_chat.conversation_history import (
        persist_chat_turn,
        reconcile_queued_chat_reply,
    )
    from app.db.models.agent import AgentRunRecord
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest
    from app.infrastructure.tenant_scope import tenant_scope

    body = compat._prepare_compat_chat_body(runtime.actor.request, _body())
    context = body.context
    turn = context["turn_id"]
    owner = str(runtime.actor.user_id)
    run = AgentRun(user_id=owner, message=body.message, run_id="retry-run")
    original_key = canonical_digest({"turn_id": turn, "owner": owner})
    original = {"state": "queued", "turn_id": turn}
    run.metadata.update(
        runtime_context=context,
        runtime_type="xiaox",
        runtime_requests={original_key: original},
        _xiaox_input_data={"attachment_upload_ids": ["owned-file"]},
    )
    repository = runtime.compiled.repository
    repository.save(run)
    queued = runtime_chat_payload(
        {"run_id": run.run_id, "execution_state": "queued", "output": "已排队"}
    )
    ack = persist_chat_turn(owner, body.message, context, queued)
    previous = repository.get(run.run_id)
    run = copy.deepcopy(previous)
    blocked_result = {
        "run_id": run.run_id,
        "execution_state": "blocked",
        "ok": False,
        "reconciliation_required": True,
        "output": "需核对",
    }
    run.metadata["runtime_requests"][original_key].update(state="returned", result=blocked_result)
    run.status = "blocked"
    assert repository.save_if_unchanged(run, previous)
    persisted = repository.get(run.run_id)
    assert persisted.status == "blocked"
    assert persisted.metadata["runtime_requests"][original_key] == {
        "state": "returned",
        "turn_id": turn,
        "result": blocked_result,
    }
    assert reconcile_queued_chat_reply(context, turn, run.run_id)
    blocked = repository.get(run.run_id).to_dict()
    denied = copy.deepcopy(persisted)
    denied.status = "completed"
    with pytest.raises(ValueError, match="blocked → completed"):
        repository.save(denied)
    assert repository.get(run.run_id).to_dict() == blocked

    # A retry without an unresolved tool effect still enters the existing queue
    # and running checkpoints; a blocked snapshot cannot declare completion.
    if settlement == "retry":
        for status in ("queued", "running"):
            previous = repository.get(run.run_id)
            resumed = copy.deepcopy(previous)
            resumed.status = status
            assert repository.save_if_unchanged(resumed, previous)

    previous = repository.get(run.run_id)
    run = copy.deepcopy(previous)
    latest = {
        "run_id": run.run_id,
        "execution_state": "completed",
        "ok": True,
        "output": "校验后的答复",
    }
    retry_key = canonical_digest({"turn_id": "retry-turn", "owner": owner})
    run.metadata["runtime_requests"][retry_key] = {
        "state": "returned",
        "turn_id": "retry-turn",
        "result": latest,
    }
    run.metadata["_xiaox_queued_request"] = {
        "request_key": retry_key,
        "task": run.message,
        "input_data": run.metadata["_xiaox_input_data"],
        "answer_to_waiting_input": False,
    }
    run.final_output["xiaox_result"] = latest
    run.status = "completed"
    if settlement == "historical":
        # This is a pre-existing committed reply for transcript-only repair;
        # the ordinary writer above must reject the same state shortcut.
        from app.application.agent_orchestrator.business_harness import (
            ensure_terminal_business_result,
        )

        ensure_terminal_business_result(run)
        run.touch()
        with repository.transaction() as db:
            record = db.get(AgentRunRecord, run.run_id)
            record.status, record.updated_at = run.status, run.updated_at
            record.payload_json = json.dumps(run.to_dict(), ensure_ascii=False)
    else:
        assert repository.save_if_unchanged(run, previous)
    persisted = repository.get(run.run_id)
    assert persisted.status == "completed"
    assert persisted.metadata["runtime_requests"][retry_key] == {
        "state": "returned",
        "turn_id": "retry-turn",
        "result": latest,
    }
    assert persisted.final_output["xiaox_result"] == latest
    committed = persisted.to_dict()
    with tenant_scope(runtime.actor.tenant_id):
        history = store.get_history(
            session_id="boundary-session", user_id=runtime.actor.user_id, turn_id=turn
        )
    assert _rows(runtime) == [("user", body.message), ("assistant", "校验后的答复")]
    assert history["message_count"] == 2
    assert history["turn_receipt"]["status"] == "completed"
    assert history["turn_receipt"]["message_id"] == ack["message_ids"][1]
    assert [row["id"] for row in history["messages"]] == ack["message_ids"]
    delivered = repository.get(run.run_id).to_dict()
    delivery = delivered["metadata"]["delivery_receipts"][original_key]
    assert delivery["state"] == "delivered"
    assert delivery["message_ids"] == ack["message_ids"][1:]
    expected = copy.deepcopy(committed)
    expected["metadata"]["delivery_receipts"][original_key]["result_digest"] = canonical_digest(
        latest
    )
    assert delivered["updated_at"] >= committed["updated_at"]
    expected["updated_at"] = delivered["updated_at"]
    assert delivered == expected
    assert not reconcile_queued_chat_reply(context, turn, run.run_id)
    assert repository.get(run.run_id).to_dict() == delivered
    assert len(repository.list_recent(user_id=owner)) == 1
    assert runtime.compiled.transports == runtime.compiled.model_requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["offline", "online"])
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("withdraw", [False, True])
async def test_real_dispatch_captures_epoch_for_json_and_sse(
    runtime, monkeypatch, mode, streaming, withdraw
):
    contexts = []

    def execute(message, context):
        contexts.append(dict(context))
        assert context["_conversation_revision"] == 0
        assert message == body.message
        if mode == "offline" and withdraw:
            _withdraw_anchor()
        return {"success": True, "response": "reply", "run_id": "boundary-run"}

    monkeypatch.setattr(
        compat, "_business_action", lambda message, **kw: execute(message, kw["runtime_context"])
    )
    actual_persist = runtime.service._persist_chat_turn

    def persist_turn(*args):
        if mode == "online" and withdraw:
            _withdraw_anchor()
        return actual_persist(*args)

    persist = Mock(wraps=persist_turn)
    runtime.service._persist_chat_turn = persist
    body = _body(mode=mode)
    if mode == "offline":
        body.message = "  查询今天的考勤\n"
    _script_reply(runtime, body.message, "reply")
    runtime.compiled.on_turn = lambda binding: execute(binding.run.message, binding.context)
    payload = await _dispatch(runtime, body, streaming)
    if mode == "online":
        assert payload["execution_state"] == "queued"
        assert runtime.compiled.transports == []
        parent = await asyncio.to_thread(runtime.compiled.drain, payload["run_id"])
        assert parent.metadata["runtime_context"]["_conversation_revision"] == 0
        if withdraw:
            assert parent.final_output["xiaox_result"]["error_code"] == "conversation_changed"
        else:
            assert parent.status == "completed", parent.error
    assert len(contexts) == (0 if mode == "online" and withdraw else 1)
    assert persist.call_count == 1
    assert len(runtime.compiled.transports) == int(mode == "online" and not withdraw)
    assert not hasattr(runtime.service, "_try_handle_dynamic_workflow")
    assert payload["history_persistence"]["status"] == ("invalidated" if withdraw else "saved")
    assert _rows(runtime) == ([] if withdraw else [("user", body.message), ("assistant", "reply")])
    with runtime.actor.factory() as db:
        assert db.query(AIConversationSession).one().revision == int(withdraw)


@pytest.mark.parametrize("turn_id", ["", "  normalized-turn\n", "long-turn-" * 20])
def test_harness_turn_normalization_preserves_receipt_identity(runtime, turn_id):
    from app.application.agent_orchestrator.business_harness import ensure_business_harness_context

    original = _body()
    original.context["turn_id"] = turn_id
    body = compat._prepare_compat_chat_body(runtime.actor.request, original)
    assert memory.prepare_chat_turn(body.message, body.context) is None
    context = ensure_business_harness_context(body.context, message=body.message)
    payload = {"success": True, "response": "normalized receipt"}
    payload["history_persistence"] = persist_chat_turn("1", body.message, context, payload)
    memory.settle_chat_turn(body.message, context, payload, "completed")
    memory._path(memory.conversation_key(context)).unlink()
    replay = memory.prepare_chat_turn(body.message, original.context | context)
    assert replay["data"]["replay"] and replay["response"] == "normalized receipt"
    assert len(_rows(runtime)) == 2


@pytest.mark.asyncio
async def test_credential_identity_survives_sql_restore_and_rejects_changed_secret(runtime):
    message = " \npassword=fixture-alpha\n" + "long original " * 1000 + "  \n"
    body = compat._prepare_compat_chat_body(runtime.actor.request, _body(message=message))
    assert memory.prepare_chat_turn(message, body.context) is None
    payload = {"success": True, "response": "receipt"}
    payload["history_persistence"] = persist_chat_turn("1", message, body.context, payload)
    memory.settle_chat_turn(message, body.context, payload, "completed")
    key = memory.conversation_key(body.context)
    raw_projection = json.dumps(memory._read(key, body.context), ensure_ascii=False)
    assert "fixture-alpha" not in raw_projection
    memory._path(key).unlink()
    replay = memory.prepare_chat_turn(message, body.context)
    assert replay["data"]["replay"] and replay["response"] == "receipt"
    mismatch = memory.prepare_chat_turn(
        message.replace("fixture-alpha", "fixture-beta"), body.context
    )
    assert mismatch["success"] is False and mismatch["data"]["replay"]
    before = memory._read(key, body.context)
    memory.settle_chat_turn(
        message.replace("fixture-alpha", "fixture-beta"),
        body.context,
        {"response": "must not overwrite the original receipt"},
        "failed",
    )
    assert memory._read(key, body.context) == before
    assert _rows(runtime)[0][1] == message.replace("fixture-alpha", "[已隐藏]")
    before_transports = len(runtime.compiled.transports)
    rejected = await compat.execute_compat_chat(
        runtime.actor.request, _body(message=message.replace("fixture-alpha", "fixture-beta"))
    )
    assert rejected["success"] is False and len(_rows(runtime)) == 2
    assert len(runtime.compiled.transports) == before_transports
    assert not hasattr(runtime.service, "_try_handle_dynamic_workflow")


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_attachment_context_keeps_full_evidence_and_original_turn_identity(
    runtime, monkeypatch, streaming
):
    from app.application.attachment_evidence import evidence_system_block

    evidence = "owned attachment evidence " * 700 + "FINAL-EVIDENCE-MARKER"
    collect = AsyncMock(return_value={"evidence": evidence, "trace": [], "artifacts": []})
    monkeypatch.setattr("app.application.attachment_evidence.collect_evidence", collect)
    original = _body()
    original.context["artifact_ids"] = ["owned-artifact"]
    observed = []

    def execute(**kw):
        assert kw["message"] == original.message
        assert kw["context"]["_conversation_revision"] == 0
        assert kw["context"]["file_context"]["attachment_evidence"] == evidence_system_block(
            evidence
        )
        observed.append(kw["context"])
        return {"success": True, "response": "attachment reply"}

    _script_reply(runtime, original.message, "attachment reply")
    runtime.compiled.on_turn = lambda binding: execute(
        message=binding.run.message, context=binding.context
    )
    payload = await _dispatch(runtime, original, streaming)
    assert payload["history_persistence"]["status"] == "saved"
    assert payload["execution_state"] == "queued" and not observed
    parent = await asyncio.to_thread(runtime.compiled.drain, payload["run_id"])
    assert parent.status == "completed", parent.error
    assert len(observed) == 1 and collect.await_args.kwargs["store"].scope.owner_user_id == "1"
    (native_input,) = runtime.compiled.native_inputs
    assert "FINAL-EVIDENCE-MARKER" in native_input
    assert runtime.compiled.model_requests == []
    assert not hasattr(runtime.service, "_try_handle_dynamic_workflow")
    assert _rows(runtime) == [("user", original.message), ("assistant", "attachment reply")]
    context = observed[0]
    assert context["turn_id"] == "boundary-turn"
    replay = memory.prepare_chat_turn(original.message, context)
    assert replay["data"]["replay"] and replay["run_id"] == parent.run_id
    assert replay["execution_state"] == "queued"
    memory._path(memory.conversation_key(context)).unlink()
    replay = memory.prepare_chat_turn(original.message, context)
    assert replay["data"]["replay"] and replay["response"] == "attachment reply"
    assert len(runtime.compiled.transports) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_owned_attachment_preview_and_upload_reach_only_the_original_runtime(
    runtime, monkeypatch, tmp_path, streaming
):
    from io import BytesIO

    from app.application.attachment_artifacts.models import ArtifactRecord, ArtifactScope, SheetInfo
    from app.application.attachment_artifacts.store import ArtifactStore
    from app.application.elt.service_uploads import UploadServiceMixin
    from app.db.session import get_db
    from app.infrastructure.tenant_scope import tenant_scope

    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path))
    owner = runtime.actor
    artifact_id, foreign_id = "a" * 40, "f" * 40
    for account, identity, name in (
        (owner.user_id, artifact_id, "legacy-owned.csv"),
        (999, foreign_id, "foreign-secret.csv"),
    ):
        ArtifactStore(scope=ArtifactScope(str(account), str(owner.tenant_id))).save(
            ArtifactRecord(
                id=identity,
                name=name,
                suffix=".csv",
                size=40,
                sha1=identity,
                created_at="2026-11-15T10:00:00",
                sheets=[
                    SheetInfo(
                        name="rows",
                        columns=["name", "price"],
                        row_count=2,
                        rows_preview=[["owned-preview", "120"]],
                        truncated=True,
                    )
                ],
            )
        )
    with tenant_scope(owner.tenant_id), get_db() as db:
        upload = UploadServiceMixin().save_upload(
            db,
            owner_user_id=owner.user_id,
            file_name="canonical.csv",
            content_type="text/csv",
            stream=BytesIO(b"name,price\ncanonical-file,240\n"),
        )
    before_kernel = AsyncMock(side_effect=AssertionError("entrypoint must not run a model"))
    monkeypatch.setattr(
        "app.infrastructure.llm.invoke.chat_completion_openai_format", before_kernel
    )
    body = _body()
    body.context.update(
        artifact_ids=[artifact_id, foreign_id], attachment_upload_ids=[upload["upload_id"]]
    )
    _script_reply(runtime, body.message, "attachment reply")
    observed = []

    def inspect(binding):
        context = binding.context
        assert context["attachment_upload_ids"] == [upload["upload_id"]]
        assert context["file_context"]["attachment_manifest"] == [
            {"id": artifact_id, "name": "legacy-owned.csv", "suffix": ".csv"}
        ]
        preview = context["file_context"]["attachment_evidence"]
        assert "owned-preview" in preview and "不代表已读取完整文件" in preview
        assert "foreign-secret" not in preview
        attachments = binding.run.metadata["runtime_goal_contract"]["request"]["attachments"]
        assert (
            len(attachments) == 1 and attachments[0]["metadata"]["upload_id"] == upload["upload_id"]
        )
        assert "canonical-file" in json.dumps(attachments)
        observed.append(binding.run.run_id)

    runtime.compiled.on_turn = inspect
    payload = await _dispatch(runtime, body, streaming)
    assert payload["execution_state"] == "queued" and not observed
    before_kernel.assert_not_called()
    parent = await asyncio.to_thread(runtime.compiled.drain, payload["run_id"])
    assert parent.status == "completed", parent.error
    assert observed == [parent.run_id]
    assert len(runtime.compiled.transports) == 1
    (native_input,) = runtime.compiled.native_inputs
    assert upload["upload_id"] in native_input
    assert "name,price" in native_input and "canonical-file,240" in native_input
    assert "owned-preview" in native_input and "foreign-secret" not in native_input
    assert runtime.compiled.model_requests == []
    before_kernel.assert_not_called()


@pytest.mark.asyncio
async def test_failed_ack_stays_cached_until_explicit_save_only_repair(runtime, monkeypatch):
    from app.neuro_bus import application_neuro_bridge as bridge

    observed = []
    monkeypatch.setattr(bridge, "neuro_notify_chat_received", lambda *args: observed.append(args))
    monkeypatch.setattr(bridge, "neuro_notify_chat_completed", lambda *args: observed.append(args))
    message = " \npassword=fixture-repair\n" + "long source " * 1000 + "  \n"
    _script_reply(runtime, message, "receipt")
    actual_persist = runtime.service._persist_chat_turn

    def lost_ack(*args):
        actual_persist(*args)
        raise TimeoutError("simulated acknowledgement loss")

    runtime.service._persist_chat_turn = Mock(side_effect=lost_ack)
    payload = await compat.execute_compat_chat(runtime.actor.request, _body(message=message))
    assert runtime.service._persist_chat_turn.call_count == 1
    assert payload["history_persistence"]["status"] == "failed"
    received, returned = observed
    assert received[3]["turn_id"] == returned[3]["turn_id"] == "boundary-turn"
    assert received[3]["task_id"] == returned[3]["task_id"]
    assert returned[2]["history_persistence"]["status"] == "failed"
    assert returned[4] == payload["execution_state"]
    context = compat._prepare_compat_chat_body(
        runtime.actor.request, _body(message=message)
    ).context
    receipt = memory.stored_turn_receipt(context, "boundary-turn")
    assert receipt["message"] == message.replace("fixture-repair", "[已隐藏]")
    assert receipt["payload"]["history_persistence"]["status"] == "failed"
    acknowledgement = retry_stored_chat_turn(context, "boundary-turn", 0)
    assert acknowledgement["saved"] and len(_rows(runtime)) == 2
    replay = memory.prepare_chat_turn(message, context)
    assert replay["history_persistence"]["status"] == "saved"
    memory._path(memory.conversation_key(context)).unlink()
    assert memory.prepare_chat_turn(message, context)["data"]["replay"]


@pytest.mark.parametrize("settlement_fails", [False, True])
def test_runtime_error_keeps_original_failure_and_turn_observation(
    runtime, monkeypatch, caplog, settlement_fails
):
    from app.neuro_bus import application_neuro_bridge as bridge

    received, returned = Mock(), Mock()
    monkeypatch.setattr(bridge, "neuro_notify_chat_received", received)
    monkeypatch.setattr(bridge, "neuro_notify_chat_completed", returned)
    monkeypatch.setattr("app.application.agent_runtime.chat.is_offline", lambda mode: False)
    failure = TimeoutError("test runtime unavailable")
    monkeypatch.setattr(
        "app.application.agent_runtime.chat.run_runtime_chat", Mock(side_effect=failure)
    )
    storage_failure = OSError("test dialogue storage unavailable")
    if settlement_fails:
        monkeypatch.setattr(memory, "settle_chat_turn", Mock(side_effect=storage_failure))
    message = "test turn"
    context = compat._prepare_compat_chat_body(runtime.actor.request, _body(message=message)).context

    with pytest.raises(TimeoutError) as error:
        runtime.service.process_chat(str(runtime.actor.user_id), message, context)

    assert error.value is failure
    received.assert_called_once()
    returned.assert_called_once()
    start, end = received.call_args.args, returned.call_args.args
    assert end[2] == {"success": False} and end[4] == "failed"
    assert start[3]["turn_id"] == end[3]["turn_id"] == "boundary-turn"
    assert start[3]["task_id"] == end[3]["task_id"]
    diagnostics = [r for r in caplog.records if r.exc_info and r.exc_info[1] is storage_failure]
    if settlement_fails:
        assert len(diagnostics) == 1
        assert diagnostics[0].turn_id == end[3]["turn_id"]
        assert diagnostics[0].task_id == end[3]["task_id"]
    else:
        assert not diagnostics


@pytest.mark.parametrize("raw", [
    '{"nested":' + '[' * 10000 + '0' + ']' * 10000 + '}',
    '{broken',
], ids=["deeply-nested", "invalid-json"])
def test_chat_evidence_isolates_damaged_history_metadata(history_store, raw):
    from app.application.ai_chat.chat_evidence import prepare_chat_evidence
    from app.application import task_conversation_store
    from app.domain.shared_services.conversation_service import read_chat_metadata

    scope = {"session_id": "damaged-history", "user_id": 41}
    before = history_store.save_message(**scope, role="user", content="之前的正文")
    damaged = history_store.save_message(**scope, role="assistant", content="原始回复")
    after = history_store.save_message(
        **scope, role="assistant", content="后续回复",
        metadata=json.dumps({"clarification_candidates": [{"id": 11, "name": "甲"}]}),
    )
    history_store.save_message(session_id="other-history", user_id=42, role="user", content="其他用户")
    assert read_chat_metadata(raw) is None
    with task_conversation_store.get_db() as db:
        db.get(AIConversation, damaged).conversation_metadata = raw
        db.commit()

    result = prepare_chat_evidence(
        object(),
        {"local_user_id": 41, "actor_id": 41, "session_id": scope["session_id"]},
        "就第一个",
    )
    assert result["_chat_history_ids"] == [before, damaged, after]
    rows = result["_chat_history_messages"]
    assert rows[0]["content"] == "之前的正文"
    assert rows[1]["content"] == "原始回复"
    assert "1. 甲（#11）" in rows[2]["content"]
    with task_conversation_store.get_db() as db:
        assert db.get(AIConversation, damaged).conversation_metadata == raw


@pytest.mark.parametrize("field,value", [
    ("status", ["completed"]),
    ("run_id", "\ud800"),
    ("turn_id", "\ud800"),
], ids=["status-shape", "run-surrogate", "turn-surrogate"])
def test_restore_snapshot_discards_invalid_projection_without_erasing_scope(field, value):
    def row(scope, damaged=False):
        harness = {"recall_bound": True, "conversation_key": scope,
                   "turn_id": "turn-1", "run_id": "run-1"}
        summary = {"status": "completed"}
        if damaged:
            (summary if field == "status" else harness)[field] = value
        return {"role": "assistant", "content": scope,
                "metadata": json.dumps({"business_harness": harness, "summary": summary}),
                "timestamp": None}

    restored = memory._restore_snapshot(
        {"messages": [row("foreign", True), row("local", True), row("local")]},
        key="local",
    )
    damaged, healthy = restored["turns"]
    assert damaged["content"] == healthy["content"] == "local"
    assert damaged["status"] == "unknown"
    assert damaged["turn_id"] == ""
    assert damaged["payload"]["run_id"] is None
    assert healthy["status"] == "completed"
    assert restored["receipts"]["turn-1"]["payload"]["run_id"] == "run-1"
    assert set(restored["receipts"]) == {"turn-1"}
    json.dumps(restored, ensure_ascii=False).encode("utf-8")
