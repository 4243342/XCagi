"""Real management policy, LangGraph and SQL receipts over a simulated gateway."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from modstore_server import auth_service, employee_runtime, llm_catalog, models
from modstore_server import xiaoc_life_api as life_api
from modstore_server import xiaoc_life_reconciliation as reconciliation
from modstore_server import xiaoc_life_runtime as runtime
from modstore_server import xiaoc_life_store as life
from modstore_server.db.llm_chat import LlmCallLog, LlmClientRequest
from modstore_server.db.xiaoc_life import XiaoCLifeEvent, XiaoCLifeState
from modstore_server.employee_runtime import load_employee_pack_resolved
from modstore_server.infrastructure import http_clients
from tests.platform_model_support import isolated as isolated
from tests.test_strategic_portfolio import database as database
from tests.test_strategic_portfolio import seed_owner

MODEL = "xcmax-doubao-code"  # Deliberately different from the old guessed bench model.
PROMPT_TOKENS, COMPLETION_TOKENS = 137, 29


@pytest.fixture
def gateway_life(database, monkeypatch, tmp_path):
    for module in (life, life_api, reconciliation, models, auth_service):
        monkeypatch.setattr(module, "get_session_factory", lambda: database)
    # This fixture shares the SQL setup with the employee integration tests;
    # restore its pack seam so only gateway HTTP is simulated here.
    monkeypatch.setattr(
        employee_runtime, "load_employee_pack_resolved", load_employee_pack_resolved
    )
    seed_owner(database)
    key = "sk-life-gateway-fixture-" + tmp_path.name
    monkeypatch.setenv("LITELLM_MASTER_KEY", key)
    monkeypatch.setenv("LITELLM_BASE_URL", "http://127.0.0.1:14000")
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    for name in (
        "MODSTORE_SLO_REPORT_PATH",
        "MODSTORE_INTENT_REPORT_PATH",
        "MODSTORE_LEGACY_REPORT_PATH",
        "MODSTORE_DOMAIN_AUDIT_PATH",
    ):
        monkeypatch.setenv(name, str(tmp_path / "unavailable-report.json"))
    monkeypatch.setattr(llm_catalog, "_cache", {})
    monkeypatch.setattr(llm_catalog, "_last_force_refresh", {})
    monkeypatch.setattr(http_clients, "_external_async_client", None)
    gateway = {
        "calls": [],
        "max_budget": 100.0,
        "budget_http_status": 200,
        "attempt_headers": {
            "x-litellm-attempted-retries": "0",
            "x-litellm-attempted-fallbacks": "0",
        },
    }

    def respond(request):
        gateway["calls"].append(request)
        assert request.url.host == "127.0.0.1" and request.url.port == 14000
        assert request.headers["Authorization"] == f"Bearer {key}"
        assert key not in str(request.url)
        if request.url.path == "/v1/models":
            assert request.method == "GET"
            return httpx.Response(
                200,
                json={"object": "list", "data": [{"id": MODEL, "type": "chat"}]},
            )
        if request.url.path == "/model/info":
            assert request.method == "GET"
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "model_name": MODEL,
                            "model_info": {
                                "mode": "chat",
                                "max_input_tokens": 128000,
                                "max_output_tokens": 4096,
                            },
                        }
                    ]
                },
            )
        if request.url.path == "/global/spend":
            assert request.method == "GET"
            return httpx.Response(
                gateway["budget_http_status"],
                # The reporting window must not replace current-window spend.
                json={"max_budget": gateway["max_budget"], "spend": 999999.0},
            )
        if request.url.path == "/user/info":
            assert request.method == "GET"
            assert dict(request.url.params) == {"user_id": "litellm-proxy-budget"}
            if "record_error" in gateway:
                return httpx.Response(
                    gateway["record_error"], json={"detail": f"private-fixture {request.url} {key}"}
                )
            return httpx.Response(
                200,
                json={
                    "user_id": "litellm-proxy-budget",
                    "user_info": {
                        "user_id": "litellm-proxy-budget",
                        "max_budget": gateway["max_budget"],
                        "spend": gateway.get("spend", 10.0),
                        "budget_duration": "30d",
                        "budget_reset_at": (life.utcnow() + timedelta(days=1)).isoformat(),
                    },
                },
            )
        assert request.method == "POST" and request.url.path == "/v1/chat/completions"
        body = json.loads(request.content)
        assert body["model"] == MODEL
        if MODEL == "xcmax-xiaomi-fast" and gateway.get("management_grant"):
            assert body["response_format"] == {"type": "json_object"}
        else:
            assert "response_format" not in body
        observations = json.loads(body["messages"][1]["content"])["observations"]
        asset_refs = [
            item["ref"] for item in observations if item["ref"].startswith("company:assets:")
        ]
        assert len(asset_refs) == 1
        ref = asset_refs[0]
        # Both durable reservations must already exist before outbound HTTP.
        with database() as session:
            pending = session.scalars(
                select(LlmClientRequest).where(
                    LlmClientRequest.client_request_id.startswith("strategy-discovery-"),
                    LlmClientRequest.state == "processing",
                )
            ).one()
            assert pending.state == "processing"
            receipt = json.loads(pending.done_json)
            admission = receipt["admission"]
            assert admission["source"] == "litellm_proxy_budget_api"
            active = json.loads(session.get(XiaoCLifeState, life.IDENTITY_ID).state_json)[
                "active_cycle"
            ]
            if gateway.get("management_grant"):
                assert admission["budget_source"] == "xiaoc_management_planning_unlimited"
                assert "remaining_percent" not in admission
                assert admission["management_grant"] == {
                    "grant_revision": active["policy_revision"],
                    "cycle_id": active["cycle_id"],
                    "policy_revision": active["policy_revision"],
                    "owner_user_id": active["owner_user_id"],
                    "deadline": active["deadline"],
                }
            else:
                assert admission["budget_source"] == "existing_platform_gateway_budget"
                assert admission["remaining_percent"] == 90
            assert any(
                step.get("request_id") == pending.client_request_id for step in active["steps"]
            )
            gateway["request_id"] = pending.client_request_id
        if gateway.get("denied"):
            return httpx.Response(403)
        decision = {
            "action": "propose",
            "summary": "根据已读取的模型目录提出验证任务。",
            "evidence_refs": [ref],
            "goal": {
                "title": "验证网关模型交付能力",
                "description": "在独立任务授权后核验模型能力，记录原始结果。",
                "evidence_refs": [ref],
            },
            "interests": [],
            "self_assessment": None,
        }
        headers = httpx.Headers(gateway["attempt_headers"])
        headers.update(gateway.get("response_headers", {}))
        return httpx.Response(
            200,
            headers=headers,
            json={
                "id": "chatcmpl-life-gateway",
                "object": "chat.completion",
                "model": MODEL,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": json.dumps(decision)},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": PROMPT_TOKENS,
                    "completion_tokens": COMPLETION_TOKENS,
                    "total_tokens": PROMPT_TOKENS + COMPLETION_TOKENS,
                },
                **gateway.get("response_overrides", {}),
            },
        )

    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(httpx.AsyncClient, "_transport_for_url", lambda _self, _url: transport)
    app = FastAPI()
    app.include_router(life_api.router)
    try:
        with TestClient(app) as client:
            client.headers["Authorization"] = "Bearer " + auth_service.create_access_token(
                7, "portfolio-owner", is_admin=True
            )
            current = client.get("/life").json()
            configured = client.put(
                "/life",
                json={
                    "expected_revision": current["revision"],
                    "level": 5,
                    "policy": {
                        "daily_token_limit": 100_000,
                        "daily_cycle_limit": 4,
                        "exploration_percent": 0,
                        "authorization_expires_at": (life.utcnow() + timedelta(days=1)).isoformat(),
                    },
                },
            )
            assert configured.status_code == 200, configured.text
            gateway["client"] = client
            yield gateway
    finally:
        if http_clients._external_async_client is not None:
            asyncio.run(http_clients._external_async_client.aclose())


def _management_mode(gateway):
    client = gateway["client"]
    state = client.get("/life").json()
    response = client.put("/life", json={"expected_revision": state["revision"], "level": 4})
    assert response.status_code == 200
    policy = {
        "daily_token_unlimited": True,
        "daily_token_limit": 0,
        "management_planning_unlimited": True,
    }
    response = client.put(
        "/life", json={"expected_revision": response.json()["revision"], "policy": policy}
    )
    assert response.status_code == 200, response.text
    snapshot = response.json()
    assert (
        snapshot["policy"]["authorization_expires_at"]
        == state["policy"]["authorization_expires_at"]
    )
    assert snapshot["policy"]["management_planning_unlimited"] is True
    return snapshot


@pytest.mark.parametrize("management", [False, True])
def test_default_gateway_cognition_settles_both_ledgers_and_repeated_ticks_are_idle(
    gateway_life, database, management
):
    gateway = gateway_life
    if management:
        _management_mode(gateway)
        gateway.update(max_budget=0.0, record_error=404, management_grant=True)
    state = asyncio.run(runtime.tick_async())
    cycle = next(event for event in state["events"] if event["id"].startswith("cycle:"))
    total = PROMPT_TOKENS + COMPLETION_TOKENS
    assert cycle["status"] == "completed", cycle
    assert cycle["model"] == f"litellm/{MODEL}" and cycle["actual_tokens"] == total
    assert state["budget"]["used_tokens"] == total and state["budget"]["reserved_tokens"] == 0
    assert state["budget"]["cycles"] == 1 and state["unknown_usage"] is False
    assert len(state["goals"]) == 1 and state["goals"][0]["status"] == "proposed"
    assert "decision_id" not in state["goals"][0]
    assert state["goals"][0]["evidence_refs"][0] in cycle["evidence_refs"]
    with database() as session:
        request = session.scalars(
            select(LlmClientRequest).where(
                LlmClientRequest.client_request_id == gateway["request_id"]
            )
        ).one()
        assert request.state == "completed"
        receipt = json.loads(request.done_json)
        assert receipt == cycle["details"]["model_receipts"][0]
        assert receipt["status"] == "settled" and receipt["actual_tokens"] == total
        assert receipt["cost_basis"] == "gateway_reported_token_usage_not_supplier_invoice"
        assert receipt["supplier_cost_cents"] is None
        call = session.scalars(select(LlmCallLog)).one()
        assert (call.provider, call.model, call.user_id) == ("litellm", MODEL, 7)
        assert (call.prompt_tokens, call.completion_tokens) == (PROMPT_TOKENS, COMPLETION_TOKENS)
        assert call.total_tokens == total and call.estimated is False
        assert call.hold_no == gateway["request_id"][-64:]
        assert session.scalar(select(func.count()).select_from(XiaoCLifeState)) == 1
    paths = [request.url.path for request in gateway["calls"]]
    assert "/v1/models" in paths
    assert "/model/info" in paths
    assert paths[-3:] == ["/global/spend", "/user/info", "/v1/chat/completions"]
    before = len(gateway["calls"])
    for _ in range(2):
        assert asyncio.run(runtime.tick_async())["status"] == "idle"
    assert len(gateway["calls"]) == before
    after = gateway["client"].get("/life").json()
    assert after["budget"] == state["budget"] and after["goals"] == state["goals"]
    with database() as session:
        assert session.scalar(select(func.count()).select_from(LlmCallLog)) == 1
        assert (
            session.scalar(
                select(func.count())
                .select_from(XiaoCLifeEvent)
                .where(XiaoCLifeEvent.id.startswith("cycle:"))
            )
            == 1
        )


@pytest.mark.parametrize("management", [False, True])
def test_gateway_budget_does_not_settle_unverified_attempts_or_release_the_life_hold(
    gateway_life, database, management
):
    if management:
        _management_mode(gateway_life)
        gateway_life.update(max_budget=0, record_error=404, management_grant=True)
    gateway_life["attempt_headers"] = {}
    state = asyncio.run(runtime.tick_async())
    cycle = next(event for event in state["events"] if event["id"].startswith("cycle:"))
    assert cycle["status"] == "unknown"
    assert state["unknown_usage"] is True and not state["goals"]
    assert state["budget"]["used_tokens"] == 0 and state["budget"]["reserved_tokens"] > 0
    with database() as session:
        request = session.scalar(
            select(LlmClientRequest).where(
                LlmClientRequest.client_request_id == gateway_life["request_id"]
            )
        )
        receipt = json.loads(request.done_json)
        assert request.state == receipt["status"] == "unknown"
        assert receipt["gateway_attempts_verified"] is False
        assert receipt["actual_tokens"] is None
    asyncio.run(runtime.tick_async())
    assert sum(request.method == "POST" for request in gateway_life["calls"]) == 1


@pytest.mark.parametrize(
    ("changes", "diagnostic", "summary"),
    [
        ({"max_budget": 0}, "litellm_budget_unknown", "无法核实"),
        ({"max_budget": 0, "record_error": 404}, "litellm_budget_record_not_found", "未查到"),
        ({"budget_http_status": 500}, "litellm_budget_unknown", "无法核实"),
        ({"budget_http_status": 404}, "litellm_budget_unknown", "无法核实"),
        ({"record_error": 403}, "litellm_budget_unknown", "无法核实"),
        ({"budget_http_status": 206, "record_error": 404}, "litellm_budget_unknown", "无法核实"),
        ({"record_error": 404}, "litellm_budget_record_not_found", "未查到"),
        ({"spend": 80.001}, "litellm_budget_below_minimum", "预算余量低于"),
        ({"spend": 100.0}, "litellm_budget_below_minimum", "预算余量低于"),
    ],
)
def test_gateway_without_verified_budget_blocks_cognition_before_model_request(
    gateway_life, database, changes, diagnostic, summary
):
    gateway = gateway_life
    gateway.update(changes)
    state = asyncio.run(runtime.tick_async())
    cycle = next(event for event in state["events"] if event["id"].startswith("cycle:"))
    assert cycle["status"] == "blocked", cycle
    assert cycle["details"]["reason"] == "platform_quota_unknown_or_exhausted"
    assert cycle["details"].get("quota_diagnostic") == diagnostic
    assert summary in cycle["summary"]
    serialized = json.dumps(cycle)
    for private in ("private-fixture", "127.0.0.1", "/user/info", "sk-life-gateway-fixture-"):
        assert private not in serialized
    paths = [request.url.path for request in gateway["calls"]]
    assert paths.count("/global/spend") == 1
    assert paths.count("/user/info") == int(200 <= gateway["budget_http_status"] < 300)
    assert cycle["actual_tokens"] == 0 and cycle["details"]["steps"] == []
    assert state["budget"]["used_tokens"] == state["budget"]["reserved_tokens"] == 0
    assert not state["goals"] and state["unknown_usage"] is False
    assert any(request.url.path == "/v1/models" for request in gateway["calls"])
    assert all(request.method == "GET" for request in gateway["calls"])
    with database() as session:
        assert session.scalar(select(func.count()).select_from(LlmCallLog)) == 0
        assert session.scalar(select(func.count()).select_from(LlmClientRequest)) == 0
    before = len(gateway["calls"])
    assert asyncio.run(runtime.tick_async())["status"] == "idle"
    assert len(gateway["calls"]) == before


@pytest.mark.parametrize(
    "response_overrides,response_headers",
    [
        ({"usage": {}}, {}),
        ({"usage": {"completion_tokens": COMPLETION_TOKENS}}, {}),
        ({"model": "different-upstream-model"}, {}),
        ({}, {"X-LiteLLM-Attempted-Fallbacks": "1"}),
        ({}, {"X-LiteLLM-Attempted-Fallbacks": "unreported"}),
    ],
)
def test_unverified_gateway_receipt_retains_both_holds_without_replaying(
    gateway_life, database, response_overrides, response_headers
):
    gateway = gateway_life
    gateway.update(response_overrides=response_overrides, response_headers=response_headers)
    state = asyncio.run(runtime.tick_async())
    cycle = next(event for event in state["events"] if event["id"].startswith("cycle:"))
    assert cycle["status"] == "unknown" and cycle["actual_tokens"] is None
    assert cycle["details"]["reason"] == "model_usage_unknown"
    assert state["unknown_usage"] is True and not state["goals"]
    assert state["budget"]["used_tokens"] == 0 and state["budget"]["reserved_tokens"] > 0
    with database() as session:
        requests = session.scalars(
            select(LlmClientRequest).where(
                LlmClientRequest.client_request_id.in_(
                    [gateway["request_id"], "strategy-planning-slot"]
                )
            )
        ).all()
        assert len(requests) == 2 and all(row.state == "unknown" for row in requests)
        for row in requests:
            receipt = json.loads(row.done_json)
            assert receipt == cycle["details"]["model_receipts"][0]
            assert receipt["actual_tokens"] is None and receipt["reserved_tokens"] > 0
        call = session.scalars(select(LlmCallLog)).one()
        assert call.status == "strategy_planning_unknown" and call.estimated is True
    before = len(gateway["calls"])
    assert asyncio.run(runtime.tick_async())["status"] == "idle"
    after = gateway["client"].get("/life").json()
    assert after["unknown_usage"] is True and after["budget"] == state["budget"]
    assert len(gateway["calls"]) == before


@pytest.mark.parametrize(
    "changes",
    [
        {"max_budget": 0, "record_error": 403},
        {"max_budget": 0, "budget_http_status": 500, "record_error": 404},
        {"max_budget": 0},
        {"max_budget": 10, "record_error": 404},
        {"max_budget": 10, "spend": 9},
        {"max_budget": 10, "spend": 10},
    ],
)
def test_management_grant_cannot_override_other_platform_limits_or_bad_readback(
    gateway_life, changes
):
    _management_mode(gateway_life)
    gateway_life.update(changes)
    state = asyncio.run(runtime.tick_async())
    cycle = next(event for event in state["events"] if event["id"].startswith("cycle:"))
    assert cycle["status"] == "blocked"
    assert cycle["details"]["reason"] == "platform_quota_unknown_or_exhausted"
    assert all(req.method == "GET" for req in gateway_life["calls"])
    assert state["budget"]["used_tokens"] == state["budget"]["reserved_tokens"] == 0


def test_management_grant_does_not_authorize_non_life_portfolio(gateway_life):
    from modstore_server.strategic_portfolio_usage import planning_admission

    _management_mode(gateway_life)
    gateway_life.update(max_budget=0, record_error=404)
    assert asyncio.run(planning_admission("litellm", MODEL, owner_user_id=7)) is None
    assert all(req.method == "GET" for req in gateway_life["calls"])


def test_explicit_denial_isolated_without_replay_or_synthetic_settlement(
    gateway_life, database, monkeypatch
):
    from scripts import hold_rejected_planning as ops

    _management_mode(gateway_life)
    gateway_life.update(max_budget=0, record_error=404, management_grant=True, denied=True)
    state = asyncio.run(runtime.tick_async())
    assert state["unknown_usage"]
    request = gateway_life["request_id"]
    with database() as session:
        entry = session.scalar(
            select(LlmClientRequest).where(LlmClientRequest.client_request_id == request)
        )
        previous = entry.done_json
        binding = json.loads(previous)["transport_binding"]
    rejection = {
        "request": request,
        "model": MODEL,
        "start": binding["started_at"],
        "end": binding["started_at"],
        "denied": False,
    }
    replacement = "xcmax-xiaomi-fast"
    monkeypatch.setattr(ops, "denial", lambda _: rejection)
    with pytest.raises(ValueError):
        ops.isolate(request, replacement, apply=True)
    rejection["denied"] = True
    with pytest.raises(ValueError):
        ops.isolate(request, replacement, apply=True)
    with monkeypatch.context() as patch:
        future = life.utcnow() + timedelta(minutes=2)
        patch.setattr(life, "utcnow", lambda: future)
        with pytest.raises(ValueError):
            ops.isolate(request, MODEL, apply=True)
        assert ops.isolate(request, replacement) == "verified"
        assert life.read_state()["unknown_usage"]
        assert ops.isolate(request, replacement, apply=True) == "held_rejection"
        with pytest.raises(ValueError):
            ops.isolate(request, replacement, apply=True)
    held = life.read_state()
    assert held["isolated_planning_hold"]["reserved_tokens"] == state["budget"]["reserved_tokens"]
    assert not held["goals"] and held["budget"]["used_tokens"] == 0
    with database() as session:
        entry = session.scalar(
            select(LlmClientRequest).where(LlmClientRequest.client_request_id == request)
        )
        assert entry.state == "held_rejection" and entry.done_json == previous
    gateway_life["denied"] = False
    monkeypatch.setitem(globals(), "MODEL", replacement)
    monkeypatch.setattr(llm_catalog, "_cache", {})
    life._mutate(lambda data, _: data.update(next_wake_at=None))
    result = asyncio.run(runtime.tick_async())
    assert result["budget"]["used_tokens"] == PROMPT_TOKENS + COMPLETION_TOKENS
    assert gateway_life["request_id"] != request
    assert len([r for r in gateway_life["calls"] if r.method == "POST"]) == 2
    assert result["isolated_planning_hold"] == held["isolated_planning_hold"]
    assert (
        next(e for e in result["events"] if e["model"] == f"litellm/{replacement}")["status"]
        == "completed"
    )
    body = json.loads(gateway_life["calls"][-1].content)
    assert "1-3 exact refs" in json.loads(body["messages"][1]["content"])["output_contract"]


def test_invalid_decision_diagnostics_exclude_model_content_and_extra_names(gateway_life):
    _management_mode(gateway_life)
    invalid = {
        "action": "wait",
        "summary": "sensitive-sample",
        "evidence_refs": ["x"] * 9,
        "untrusted-name": "sensitive-sample",
    }
    gateway_life.update(
        max_budget=0,
        record_error=404,
        management_grant=True,
        response_overrides={
            "choices": [{"message": {"role": "assistant", "content": json.dumps(invalid)}}]
        },
    )
    state = asyncio.run(runtime.tick_async())
    cycle = next(row for row in state["events"] if row["kind"] == "enterprise")
    assert cycle["status"] == "failed"
    assert cycle["actual_tokens"] == PROMPT_TOKENS + COMPLETION_TOKENS
    assert sorted(cycle["details"]["decision_validation"], key=lambda issue: issue["field"]) == [
        {"field": "decision", "type": "extra_forbidden"},
        {"field": "evidence_refs", "type": "too_long"},
    ]
    assert "sensitive-sample" not in json.dumps(cycle)
    assert "untrusted-name" not in json.dumps(cycle)
    assert not state["goals"] and state["budget"]["reserved_tokens"] == 0


def test_uncited_alternative_is_not_adopted_or_retried(gateway_life):
    _management_mode(gateway_life)
    invalid = {
        "action": "propose",
        "summary": "sensitive-proposal",
        "evidence_refs": ["a"],
        "goal": {"title": "primary", "description": "read", "evidence_refs": ["a"]},
        "alternatives": [{"title": "alternative", "tradeoff": "cost", "evidence_refs": []}],
    }
    gateway_life.update(
        max_budget=0,
        record_error=404,
        management_grant=True,
        response_overrides={
            "choices": [{"message": {"role": "assistant", "content": json.dumps(invalid)}}]
        },
    )
    state = asyncio.run(runtime.tick_async())
    cycle = next(row for row in state["events"] if row["kind"] == "enterprise")
    assert cycle["status"] == "failed"
    assert cycle["details"]["decision_validation"] == [
        {"field": "alternatives.evidence_refs", "type": "too_short"}
    ]
    posts = [r for r in gateway_life["calls"] if r.method == "POST"]
    assert len(posts) == 1
    assert "1-4 observed evidence_refs" in json.loads(posts[0].content)["messages"][0]["content"]
    assert cycle["actual_tokens"] == PROMPT_TOKENS + COMPLETION_TOKENS
    assert not state["goals"] and state["budget"]["reserved_tokens"] == 0
    assert "sensitive-proposal" not in json.dumps(cycle)


def test_management_reserves_response_before_selecting_observations(gateway_life, monkeypatch):
    _management_mode(gateway_life)
    gateway_life.update(max_budget=0, record_error=404, management_grant=True)
    original = runtime.cognition_messages
    budget_limits = []

    def crowded(state, domain, facts, *, max_prompt_tokens):
        budget_limits.append(max_prompt_tokens)
        extra = [{"ref": f"extra:{i}", "text": "证据" * 150} for i in range(12)]
        return original(state, domain, facts + extra, max_prompt_tokens=max_prompt_tokens)

    monkeypatch.setattr(runtime, "cognition_messages", crowded)
    state = asyncio.run(runtime.tick_async())
    event = next(e for e in state["events"] if e["kind"] == "enterprise")
    assert event["status"] == "completed"
    assert budget_limits == [32768 - 1600]
    budget = event["details"]["decision_budget"]
    assert budget["output_limit"] == 1600
    assert budget["prompt_bound"] + 1600 <= budget["total_limit"] == 32768
    receipt = event["details"]["model_receipts"][0]
    assert receipt["max_tokens"] == 1600
    assert receipt["reserved_tokens"] == budget["prompt_bound"] + 1600


@pytest.mark.parametrize("finish", ["length", "max_tokens", "MAX_TOKENS"])
def test_truncated_valid_json_fails_once_then_recovers_on_next_wake(
    gateway_life, monkeypatch, finish
):
    from modstore_server import scheduler_runtime

    _management_mode(gateway_life)
    gateway_life.update(max_budget=0, record_error=404, management_grant=True)
    recorded = []
    monkeypatch.setattr(scheduler_runtime, "record_job_run", lambda **kw: recorded.append(kw))
    # Return a syntactically valid proposal with an explicit truncation signal.
    original = httpx.AsyncClient.send

    async def truncated(self, request, **kwargs):
        response = await original(self, request, **kwargs)
        if request.method == "POST":
            payload = response.json()
            payload["choices"][0]["finish_reason"] = finish
            return httpx.Response(200, json=payload, headers=response.headers, request=request)
        return response

    with monkeypatch.context() as patch:
        patch.setattr(httpx.AsyncClient, "send", truncated)
        state = asyncio.run(runtime.tick_async())
    cycle = next(e for e in state["events"] if e["kind"] == "enterprise")
    assert cycle["status"] == "failed"
    assert cycle["details"]["reason"] == "model_decision_truncated"
    assert cycle["details"]["failure_classification"]["category"] == "model"
    assert not state["goals"] and not state["unknown_usage"]
    assert state["budget"]["used_tokens"] == PROMPT_TOKENS + COMPLETION_TOKENS
    assert state["budget"]["reserved_tokens"] == 0
    first_request = gateway_life["request_id"]
    assert asyncio.run(runtime.tick_async())["status"] == "idle"
    assert len([r for r in gateway_life["calls"] if r.method == "POST"]) == 1
    assert [(row["job_id"], row["status"], row["error"]) for row in recorded] == [
        ("xiaoc_model_decision", "failed", "model_decision_truncated")
    ]
    life._mutate(lambda data, _: data.update(next_wake_at=None))
    after = asyncio.run(runtime.tick_async())
    assert gateway_life["request_id"] != first_request
    assert len([r for r in gateway_life["calls"] if r.method == "POST"]) == 2
    assert after["budget"]["used_tokens"] == 2 * (PROMPT_TOKENS + COMPLETION_TOKENS)
    assert len(after["goals"]) == 1
    assert [row["status"] for row in recorded] == ["failed", "success"]


def test_denial_requires_exact_call_bounds_and_original_receipt():
    from scripts.hold_rejected_planning import _reservation_matches

    receipt = {
        "max_tokens": 1600,
        "reserved_tokens": 31504,
        "admission": {"max_total_tokens": 32768, "max_output_tokens": 1600},
    }
    budget = {"total_limit": 32768, "output_limit": 1600, "prompt_bound": 29904}
    details = {"reservation": 32768, "decision_budget": budget, "model_receipts": [receipt]}
    assert _reservation_matches(details, receipt)
    assert not _reservation_matches({"reservation": 32768}, receipt)
    assert not _reservation_matches({**details, "model_receipts": []}, receipt)
    for key in budget:
        changed = {**budget, key: budget[key] + 1}
        assert not _reservation_matches({**details, "decision_budget": changed}, receipt)
