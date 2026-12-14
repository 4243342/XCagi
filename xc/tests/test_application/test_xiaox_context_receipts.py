"""Original request usage and matching native route context receipts."""

import json

import httpx
import pytest

from app.application.agent_orchestrator.run_models import AgentRun
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_http_runtime import use_model_transport
from tests.fixtures.xiaox_model_gateway import gateway as gateway
from tests.fixtures.xiaox_model_gateway import post


@pytest.mark.parametrize(("capacity", "inputs"), [(32000, 1500), (16000, 2400)])
def test_context_observation_reads_only_the_original_physical_request(
    gateway, capacity, inputs, tmp_path
):
    from dataclasses import replace
    from app.application.agent_orchestrator.trace_payloads import runtime_model_observation
    from app.application.agent_runtime.chat import runtime_chat_payload
    from app.application.agent_runtime.gateway import public_runtime_result
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository

    client, store, calls, response, app = gateway
    route = replace(app.state.xiaox_model_route, context_window=capacity)
    app.state.xiaox_model_route = route
    metadata = store.binding.metadata
    metadata.update(
        runtime_config=route.runtime_identity(),
        generation=1,
        _native_context_config={
            "generation": 1,
            "route_identity": route.identity,
            "window": capacity,
            "compact_at": capacity - 4000,
        },
    )
    response["usage"] = {"input_tokens": inputs, "output_tokens": 21, "total_tokens": inputs + 21}

    def upstream(request):
        calls.append(request)
        return httpx.Response(200, json=response)

    use_model_transport(app, upstream)
    assert post(client, input="private original input").status_code == 200
    [request_id] = metadata["model_requests"]
    obs = runtime_model_observation(store.run)
    actual = obs["context_capacity"]
    assert actual["request_id"] == request_id and actual["attempt"] == 1
    assert actual["route_identity"] == route.identity
    assert actual["recent_input"] == inputs and actual["window_capacity"] == capacity
    assert actual["auto_compact_at"] == capacity - 4000 and actual["current_remaining"] is None
    assert actual["status"] == "observed" and actual["observed_at"] > 0
    assert actual["recent_input_ratio"] == round(inputs / capacity, 6)
    app.state.xiaox_model_route = replace(route, context_window=capacity + 1000)
    metadata["model_requests"]["late-verification"] = {
        "started_at": actual["observed_at"] + 10,
        "purpose": "verification",
        "state": "completed",
    }
    metadata["model_requests"]["late-old"] = {
        **metadata["model_requests"][request_id],
        "started_at": 0,
        "_context_window": 9000,
    }
    db = "sqlite:///" + str(tmp_path / "original-run.sqlite")
    writer = create_engine(db)
    from app.application.agent_runtime.verification_budget import time_budget_write

    with time_budget_write(store.run.run_id):
        SQLAlchemyAgentRunRepository(session_factory=sessionmaker(bind=writer)).save(store.run)
    writer.dispose()
    reader = create_engine(db)
    archived = SQLAlchemyAgentRunRepository(session_factory=sessionmaker(bind=reader)).get(
        store.run.run_id
    )
    reader.dispose()
    assert archived is not None
    before = archived.to_dict()
    assert runtime_model_observation(archived)["context_capacity"] == actual
    assert (
        runtime_chat_payload({"ok": True, "run_id": archived.run_id, "output": "read only", **obs})[
            "data"
        ]["context_capacity"]
        == actual
    )
    assert public_runtime_result(actual) == actual
    assert "private original input" not in json.dumps(actual)
    assert archived.to_dict() == before and len(calls) == 1 and len(store.run.llm_calls) == 1


@pytest.mark.parametrize(
    "change",
    [
        "failed",
        "unknown",
        "identity",
        "missing_usage",
        "absent_capacity",
        "different_basis",
        "mixed",
        "verification_only",
    ],
)
def test_incomplete_context_facts_never_invent_remaining_or_ratio(change):
    from app.application.agent_orchestrator.trace_payloads import runtime_model_observation

    row = {
        "purpose": "execution",
        "started_at": 1,
        "attempt": 1,
        "state": "completed",
        "gateway_kind": "responses",
        "model_identity_verified": True,
        "route_identity": "1" * 64,
        "_context_window": 5000,
        "_context_input_kind": "text",
        "_context_input_receipt": {
            "basis": "responses.usage.input_tokens",
            "count": 12,
            "observed_at": 2,
        },
        "usage": {"prompt_tokens": 12, "completion_tokens": 1, "total_tokens": 13},
    }
    if change in {"failed", "unknown"}:
        row["state"] = change
    if change == "identity":
        row["model_identity_verified"] = False
    if change == "missing_usage":
        row["usage"].pop("completion_tokens")
    if change == "absent_capacity":
        row.pop("_context_window")
    if change == "different_basis":
        row["_context_input_receipt"]["basis"] = "wire_bytes"
    if change == "mixed":
        row["_context_input_kind"] = "mixed_or_unknown"
    if change == "verification_only":
        row["purpose"] = "verification"
    run = AgentRun(
        user_id="x",
        message="observe",
        metadata={"xiaox_runtime": {"model_requests": {"request": row}}},
    )
    result = runtime_model_observation(run)["context_capacity"]
    assert result["current_remaining"] is None and result["recent_input_ratio"] is None
    assert result["recent_input"] == (12 if change in {"mixed", "absent_capacity"} else None)
    if change == "absent_capacity":
        assert result["window_capacity"] is None
    if change == "verification_only": assert result["request_id"] == ""
