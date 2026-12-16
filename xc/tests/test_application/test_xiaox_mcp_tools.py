"""The actual Xiaox MCP interface exposes scoped schemas and rejects borrowed identities."""

from __future__ import annotations

import copy
import json
from types import SimpleNamespace

import pytest

from app.application.agent_orchestrator.orchestrator import AgentOrchestrator
from app.application.agent_orchestrator.run_models import AgentRun, ToolCall
from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
from app.domain.task_lifecycle.agent_runtime_contract import build_goal_contract
from app.infrastructure.xiaox.binding import XiaoxBindingError, XiaoxBindingStore
from app.infrastructure.xiaox.tools import XiaoxToolBridge
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_xiaox_tools import (
    _bind_goal,
    _invoke,
)
from tests.test_application.test_xiaox_tools import (
    bridge_setup as bridge_setup,
)


def test_assessment_numeric_strings_preserve_evidence_and_strict_contract():
    from jsonschema import Draft202012Validator

    from app.application.agent_runtime.task_complexity import complexity_tool_schema
    from app.domain.task_lifecycle.task_complexity import ComplexityAssessment
    from app.infrastructure.xiaox.mcp_server import _assessment_numbers
    from tests.fixtures.xiaox_http_runtime import fixture_task_complexity

    report = fixture_task_complexity(source="原单", tools=["employee.execute"])
    args = {"assessment": report, "expected_revision": 0, "observation_digest": "0" * 64}
    validator = Draft202012Validator(complexity_tool_schema())
    goal = report["dimensions"]["goal"]
    goal.update(score="2", confidence="0.95", evidence=["0.5"])
    report["confidence"] = "1"
    report["collaboration"].update(needed="false", benefit="0", cost="2.5")
    report["persistent_goal"].update(requested="false", evidence='["原单"]')
    report["dimensions"]["time"]["evidence"] = "原单"
    assert not validator.is_valid(args)
    fixed = _assessment_numbers(args)
    validator.validate(fixed)
    parsed = ComplexityAssessment.model_validate(fixed["assessment"])
    assert parsed.dimensions.goal.score == 2 and parsed.dimensions.goal.confidence == 0.95
    assert parsed.confidence == 1 and parsed.dimensions.goal.evidence == ["0.5"]
    assert (parsed.collaboration.benefit, parsed.collaboration.cost) == (0, 2.5)
    assert report["collaboration"]["benefit"] == "0"
    assert not parsed.collaboration.needed and not parsed.persistent_goal.requested
    assert parsed.persistent_goal.evidence == parsed.dimensions.time.evidence == ["原单"]
    for field, value in (("requested", "yes"), ("evidence", "[bad"), ("evidence", "[{}]")):
        broken = copy.deepcopy(args)
        broken["assessment"]["persistent_goal"][field] = value
        assert not validator.is_valid(_assessment_numbers(broken))
    for value in ("无", "NaN", "-1", "1000000000.01"):
        invalid = copy.deepcopy(args)
        invalid["assessment"]["collaboration"]["benefit"] = value
        assert not validator.is_valid(_assessment_numbers(invalid))
    assert goal["score"] == "2" and goal["confidence"] == "0.95"
    for field, value in [("score", "6"), ("score", "1.0"), ("confidence", "1.01"),
                         ("confidence", "NaN"), ("confidence", "99%"), ("evidence", {"text": "原单"}), ("extra", "1")]:
        broken = copy.deepcopy(args)
        broken["assessment"]["dimensions"]["goal"][field] = value
        assert not validator.is_valid(_assessment_numbers(broken))
    assert not validator.is_valid(_assessment_numbers({**args, "expected_revision": "0"}))
    assert _assessment_numbers({}) == {}


def test_unbound_employee_reference_does_not_dispatch(bridge_setup):
    setup = bridge_setup
    with pytest.raises(XiaoxBindingError) as rejected:
        setup.bridge.invoke(setup.grant.mcp_token, "execute_action", {
            "tool_id": "employee", "action": "execute", "params": {"employee_call": "original"},
        })
    assert rejected.value.code == "management_dispatch_changed" and rejected.value.before_dispatch
    assert not setup.store.get(setup.run.run_id).metadata["calls"]


