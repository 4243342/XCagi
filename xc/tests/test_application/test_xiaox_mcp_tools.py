"""The actual Xiaox MCP interface exposes scoped schemas and rejects borrowed identities."""

from __future__ import annotations

import copy
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from functools import partial, partialmethod

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator

from app.domain.task_lifecycle.agent_runtime_contract import build_goal_contract
from app.infrastructure.tenant_scope import tenant_scope
from app.infrastructure.xiaox.binding import XiaoxBindingError, XiaoxBindingStore
from app.infrastructure.xiaox.mcp_server import MCP_PATH, router
from app.infrastructure.xiaox.tools import XiaoxToolBridge
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.test_application.test_xiaox_tools import _make_bridge, _new_goal
from tests.test_application.test_xiaox_tools import bridge_setup as bridge_setup


def test_assessment_numeric_strings_preserve_evidence_and_strict_contract():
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

    def errors(employee_id, task, payload):
        params = {"employee_id": employee_id, "task": task, "input": payload}
        return list(validator.iter_errors({**base, "params": params}))

    invalid = errors("excel-template-write-employee", "写入工作簿", '{"plan":{}}')
    assert any(error.validator == "type" for error in invalid)
    assert not errors("quote-agent", "Prepare a quote", {"customer": "Acme Trading"})
    assert errors("excel-full-read-employee", "读取工作簿", {"user_request": "读取原卷"})
    assert not errors("excel-full-read-employee", "读取工作簿", {"upload_id": "owned-upload-id"})


def test_projected_workbook_reader_exposes_required_source_to_model():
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


def _mcp_app(setup, run_id=None, token=None):
    app = FastAPI()
    app.include_router(router)
    bridge = XiaoxToolBridge(setup.store, run_id=run_id) if run_id else setup.bridge
    bridge.run_id = run_id or setup.run.run_id
    app.state.xiaox_binding_store = setup.store
    app.state.xiaox_tool_bridge = bridge
    app.state.xiaox_run_id = bridge.run_id
    return app, {
        "Authorization": f"Bearer {token or setup.grant.mcp_token}",
        "Accept": "application/json, text/event-stream",
    }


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


@contextmanager
def _mcp_client(setup, run_id=None, token=None):
    app, headers = _mcp_app(setup, run_id, token)
    with TestClient(app) as client:
        _initialize_mcp(client, MCP_PATH, headers)
        yield client, headers


def _list_tools(client, headers, request_id):
    response = client.post(
        MCP_PATH, headers=headers, json={"jsonrpc": "2.0", "id": request_id, "method": "tools/list"}
    )
    assert response.status_code == 200, response.text
    return response.json()["result"]["tools"]


