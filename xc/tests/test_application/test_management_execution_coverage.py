"""A management dispatch earns capability evidence only from its own verified SQL child."""

import json

from app.db.models.agent import AgentRunRecord
from app.fastapi_routes.xcmax_admin import router
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_http_runtime import (
    dynamic_chat_runtime as dynamic_chat_runtime,
)
from tests.fixtures.xiaox_http_runtime import fixture_goal_review
from tests.fixtures.xiaox_http_runtime import runtime_entry as runtime_entry
from tests.test_application.test_admin_duty_dispatch import (
    _platform_account,
    _request,
    drain_original,
)

URL = "/api/xcmax/local/employees/execution-coverage"


def test_management_readback_is_bound_to_original_dispatch(dynamic_chat_runtime, monkeypatch):
    state = dynamic_chat_runtime
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "personal")
    _platform_account(state)
    state.client.app.include_router(router)
    body = _request()
    params = body["params"]
    state.actions = [
        {"tool_id": "employee", "action": "execute", "call_id": "docs", "params": params}
    ]
    state.inventory_kind = "write"
    state.review = lambda prompt: fixture_goal_review(prompt, kind="write")
    admission = state.client.post("/api/agent/tasks", json=body)
    assert admission.status_code == 202, admission.text
    parent_id = admission.json()["data"]["run_id"]
    drain_original(state, parent_id, monkeypatch)
    pending = state.receipts[0]
    assert pending["pending_approval"]
    assert state.client.get(URL).json()["verified_employee_ids"] == []
    child_id = pending["run_id"]
    url = f"/api/agent/runs/{child_id}"
    approval = state.client.get(url).json()["approval"]
    decision = state.client.post(url + "/continue", json={"approval_grant": approval["grant"]})
    assert decision.is_success, decision.text
    child = drain_original(state, child_id, monkeypatch)
    assert child.tool_calls[0].metadata["verification"]["status"] == "verified"
    assert state.client.get(URL).json()["verified_employee_ids"] == []
    parent = drain_original(state, parent_id, monkeypatch)
    assert parent.status == "completed"
    employee = params["employee_id"]
    before = len(state.repository.list_recent())
    with state.actor.factory.begin() as db:
        original = db.get(AgentRunRecord, child_id).payload_json
    response = state.client.get(URL)
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    result = response.json()
    assert result["verified_employee_ids"] == [employee], result
    assert result["source"] == "management_sql" and result["partial"] is False
    assert len(result["planned_employee_ids"]) == 12
    assert set(result["unverified_employee_ids"]) == set(result["planned_employee_ids"]) - {
        employee
    }
    assert child_id not in response.text and parent_id not in response.text
    assert params["task"] not in response.text
    for field, changed in (("user_id", "other"), ("status", "failed"), ("intent", "other")):
        with state.actor.factory.begin() as db:
            record = db.get(AgentRunRecord, child_id)
            old = getattr(record, field)
            setattr(record, field, changed)
        broken = state.client.get(URL).json()
        assert broken["partial"] and broken["verified_employee_ids"] == []
        with state.actor.factory.begin() as db:
            setattr(db.get(AgentRunRecord, child_id), field, old)
    with state.actor.factory.begin() as db:
        parent_raw = db.get(AgentRunRecord, parent_id).payload_json
    for damage in ("truncated", "seal", "ok", "run_id", "reconciliation_required"):
        value = json.loads(parent_raw)
        if damage == "seal":
            del value["metadata"]["management_dispatch_sha256"]
        elif damage != "truncated":
            value["final_output"]["xiaox_result"][damage] = {
                "ok": False,
                "run_id": child_id,
                "reconciliation_required": True,
            }[damage]
        with state.actor.factory.begin() as db:
            db.get(AgentRunRecord, parent_id).payload_json = (
                "{" if damage == "truncated" else json.dumps(value)
            )
        broken = state.client.get(URL).json()
        assert broken["partial"] and broken["verified_employee_ids"] == []
    with state.actor.factory.begin() as db:
        db.get(AgentRunRecord, parent_id).payload_json = parent_raw
    for damage in ("identity", "expired", "evidence"):
        with state.actor.factory.begin() as db:
            record = db.get(AgentRunRecord, child_id)
            assert record.payload_json == original
            value = json.loads(original)
            if damage == "identity":
                value["metadata"]["runtime_context"]["parent_run_id"] = "other"
            elif damage == "expired":
                value["tool_calls"][0]["finished_at"] = "2020-01-01T00:00:00+00:00"
            else:
                value["tool_calls"][0]["metadata"]["verification"]["report_sha256"] = "0" * 64
            record.payload_json = json.dumps(value)
        broken = state.client.get(URL).json()
        assert broken["partial"] and broken["verified_employee_ids"] == []
        with state.actor.factory.begin() as db:
            db.get(AgentRunRecord, child_id).payload_json = original
    assert state.client.get(URL).json() == result
    assert len(state.repository.list_recent()) == before
    assert len(state.repository.get(child_id).tool_calls) == 1


def test_ordinary_account_cannot_read_platform_coverage(runtime_entry, trusted_actor):
    state = runtime_entry
    state.client.app.include_router(router)
    actor = trusted_actor(role="user", tier="enterprise")
    response = state.client.get(URL, headers=actor.headers)
    assert response.status_code == 403
    assert "employee_ids" not in response.text