def test_employee_mcp_action_uses_canonical_nested_contract():
    from jsonschema import Draft202012Validator

    from app.application.agent_orchestrator.tool_spec import get_tool_action_spec
    from app.infrastructure.xiaox.tools import mcp_tool_definitions

    generic = next(tool for tool in mcp_tool_definitions() if tool.name == "execute_action")
    assert "allOf" not in generic.input_schema
    assert "execute_employee" not in {tool.name for tool in mcp_tool_definitions()}
    spec = get_tool_action_spec("employee", "execute")
    validator = Draft202012Validator({
        **generic.input_schema,
        "properties": {**generic.input_schema["properties"], "params": spec.input_schema},
    })
    base = {"tool_id": "employee", "action": "execute", "call_id": "one", "schema_digest": "a" * 64}
    assert any(
        error.validator == "type"
        for error in validator.iter_errors(
            {
                **base,
                "params": {
                    "employee_id": "excel-template-write-employee",
                    "task": "写入工作簿",
                    "input": '{"plan":{}}',
                },
            }
        )
    )
    assert not list(
        validator.iter_errors(
            {
                **base,
                "params": {
                    "employee_id": "quote-agent",
                    "task": "Prepare a quote",
                    "input": {"customer": "Acme Trading"},
                },
            }
        )
    )
    reader = {
        "employee_id": "excel-full-read-employee",
        "task": "读取工作簿",
        "input": {"user_request": "读取原卷"},
    }
    assert list(validator.iter_errors({**base, "params": reader}))
    assert not list(
        validator.iter_errors(
            {
                **base,
                "params": {**reader, "input": {"upload_id": "owned-upload-id"}},
            }
        )
    )


def test_projected_workbook_reader_exposes_required_source_to_model():
    from jsonschema import Draft202012Validator

    from app.application.agent_orchestrator.tool_spec import get_tool_action_spec
    from app.infrastructure.xiaox.tool_schemas import (
        mcp_tool_definitions,
        project_task_tool_definitions,
    )

    spec = get_tool_action_spec("excel_analysis", "read")
    tools = project_task_tool_definitions(mcp_tool_definitions(), [spec])
    assert not {"execute_excel_read", "execute_excel_structure"} & {tool.name for tool in tools}
    generic = next(tool for tool in tools if tool.name == "execute_action")
    validator = Draft202012Validator(generic.input_schema)
    envelope = {"tool_id": "excel_analysis", "action": "read", "call_id": "read-once"}
    assert list(validator.iter_errors({**envelope, "params": {}}))
    assert not list(validator.iter_errors({**envelope, "params": {"file_path": "owned-upload-id"}}))


def _initialize_mcp(client, path, headers):
    response = client.post(
        path, headers=headers,
        json={"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "xcagi-test", "version": "1"},
        }},
    )
    assert response.status_code == 200, response.text
    session_id = response.headers["mcp-session-id"]
    headers.update({"Mcp-Session-Id": session_id, "MCP-Protocol-Version": response.json()["result"]["protocolVersion"]})
    notified = client.post(path, headers=headers, json={"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert notified.status_code == 202, notified.text
    return session_id


def test_official_sdk_mcp_endpoint_rejects_wrong_audience_and_lists_tools(bridge_setup):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.infrastructure.xiaox.mcp_server import MCP_PATH, router
    from app.infrastructure.xiaox.tool_names import XIAOX_TOOL_NAMES

    setup = bridge_setup
    app = FastAPI()
    app.state.xiaox_binding_store = setup.store
    app.state.xiaox_tool_bridge = setup.bridge
    app.state.xiaox_run_id = setup.run.run_id
    setup.bridge.run_id = setup.run.run_id
    app.include_router(router)
    headers = {
        "Authorization": f"Bearer {setup.grant.mcp_token}",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": "2025-06-18",
    }
    with TestClient(app) as client:
        denied = client.post(
            MCP_PATH,
            headers={**headers, "Authorization": f"Bearer {setup.grant.model_token}"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        assert denied.status_code == 403
        _initialize_mcp(client, MCP_PATH, headers)
        response = client.post(
            MCP_PATH, headers=headers, json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
        )
        assert response.status_code == 200, response.text
        advertised = {tool["name"] for tool in response.json()["result"]["tools"]}
        optional = {"execute_read"}
        assert advertised <= set(XIAOX_TOOL_NAMES)
        assert set(XIAOX_TOOL_NAMES) - optional <= advertised
        assert not advertised.intersection({"execute_market_overview", "execute_delivery_overview"})
        # MCP SDK v2 removed automatic lowlevel tool-schema validation.
        # Extra model-supplied authority fields must fail before the business bridge.
        malformed = client.post(
            MCP_PATH,
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "execute_action",
                    "arguments": {
                        "tool_id": "customers",
                        "action": "create",
                        "call_id": "tampered",
                        "params": {"unit_name": "fixture"},
                        "approved": True,
                    },
                },
            },
        )
        assert malformed.status_code == 200
        tool_error = malformed.json()["result"]
        assert tool_error["isError"] is True
        assert tool_error["structuredContent"] == {
            "success": False,
            "verified": False,
            "status": "not_started",
            "error_code": "invalid_arguments",
            "message": "工具参数不满足已发布的能力契约",
            "schema_violation": {
                "path": "$",
                "validator": "additionalProperties",
                "allowed": ["tool_id", "action", "call_id", "goal_node_id", "schema_digest", "params"],
            },
        }
        assert json.loads(tool_error["content"][0]["text"]) == tool_error["structuredContent"]
        assert "fixture" not in malformed.text and "tampered" not in malformed.text
        assert setup.store.get(setup.run.run_id).metadata["calls"] == {}
        action = {"tool_id": "customers", "action": "create"}
        spec = setup.bridge.invoke(setup.grant.mcp_token, "capability_describe", action)[
            "capability"
        ]
        repaired = client.post(
            MCP_PATH,
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "execute_action",
                    "arguments": {
                        **action,
                        "call_id": "tampered",
                        "params": {"unit_name": "fixture"},
                        "schema_digest": spec["schema_digest"],
                    },
                },
            },
        ).json()["result"]["structuredContent"]
        assert repaired["pending_approval"] is True and repaired["verified"] is False
        assert len(setup.store.get(setup.run.run_id).metadata["calls"]) == 1
        result = client.post(
            MCP_PATH,
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "request_input", "arguments": {"question": "请提供日期"}},
            },
        )
        assert result.status_code == 200, result.text
        assert result.json()["result"]["structuredContent"]["needs_user_input"] is True