def _tool_call(client, headers, request_id, name, *, private=(), sizes=None, **arguments):
    response = client.post(MCP_PATH, headers=headers, json={
        "jsonrpc": "2.0", "id": request_id, "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    })
    assert response.status_code == 200, response.text
    assert all(value not in response.text for value in private)
    payload = response.json()
    assert payload["id"] == request_id
    result = payload["result"]
    text = result["content"][0]["text"]
    assert json.loads(text) == result["structuredContent"]
    if sizes is not None:
        sizes[name] = (len(response.content), len(text.encode()))
    return result


def _batch_query(client, headers, tool_id, field):
    target = {"tool_id": tool_id, "action": "query"}
    result = _tool_call(client, headers, 1, "capability_describe", **target)
    spec = result["structuredContent"]["capability"]
    assert spec["input_schema"]["properties"][field]["maxItems"] == 100
    return {**target, "schema_digest": spec["schema_digest"]}


@pytest.fixture
def receipt_goal(monkeypatch):
    def bind(run, **_):
        run.metadata.update(
            runtime_type="xiaox", runtime_completion_mode="business", runtime_completion_basis="receipts"
        )
        contract = build_goal_contract(run, review_at_delivery=True)
        run.metadata.update(runtime_goal_contract=contract, runtime_goal_digest=contract["digest"])

    monkeypatch.setattr("tests.test_application.test_xiaox_tools._bind_goal", bind)
    monkeypatch.setattr(
        XiaoxBindingStore, "create",
        partialmethod(XiaoxBindingStore.create, runtime_config={"completion_basis": "receipts"}),
    )


def test_mcp_batch_boundaries_never_dispatch_unresolved_params(trusted_actor, monkeypatch, tmp_path, receipt_goal):
    names = [f"样本{i}" for i in range(101)]
    setup = _make_bridge(trusted_actor, monkeypatch, tmp_path, kind="read",
                         message="只报已匹配总数：" + "、".join(names), customer_names=names[:1])
    with _mcp_client(setup) as (client, headers):
        _list_tools(client, headers, 1)
        args = {"tool_id": "customers", "action": "query"}
        invalid = [{"original_batch": i} for i in (True, 1.0, "1", None, -1, 0, 3)]
        invalid.append({"original_batch": 1, "keyword": names[0]})
        for seq, params in enumerate(invalid, 2):
            result = _tool_call(client, headers, seq, "execute_read", **args, params=params)["structuredContent"]
            assert result["status"] == "not_started" and result["error_code"] == "invalid_arguments"
        assert not setup.store.receipt_snapshot(setup.run.run_id)
        for batch, hits in ((2, 0), (1, 1)):
            result = _tool_call(client, headers, batch + 10, "execute_read", **args,
                                params={"original_batch": batch})["structuredContent"]
            assert result["verified"] and result["tool_calls"][0]["output"] == {
                "success": True, "batch_number": batch, "batch_count": 2, "matched_count": hits,
            }
    assert setup.store.get(setup.run.run_id).run.metadata["ai_cost_units_total"] == 2


@pytest.mark.parametrize(
    "request_kind,size",
    [("original", 100), ("original", 40), ("reordered", 100), ("filtered", 100),
     ("product_count", 100), ("customer_count", 100), ("customer_explicit_count", 100),
     ("product_batch_count", 100), ("customer_batch_count", 100),
     ("product_host_count", 100), ("customer_host_count", 100)],
)
def test_mcp_product_list_preserves_full_evidence(
    trusted_actor, monkeypatch, tmp_path, request_kind, size, receipt_goal, record_testsuite_property
):
    from app.db.models import Product

    codes = [f"SH-{i:04d}" for i in range(size)]
    codes = codes[1::2] + codes[::2][::-1]
    count = request_kind.endswith("_count")
    customers = request_kind.startswith("customer_")
    tool, field = ("customers", "customer_names") if customers else ("products", "model_numbers")
    heading = "只报已匹配总数：" if count else "按以下型号的给定顺序查询产品档案并指出未找到的型号。"
    explicit = request_kind == "customer_explicit_count"
    if explicit:
        codes[0] = "North Shore, Inc."
    message = heading + ("\n" if explicit else "、").join(codes)
    if request_kind == "filtered":
        message += "。请另列价格超过 150 元的产品。"
    elif request_kind == "reordered":
        codes[0], codes[2] = codes[2], codes[0]
    missing = [codes[1], codes[-1]]
    found = [code for code in codes if code not in missing]
    setup = _make_bridge(
        trusted_actor, monkeypatch, tmp_path, kind="read", customer_names=found if customers else (),
        extra_permissions=("product.view",), message=message,
    )
    tenant = setup.actor.tenant_id
    if not customers:
        with tenant_scope(tenant), setup.actor.factory.begin() as db:
            db.add_all(Product(tenant_id=tenant, model_number=code, name=f"样品-{code}", unit="箱",
                               specification="12 件", price=100 + int(code[-4:])) for code in sorted(found))
    sizes = {}
    host = request_kind.endswith("_host_count")
    call_id = "catalog"
    params = {field: codes}
    reads = []
    with _mcp_client(setup) as (client, headers):
        referenced = host or request_kind.endswith("_batch_count")
        if explicit or referenced:
            tools = {t["name"]: t["inputSchema"] for t in _list_tools(client, headers, 4)}
        if explicit:
            assert "original_batch" not in json.dumps(tools)
        elif referenced:
            assert "original_batch" not in json.dumps(tools["execute_action"])
            validator = Draft202012Validator(tools["execute_read"])
            args = {"tool_id": tool, "action": "query"}
            if not host:
                args["call_id"] = call_id
            request = {**args, "params": {"original_batch": 1}}
            validator.validate(request)
            assert not validator.is_valid({**request, "params": {**params, "original_batch": 1}})
            for index in (0, 2):
                assert not validator.is_valid({**args, "params": {"original_batch": index}})
            requests = [request]
            if host:
                requests.extend(({**request, "tool_id": f"{tool}.query"}, {**args, "params": params}))
            for seq, args in enumerate(requests, 5):
                reads.append(_tool_call(
                    client, headers, seq, "execute_read", **args,
                    sizes=sizes if seq == 5 else None, private=(*codes, "contact_phone", "price"),
                )["structuredContent"])
            if host:
                call_id = reads[0]["call_id"]
                assert call_id.startswith("read_")
            parent = setup.store.get(setup.run.run_id)
            assert parent.run.metadata["ai_cost_units_total"] == 1
            original = parent.call_snapshot(call_id)
            assert original["params"] == params
            assert original["child_run_id"] == reads[0]["run_id"]
        query = _batch_query(client, headers, tool, field)
        call = partial(_tool_call, client, headers, call_id=call_id, sizes=sizes)
        reply = call(2, "execute_action", **query, params=params)["structuredContent"]
        # Capture the durable output before evidence reads can refresh it.
        saved = setup.store.get(setup.run.run_id).call_snapshot(call_id)["receipt"]
        evidence = call(3, "task_evidence")["structuredContent"]
    if reads:
        assert original["receipt"]["tool_calls"] == saved["tool_calls"]
        for batch in reads:
            assert batch["verified"] and batch["success"] and batch["call_id"] == call_id
            assert batch["run_id"] == reply["run_id"] and batch["task_id"] == reply["task_id"]
            assert batch["tool_calls"][0]["output"] == {"success": True, "matched_count": len(found)}
    for name, (http_bytes, text_bytes) in sizes.items():
        prefix = f"{request_kind}_{size}_{name}"
        record_testsuite_property(f"{prefix}_http_bytes", http_bytes)
        record_testsuite_property(f"{prefix}_text_bytes", text_bytes)
    [entry] = setup.store.receipt_snapshot(setup.run.run_id)
    assert entry["child_run_id"] == reply["run_id"] == evidence["run_id"]
    assert entry["params"] == {field: codes}
    parent = setup.store.get(setup.run.run_id)
    assert list(parent.metadata["calls"]) == [call_id]
    assert parent.run.metadata["ai_cost_units_total"] == 1
    full = entry["receipt"]["tool_calls"][0]["output"]
    assert evidence["tool_calls"][0]["output"] == full == saved["tool_calls"][0]["output"]
    for result in (entry["receipt"], evidence, reply):
        assert result["verified"] and result["success"]
        [call] = result["tool_calls"]
        if not customers and (result is not reply or not count):
            assert call["output"]["missing_positions"] == [2, size]
            assert call["output"]["missing_model_numbers"] == missing
    output = reply["tool_calls"][0]["output"]
    if count:
        assert output == {"success": True, "matched_count": len(found)}
        assert codes[0] not in str(reply) and "contact_phone" not in str(reply) and "price" not in str(reply)
        assert sizes["execute_action"][1] < sizes["task_evidence"][1]
    if customers:
        assert [row["customer_name"] for row in full["data"]] == found and full["missing_names"] == missing
        return
    columns = ["model_number", "name", "specification", "unit", "price"]
    assert [[row[key] for key in columns] for row in full["data"]] == [
        [code, f"样品-{code}", "12 件", "箱", 100 + int(code[-4:])] for code in found
    ]
    if request_kind == "original":
        assert "data" not in output and output["matched_count"] == len(found)
        assert output["receipt_columns"] == columns
        # Shorter results also fit inside the host manifest. A summary must not echo that copy.
        assert "样品-SH-" not in json.dumps(reply, ensure_ascii=False)
        assert all(a < b for a, b in zip(sizes["execute_action"], sizes["task_evidence"], strict=True))
    elif not count:
        assert output == full


def test_mcp_customer_list_resolves_literal_names_in_one_receipt(bridge_setup):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    from app.db.models.purchase_unit import PurchaseUnit
    from tests.test_application.test_verification_readback import invocation, verify

    names = [f"客户-{i}" for i in range(94)] + ["North Shore, Inc.", "甲_厂", "甲%厂", "未建档", "停用", "外部"]
    tenant, factory = bridge_setup.actor.tenant_id, bridge_setup.actor.factory
    # Supported legacy stores lack the tenant/name uniqueness constraint.
    with factory.kw["bind"].begin() as conn:
        with Operations(MigrationContext.configure(conn)).batch_alter_table("purchase_units") as table:
            table.drop_constraint("uq_purchase_units_tenant_name", type_="unique")
    with tenant_scope(tenant), factory.begin() as db:
        db.add(PurchaseUnit(unit_name=names[0], tenant_id=tenant, is_active=False, contact_phone="private-number"))
        db.add_all(PurchaseUnit(unit_name=n, tenant_id=tenant) for n in names[:97] + ["甲乙厂"])
        db.add(PurchaseUnit(unit_name="停用", tenant_id=tenant, is_active=False))
    with tenant_scope(tenant + 1), factory.begin() as db:
        db.add_all(PurchaseUnit(unit_name=n, tenant_id=tenant + 1, contact_phone="private-number")
                   for n in ["外部", names[0]])
    with _mcp_client(bridge_setup) as (client, headers):
        query = _batch_query(client, headers, "customers", "customer_names")
        case = invocation(bridge_setup.actor, "customers", "query", {"customer_names": names})
        result = _tool_call(client, headers, 2, "execute_action", **query, params=case.step.params)["structuredContent"]
        assert result["verified"] and result["success"] and "private-number" not in str(result)
        data = result["tool_calls"][0]["output"]
        assert [row["customer_name"] for row in data["data"]] == names[:97]
        assert data["missing_names"] == names[97:]
        snapshot = bridge_setup.store.receipt_snapshot(bridge_setup.run.run_id)
        assert len(snapshot) == 1 and snapshot[0]["receipt"]["verified"]
        assert verify(case, data)["status"] == "verified"
        with tenant_scope(tenant), factory.begin() as db:
            second = db.query(PurchaseUnit).filter_by(tenant_id=tenant, unit_name=names[0], is_active=False)
            assert second.update({"is_active": True}) == 1
        check = verify(case, data)
        assert (check["status"], check["code"]) == ("inconclusive", "result_source_unavailable")
        mixed = {"customer_names": [names[1], names[0], "停用", "未建档"]}
        denied = _tool_call(client, headers, 3, "execute_action", **query, params=mixed)["structuredContent"]
        assert not denied["success"] and not denied["verified"] and "private-number" not in str(denied)
        conflict = denied["tool_calls"][0]["output"]
        assert conflict["error_code"] == "ambiguous_customer_name" and conflict["data"] == []


def test_official_sdk_mcp_endpoint_rejects_wrong_audience_and_lists_tools(bridge_setup):
    from app.infrastructure.xiaox.tool_names import XIAOX_TOOL_NAMES

    setup = bridge_setup
    app, headers = _mcp_app(setup)
    headers["MCP-Protocol-Version"] = "2025-06-18"
    with TestClient(app) as client:
        denied = client.post(
            MCP_PATH,
            headers={**headers, "Authorization": f"Bearer {setup.grant.model_token}"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        assert denied.status_code == 403
        _initialize_mcp(client, MCP_PATH, headers)
        advertised = {tool["name"] for tool in _list_tools(client, headers, 2)}
        optional = {"execute_read"}
        assert advertised <= set(XIAOX_TOOL_NAMES)
        assert set(XIAOX_TOOL_NAMES) - optional <= advertised
        assert not advertised.intersection({"execute_market_overview", "execute_delivery_overview"})
        # MCP SDK v2 removed automatic lowlevel tool-schema validation.
        # Extra model-supplied authority fields must fail before the business bridge.
        action = {"tool_id": "customers", "action": "create"}
        args = {**action, "call_id": "tampered", "params": {"unit_name": "fixture"}}
        tool_error = _tool_call(
            client, headers, 4, "execute_action", **args, approved=True, private=("fixture", "tampered")
        )
        assert tool_error["isError"] is True
        assert tool_error["structuredContent"] == {
            "success": False,
            "verified": False,
            "status": "not_started",
            "error_code": "invalid_arguments",
            "message": (
                "未执行。请按已查到的契约传入 tool_id、action 和 params 对象，"
                "将业务必填字段放在 params 内，不要重复提交空对象。没有回执不得声称已生成或待审批。"
            ),
            "schema_violation": {
                "path": "$",
                "validator": "additionalProperties",
                "allowed": ["tool_id", "action", "call_id", "goal_node_id", "schema_digest", "params"],
            },
        }
        assert setup.store.get(setup.run.run_id).metadata["calls"] == {}
        spec = setup.bridge.invoke(setup.grant.mcp_token, "capability_describe", action)[
            "capability"
        ]
        repaired = _tool_call(
            client, headers, 5, "execute_action", **args, schema_digest=spec["schema_digest"]
        )["structuredContent"]
        assert repaired["pending_approval"] is True and repaired["verified"] is False
        assert len(setup.store.get(setup.run.run_id).metadata["calls"]) == 1
        result = _tool_call(client, headers, 3, "request_input", question="请提供日期")
        assert result["structuredContent"]["needs_user_input"] is True


def test_mcp_repeated_invalid_schema_stops_without_dispatch(bridge_setup):
    with _mcp_client(bridge_setup) as (client, headers):
        for index in range(12):
            result = _tool_call(
                client, headers, index + 10, "execute_action", tool_id="customers", action="create",
                call_id=f"invalid-{index}", params={}, approved=True,
            )["structuredContent"]
            assert result["status"] == "not_started"
            if result["error_code"] == "tool_loop_detected":
                break
            assert result["error_code"] == "invalid_arguments"
        else:
            pytest.fail("invalid-schema calls bypassed the no-progress guard")
    binding = bridge_setup.store.get(bridge_setup.run.run_id)
    assert binding.metadata["tool_call_limit"]["reason"] == "tool_loop_detected"
    assert binding.metadata["calls"] == {}


@pytest.mark.parametrize("allowed_actions", [["customers.query"], []])
def test_mcp_advertises_only_live_run_actions_and_uniform_discovery(bridge_setup, allowed_actions):
    setup = bridge_setup
    run, grant = _new_goal(setup, "列出可用能力", kind="write", allowed_actions=allowed_actions)
    with _mcp_client(setup, run.run_id, grant.mcp_token) as (client, headers):
        def call(name, **arguments):
            return _tool_call(client, headers, 1, name, **arguments)["structuredContent"]

        visible = {tool["name"]: tool["inputSchema"] for tool in _list_tools(client, headers, 1)}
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
        # Discovery and execution must agree without manufacturing a child or a retry.
        for method in ("capability_describe", "execute_action"):
            for tool_id, action, code in (
                ("customers", "create", "permission_denied"),
                ("fixture_missing", "missing", "capability_not_found"),
            ):
                extras = {}
                if method == "execute_action":
                    extras = {"params": {}, "call_id": f"rejected-{tool_id}", "schema_digest": "a" * 64}
                rejected = call(method, tool_id=tool_id, action=action, **extras)
                assert rejected["error_code"] == code and rejected["status"] == "not_started"
                assert rejected["retryable"] is False
                if method == "capability_describe":
                    assert "next_call" not in rejected
    assert setup.store.get(run.run_id).metadata["calls"] == {}


def test_private_mcp_initialize_and_list_cannot_borrow_another_run_token(bridge_setup):
    setup = bridge_setup
    _, other = _new_goal(setup, "another task", kind="write")
    app, headers = _mcp_app(setup, setup.run.run_id, other.mcp_token)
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
    app, headers = _mcp_app(bridge_setup)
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
    from threading import Barrier

    setup = bridge_setup
    app, base_headers = _mcp_app(setup)
    with TestClient(app) as client:
        manager = app.state.xiaox_mcp_manager
        original = dict(base_headers)
        original_id = _initialize_mcp(client, MCP_PATH, original)

        def call(headers, request_id, name, arguments):
            result = _tool_call(client, headers, request_id, name, **arguments)["structuredContent"]
            assert result["success"] is True, result.get("error_code")
            return result

        def describe(headers, request_id):
            customer = {"tool_id": "customers", "action": "query"}
            digest = call(headers, request_id, "capability_describe", customer)["capability"]["schema_digest"]
            assert digest
            return digest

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