def test_mcp_repeated_invalid_schema_stops_without_dispatch(bridge_setup):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.infrastructure.xiaox.mcp_server import MCP_PATH, router

    setup = bridge_setup
    app = FastAPI()
    app.include_router(router)
    app.state.xiaox_binding_store = setup.store
    app.state.xiaox_tool_bridge = setup.bridge
    app.state.xiaox_run_id = setup.run.run_id
    setup.bridge.run_id = setup.run.run_id
    headers = {
        "Authorization": f"Bearer {setup.grant.mcp_token}",
        "Accept": "application/json, text/event-stream",
    }
    with TestClient(app) as client:
        _initialize_mcp(client, MCP_PATH, headers)
        for index in range(12):
            response = client.post(
                MCP_PATH,
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": index + 10,
                    "method": "tools/call",
                    "params": {
                        "name": "execute_action",
                        "arguments": {
                            "tool_id": "customers",
                            "action": "create",
                            "call_id": f"invalid-{index}",
                            "params": {},
                            "approved": True,
                        },
                    },
                },
            )
            assert response.status_code == 200, response.text
            result = response.json()["result"]["structuredContent"]
            assert result["status"] == "not_started"
            if result["error_code"] == "tool_loop_detected":
                break
            assert result["error_code"] == "invalid_arguments"
        else:
            pytest.fail("invalid-schema calls bypassed the no-progress guard")
    binding = setup.store.get(setup.run.run_id)
    assert binding.metadata["tool_call_limit"]["reason"] == "tool_loop_detected"
    assert binding.metadata["calls"] == {}


@pytest.mark.parametrize("allowed_actions", [["customers.query"], []])
def test_mcp_advertises_only_live_run_actions_and_uniform_discovery(bridge_setup, allowed_actions):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from jsonschema import Draft202012Validator

    from app.infrastructure.xiaox.mcp_server import MCP_PATH, router

    setup = bridge_setup
    run = AgentRun(user_id=setup.run.user_id, message="列出可用能力", status="running")
    run.metadata["runtime_context"] = setup.actor.context
    _bind_goal(run)
    setup.store.repository.save(run)
    grant = setup.store.create(run.run_id, allowed_actions=allowed_actions)
    app = FastAPI()
    app.include_router(router)
    app.state.xiaox_binding_store = setup.store
    app.state.xiaox_tool_bridge = XiaoxToolBridge(setup.store, run_id=run.run_id)
    app.state.xiaox_run_id = run.run_id
    headers = {
        "Authorization": f"Bearer {grant.mcp_token}",
        "Accept": "application/json, text/event-stream",
    }
    with TestClient(app) as client:
        _initialize_mcp(client, MCP_PATH, headers)

        def rpc(method, params=None):
            body = {"jsonrpc": "2.0", "id": 1, "method": method}
            if params is not None:
                body["params"] = params
            response = client.post(MCP_PATH, headers=headers, json=body)
            assert response.status_code == 200, response.text
            return response.json()["result"]

        def call(name, **arguments):
            return rpc("tools/call", {"name": name, "arguments": arguments})["structuredContent"]

        visible = {tool["name"]: tool["inputSchema"] for tool in rpc("tools/list")["tools"]}
        for schema in visible.values():
            Draft202012Validator.check_schema(schema)
        assert not {
            "execute_employee", "execute_excel_read", "execute_excel_structure",
            "execute_market_overview", "execute_delivery_overview",
        }.intersection(visible)
        found = call("capability_search", limit=1)
        assert found["employees"] == []
        assert found["employee_total"] == 0
        assert "employee_execution_contract" not in found
        assert [
            f"{row['tool_id']}.{row['action']}" for row in found["capabilities"]
        ] == allowed_actions
        assert found["next_offset"] is None
        if allowed_actions:
            for name in ("capability_describe", "execute_action"):
                assert "enum" not in visible[name]["properties"]["tool_id"]
                assert "enum" not in visible[name]["properties"]["action"]
            described = call("capability_describe", tool_id="customers", action="query")
            assert described["success"]
            assert found["capabilities"][0] == described["capability"]
            assert found["capabilities"][0]["input_schema"]
            assert found["capabilities"][0]["schema_digest"]
        else:
            assert call("capability_describe", tool_id="customers", action="query")[
                "error_code"
            ] == "permission_denied"
        denied = call("capability_describe", tool_id="customers", action="create")
        unknown = call("capability_describe", tool_id="fixture_missing", action="missing")
        assert denied["error_code"] == "permission_denied"
        assert unknown["error_code"] == "capability_not_found"
        assert denied["status"] == unknown["status"] == "not_started"
        assert "next_call" not in unknown and "next_call" not in denied
        assert denied["retryable"] is False and unknown["retryable"] is False
        # Execution must report the same pre-dispatch denial, without
        # manufacturing a child or inviting a retry.
        for tool_id, action, code in (
            ("customers", "create", "permission_denied"),
            ("fixture_missing", "missing", "capability_not_found"),
        ):
            rejected = call(
                "execute_action", tool_id=tool_id, action=action,
                params={}, call_id=f"rejected-{tool_id}", schema_digest="a" * 64,
            )
            assert rejected["error_code"] == code
            assert rejected["status"] == "not_started"
            assert rejected["retryable"] is False
    assert setup.store.get(run.run_id).metadata["calls"] == {}


def test_private_mcp_initialize_and_list_cannot_borrow_another_run_token(bridge_setup):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.infrastructure.xiaox.mcp_server import MCP_PATH, router

    setup = bridge_setup
    other = AgentRun(user_id=setup.run.user_id, message="another task", status="running")
    other.metadata["runtime_context"] = setup.actor.context
    _bind_goal(other)
    setup.store.repository.save(other)
    token = setup.store.create(other.run_id).mcp_token
    app = FastAPI()
    app.state.xiaox_binding_store = setup.store
    app.state.xiaox_tool_bridge = XiaoxToolBridge(setup.store, run_id=setup.run.run_id)
    app.state.xiaox_run_id = setup.run.run_id
    app.include_router(router)
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"}
    with TestClient(app) as client:
        for method in ("initialize", "tools/list"):
            response = client.post(
                MCP_PATH, headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": method}
            )
            assert response.status_code == 403
            assert response.json()["error_code"] == "scope_conflict"
        del app.state.xiaox_run_id
        response = client.post(
            MCP_PATH, headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        )
        assert response.status_code == 503


def test_mcp_session_survives_concurrent_posts_and_rejects_foreign_session(bridge_setup):
    from concurrent.futures import ThreadPoolExecutor

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.infrastructure.xiaox.mcp_server import MCP_PATH, router

    setup = bridge_setup
    app = FastAPI()
    app.state.xiaox_binding_store = setup.store
    app.state.xiaox_tool_bridge = setup.bridge
    app.state.xiaox_run_id = setup.run.run_id
    setup.bridge.run_id = setup.run.run_id
    app.include_router(router)
    headers = {"Authorization": f"Bearer {setup.grant.mcp_token}", "Accept": "application/json, text/event-stream"}
    with TestClient(app) as client:
        manager = app.state.xiaox_mcp_manager
        session_id = _initialize_mcp(client, MCP_PATH, headers)

        def ping(request_id):
            return client.post(MCP_PATH, headers=headers, json={"jsonrpc": "2.0", "id": request_id, "method": "ping"})

        with ThreadPoolExecutor(max_workers=4) as pool:
            responses = list(pool.map(ping, range(1, 9)))
        assert all(row.status_code == 200 and "result" in row.json() for row in responses)
        assert app.state.xiaox_mcp_manager is manager
        foreign = client.post(MCP_PATH, headers={**headers, "Mcp-Session-Id": "foreign"}, json={"jsonrpc": "2.0", "id": 9, "method": "ping"})
        assert foreign.status_code in {400, 404}
        assert ping(10).status_code == 200
        assert headers["Mcp-Session-Id"] == session_id
    assert app.state.xiaox_mcp_manager is None


def test_mcp_concurrent_initialization_and_tool_calls_keep_sessions_isolated(bridge_setup):
    """Exercise the production ASGI route, real SDK sessions and authorized tools."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.infrastructure.xiaox.mcp_server import MCP_PATH, router

    setup = bridge_setup
    app = FastAPI()
    app.state.xiaox_binding_store = setup.store
    app.state.xiaox_tool_bridge = setup.bridge
    app.state.xiaox_run_id = setup.run.run_id
    setup.bridge.run_id = setup.run.run_id
    app.include_router(router)
    base_headers = {
        "Authorization": f"Bearer {setup.grant.mcp_token}",
        "Accept": "application/json, text/event-stream",
    }

    with TestClient(app) as client:
        manager = app.state.xiaox_mcp_manager
        original = dict(base_headers)
        original_id = _initialize_mcp(client, MCP_PATH, original)

        def call(headers, request_id, name, arguments):
            response = client.post(
                MCP_PATH,
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": arguments},
                },
            )
            assert response.status_code == 200, response.text
            payload = response.json()
            assert payload["id"] == request_id
            result = payload["result"]["structuredContent"]
            assert result["success"] is True, result.get("error_code")
            return result

        def describe(headers, request_id):
            result = call(
                headers,
                request_id,
                "capability_describe",
                {"tool_id": "customers", "action": "query"},
            )
            assert result["capability"]["schema_digest"]
            return result["capability"]["schema_digest"]

        expected_digest = describe(original, 1)
        start = Barrier(4)

        def initialize():
            headers = dict(base_headers)
            start.wait(timeout=15)
            _initialize_mcp(client, MCP_PATH, headers)
            return headers

        def existing_call(request_id):
            start.wait(timeout=15)
            return describe(original, request_id)

        with ThreadPoolExecutor(max_workers=4) as pool:
            new_sessions = [pool.submit(initialize) for _ in range(2)]
            original_calls = [pool.submit(existing_call, n) for n in (2, 3)]
            second, third = [future.result(timeout=60) for future in new_sessions]
            assert all(
                future.result(timeout=60) == expected_digest for future in original_calls
            )

        session_ids = [headers["Mcp-Session-Id"] for headers in (original, second, third)]
        assert len(set(session_ids)) == 3
        assert session_ids[0] == original_id
        assert app.state.xiaox_mcp_manager is manager

        # The same JSON-RPC ID is legal in different protocol sessions. It must
        # not collide with the other session or with the original session.
        with ThreadPoolExecutor(max_workers=3) as pool:
            calls = [pool.submit(describe, headers, 10) for headers in (original, second, third)]
            assert all(future.result(timeout=60) == expected_digest for future in calls)

        closed = client.delete(MCP_PATH, headers=second)
        assert closed.status_code in {200, 204}, closed.text
        stale = client.post(
            MCP_PATH,
            headers=second,
            json={"jsonrpc": "2.0", "id": 11, "method": "ping"},
        )
        assert stale.status_code == 404
        # All sessions share the run's observation budget. Read its durable plan
        # after repeated schema observations, using the two surviving sessions.
        for headers in (original, third):
            plan = call(headers, 11, "task_plan_read", {})
            assert plan["original_goal"] == setup.run.message
        assert app.state.xiaox_mcp_manager is manager

    assert app.state.xiaox_mcp_manager is None
    assert app.state.xiaox_mcp_token is None
    # Read-only discovery must never accidentally dispatch a business action.
    assert setup.store.get(setup.run.run_id).metadata["calls"] == {}
