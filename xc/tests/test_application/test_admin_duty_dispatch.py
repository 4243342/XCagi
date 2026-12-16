"""Management dispatch through the workspace, original SQL task and employee worker."""

from __future__ import annotations

import json
from datetime import UTC

import pytest

from app.db.models.user import Session as UserSession
from app.fastapi_routes.domains.agent.route_support import request_runtime_context
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.xiaox_http_runtime import (
    dynamic_chat_runtime as dynamic_chat_runtime,
)
from tests.fixtures.xiaox_http_runtime import (
    fixture_goal_review,
)
from tests.fixtures.xiaox_http_runtime import (
    runtime_entry as runtime_entry,
)


def _request():
    task = "列出员工可读取的项目文档"
    return {
        "task_id": "dispatch-site-docs",
        "tool_id": "employee",
        "action": "execute",
        "params": {
            "employee_id": "site-content-editor",
            "task": task,
            "input": {
                "management_skill_id": "seo-sitemap-curator",
                "handler": "specialized",
                "tool": "list_docs",
            },
        },
        "runtime_context": {"source": "admin_employee_workspace"},
    }


def _platform_account(state):
    with state.actor.factory.begin() as db:
        session = db.get(UserSession, state.actor.session_row_id)
        session.account_kind, session.market_is_admin = "admin", True
        session.user.tier, session.user.tenant_id = "admin", None
    return request_runtime_context(state.actor.request)


def test_an_ordinary_account_cannot_enqueue_management_work(runtime_entry, trusted_actor):
    actor = trusted_actor(role="user", tier="enterprise")
    body = _request()
    body["runtime_context"].update(
        role="admin", tenant_id=None, _actor_authorization={"role": "admin"}
    )
    denied = runtime_entry.client.post("/api/agent/tasks", json=body, headers=actor.headers)
    assert denied.status_code == 403, denied.text
    assert runtime_entry.repository.list_recent() == []


def test_revoke_queued_operator_and_preserve_original_without_delegation(runtime_entry):
    state = runtime_entry
    _platform_account(state)
    response = state.client.post("/api/agent/tasks", json=_request())
    assert response.status_code == 202, response.text
    parent_id = response.json()["data"]["run_id"]
    with state.actor.factory.begin() as db:
        db.get(UserSession, state.actor.session_row_id).user.is_active = False
    state.drain(parent_id)
    stored = state.repository.get(parent_id)
    assert stored.status != "completed"
    assert not (stored.metadata.get("xiaox_runtime") or {}).get("calls")
    assert state.client.post("/api/agent/tasks", json=_request()).status_code == 401


def test_local_platform_employee_reads_the_same_scoped_original_task(runtime_entry):
    from app.fastapi_routes.xcmax_admin import router

    state = runtime_entry
    _platform_account(state)
    state.client.app.include_router(router)
    url = "/api/xcmax/local/employees/site-content-editor"
    params = _request()["params"]
    body = {
        "task": params["task"],
        "input_data": params["input"],
        "idempotency_key": "local-site-docs",
    }
    response = state.client.post(url + "/execute", json=body)
    assert response.status_code in (200, 202), response.text
    receipt = response.json()
    assert receipt["execution_state"] == "queued" and receipt["success"] is False, receipt
    parent = state.repository.get(receipt["agent_run_id"])
    assert parent.intent == "xiaox.runtime" and state.queue.get(parent.run_id).state == "queued"
    read = state.client.get(url + "/runs", params={"idempotency_key": body["idempotency_key"]})
    assert read.status_code == 200 and read.json()["run_id"] == parent.run_id, read.text
    changed = state.client.post(url + "/execute", json={**body, "task": "different"})
    assert changed.status_code == 409


def test_company_duties_require_live_admin_and_stay_out_of_enterprise_discovery(
    runtime_entry, monkeypatch
):
    from app import node_role
    from app.application.employee_runtime.loader import (
        company_duty_pack,
        verify_direct_python_pack_trust,
    )
    from app.application.employee_runtime.management_skills import (
        load_management_skill,
        management_dispatch_input,
    )
    from app.mod_sdk.duty_roster import all_planned_duty_employee_ids, load_duty_roster_document
    from app.mod_sdk.employee_pack_locations import admin_employee_pack_root
    from app.mod_sdk.product_plane import (
        automatic_employee_runtime_enabled,
        company_duty_session,
        employee_execution_block_reason,
        employee_pack_allowed_in_runtime,
    )

    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    monkeypatch.delenv("XCAGI_PASSIVE_NODE", raising=False)
    state = runtime_entry
    context = _platform_account(state)
    owner = "site-content-editor"
    api = "/api/agent/tasks"

    def unavailable(*, passive=False):
        assert employee_execution_block_reason(owner, context=context)
        assert company_duty_pack(owner, context) is None
        refused = state.client.post(api, json=_request())
        if passive:
            assert refused.status_code == 503, refused.text
            assert refused.json()["detail"] == "desktop_host_required"
            return
        assert refused.status_code == 403, refused.text
        assert refused.json()["error_code"] == "employee_product_plane_blocked"

    monkeypatch.setattr(node_role, "_company_platform_release", lambda: False)
    unavailable()
    monkeypatch.setattr(node_role, "_company_platform_release", lambda: True)
    monkeypatch.setenv("XCAGI_PASSIVE_NODE", "true")
    unavailable(passive=True)
    monkeypatch.delenv("XCAGI_PASSIVE_NODE")
    assert admin_employee_pack_root() is None
    assert not automatic_employee_runtime_enabled()
    assert not employee_pack_allowed_in_runtime(owner)
    assert not company_duty_session(owner, {"role": "admin", "host_role": "company_platform"})
    assert not company_duty_session(owner, {**context, "tenant_id": "123"})
    assert not company_duty_session(owner, {**context, "_mod_authorization": {"id": "test"}})
    assert not company_duty_session("unlisted", context)
    with pytest.raises(ValueError, match="当前任务派工"):
        management_dispatch_input(owner, "读取项目文档", {}, context, None)
    roles = all_planned_duty_employee_ids()
    packs = {role: company_duty_pack(role, context) for role in roles}
    assert len(packs) == 12 and all(packs.values())
    owners = load_duty_roster_document()["management_skill_owners"]
    assert len(owners) == 43
    for skill, role in owners.items():
        contract, _ = load_management_skill(
            role, packs[role], skill, {**context, "run_id": "contract-inspection"}
        )
        assert contract["id"] == role
    directory = packs[owner]["pack_dir"]
    assert not verify_direct_python_pack_trust(directory)[0]
    assert verify_direct_python_pack_trust(directory, context=context)[0]
    with state.actor.factory.begin() as db:
        db.get(UserSession, state.actor.session_row_id).market_is_admin = False
    assert not company_duty_session(owner, context)
    assert not verify_direct_python_pack_trust(directory, context=context)[0]
    assert company_duty_pack(owner, context) is None


def _company_worker(*args):
    """Spawn reloads modules, so provide the same baked release role in the tool worker."""
    from unittest.mock import patch

    from app.application.agent_orchestrator import tool_process

    with patch("app.node_role._company_platform_release", return_value=True):
        tool_process._worker(*args)


def _set_host(monkeypatch, sku):
    from app import node_role

    monkeypatch.setenv("XCAGI_PRODUCT_SKU", sku)
    if sku == "enterprise":
        from app.application.agent_orchestrator import tool_process

        monkeypatch.setattr(node_role, "_company_platform_release", lambda: True)
        monkeypatch.setattr(tool_process, "_worker", _company_worker)
        monkeypatch.delenv("XCAGI_PASSIVE_NODE", raising=False)


@pytest.mark.parametrize("sku,use_original", [("personal", False), ("enterprise", False), ("enterprise", True)])
def test_workspace_skill_tracks_original_dispatch_and_actual_employee_output(
    dynamic_chat_runtime, monkeypatch, tmp_path, sku, use_original
):
    from copy import deepcopy

    from app.application.agent_orchestrator.approval_grant import issue_approval_grant
    from app.application.agent_orchestrator.approval_transaction import approve_and_enqueue
    from app.application.agent_orchestrator.task_background import task_execution_context
    from app.application.agent_orchestrator.verification_readback import verify_independent_result
    from app.mod_sdk import employee_specialized_tools

    state = dynamic_chat_runtime
    _set_host(monkeypatch, sku)
    context = _platform_account(state)
    body = _request()
    params = body["params"]
    if use_original:
        def inspect_contract(binding):
            if binding.run.metadata.get("management_dispatch_sha256"):
                tools = state.bridge.list_tool_definitions(state.token)
                execute = next(tool for tool in tools if tool.name == "execute_action")
                assert "employee_call" in execute.description
                assert "employee.list" not in execute.description
                from app.infrastructure.xiaox.binding import XiaoxBindingError

                with pytest.raises(XiaoxBindingError) as err:
                    state.bridge.invoke(state.token, "execute_action", {
                        "tool_id": "employee", "action": "execute",
                        "params": {"employee_call": "original", "employee_id": "top-architect"},
                    })
                assert err.value.code == "management_dispatch_changed" and err.value.before_dispatch
        state.on_turn = inspect_contract
    state.actions = [
        {"tool_id": "employee", "action": "execute", "call_id": "site-docs",
         "params": {"employee_call": "original"} if use_original else params}
    ]
    state.review = lambda prompt: fixture_goal_review(prompt, kind="read")
    api = "/api/agent/tasks"
    response = state.client.post(api, json=body)
    assert response.status_code == 202, response.text
    parent_id = response.json()["data"]["run_id"]
    parent = state.repository.get(parent_id)
    assert parent.intent == "xiaox.runtime" and parent.metadata["management_dispatch_sha256"]
    assert state.queue.get(parent_id).state == "queued"
    replay = state.client.post(api, json=body)
    assert replay.json()["data"]["run_id"] == parent_id and replay.json()["deduplicated"]
    changed = {**body, "params": {**params, "task": "新的任务"}}
    assert state.client.post(api, json=changed).status_code == 409
    state.drain(parent_id)
    assert state.receipts, json.dumps(
        state.repository.get(parent_id).final_output, ensure_ascii=False
    )
    pending = state.receipts[0]
    assert pending.get("pending_approval"), pending
    child = state.repository.get(pending["run_id"])
    assert child.metadata["runtime_context"]["parent_run_id"] == parent_id
    token = issue_approval_grant(child, principal_id=context["user_id"])["grant"]
    approve_and_enqueue(
        state.repository,
        state.queue,
        run_id=child.run_id,
        token=token,
        principal_id=context["user_id"],
        runtime_context=context,
        authenticated_actor_binding=context["_actor_authorization"],
    )
    observed = state.drain(child.run_id)
    output = observed.tool_calls[0].output
    assert "seo-sitemap-curator" in json.dumps(output, ensure_ascii=False), output
    assert ".md" in json.dumps(output, ensure_ascii=False), output
    proof = observed.tool_calls[0].metadata["verification"]
    assert proof["status"] == "verified" and proof["accepted"] is True, proof
    assert proof["checks"][0]["source"] == "management_document_directory"
    call, step = observed.tool_calls[0], observed.steps[0]
    verify_context = {
        **observed.metadata["runtime_context"],
        **task_execution_context(observed, step),
        "run_id": observed.run_id,
        "step_id": step.step_id,
        "idempotency_key": call.metadata.get("idempotency_key"),
    }

    def review(candidate_output, scope):
        return verify_independent_result(
            run=observed, step=step, call=call, output=candidate_output, context=scope
        )

    assert review(output, verify_context)["status"] == "verified"
    altered = deepcopy(output)
    altered["data"]["result"]["outputs"][0]["output"]["docs"] = []
    assert review(altered, verify_context)["status"] == "failed"
    for field in ("tenant_id", "user_id", "parent_run_id", "mod_id", "workspace_id", "task_id"):
        assert review(output, {**verify_context, field: "different"})["code"] == "result_scope_mismatch"

    changed_root = tmp_path / "isolated-host" / "xc"
    (changed_root / "docs").mkdir(parents=True)
    monkeypatch.setattr(employee_specialized_tools, "_FHD_ROOT", changed_root)
    assert review(output, verify_context)["code"] == "management_document_directory_changed"


def _configure_isolated_worker(state, monkeypatch):
    from dataclasses import asdict

    config = state.settings.runtime_root.parent / "deployment.json"
    config.write_text(
        json.dumps(
            {
                "route": asdict(state.settings.route),
                "runtime_root": str(state.settings.qualification_file.parent),
                "qualification_file": str(state.settings.qualification_file),
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("XCAGI_AGENT_RUNTIME_CONFIG", str(config))


def test_registered_platform_cron_transfers_one_original_occurrence_to_xiaox(
    runtime_entry, trusted_actor, monkeypatch
):
    from datetime import datetime, timedelta, timezone

    from app.application.agent_orchestrator.approval_grant import issue_approval_grant
    from app.application.agent_orchestrator.approval_transaction import approve_and_enqueue
    from app.application.agent_orchestrator.unified_task import UnifiedTaskConflictError
    from app.application.employee_runtime.scheduler import EmployeeCronJob
    from app.application.employee_runtime.scheduler_canonical import (
        registered_contexts,
        set_registration,
        submit_occurrence,
    )

    state = runtime_entry
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "personal")
    _configure_isolated_worker(state, monkeypatch)
    context = {**_platform_account(state), "tenant_id": ""}
    params = _request()["params"]
    job = EmployeeCronJob(
        "site-read", params["employee_id"], params["task"], "daily", 8, 0, "UTC", True
    )
    job.next_run_at = datetime.now(UTC) + timedelta(days=1)
    tenant = trusted_actor(role="admin", tier="admin", tenant_id=19)
    with pytest.raises(UnifiedTaskConflictError):
        set_registration(job, tenant.context, enabled=True, repository=state.repository)
    set_registration(job, context, enabled=True, repository=state.repository)
    (saved,) = registered_contexts(job, state.repository)
    generation = saved.pop("_cron_registration_generation")
    options = {
        "task": job.task,
        "payload": params["input"],
        "context": saved,
        "scheduled_for": job.next_run_at,
        "repository": state.repository,
        "queue": state.queue,
        "automatic": True,
        "registration_generation": generation,
    }
    accepted = submit_occurrence(job, **options)
    original = state.repository.get(accepted["run_id"])
    approved = issue_approval_grant(original, principal_id=context["user_id"])
    approve_and_enqueue(
        state.repository,
        state.queue,
        run_id=original.run_id,
        token=approved["grant"],
        principal_id=context["user_id"],
        runtime_context=context,
        authenticated_actor_binding=context["_actor_authorization"],
    )
    observed = state.drain(original.run_id)
    assert observed.tool_calls, observed.error
    result = observed.tool_calls[0].output
    child = state.repository.get(str(result.get("agent_run_id") or ""))
    assert child is not None, result
    assert (
        child.intent == "xiaox.runtime"
        and child.metadata["_xiaox_input_data"]["employee_call"] == params
    )
    assert child.metadata["runtime_context"]["parent_run_id"] == original.run_id
    assert state.queue.get(child.run_id).state == "queued"
    assert submit_occurrence(job, **options)["run_id"] == original.run_id


def test_platform_event_revalidates_original_subscription_before_xiaox_dispatch(
    runtime_entry, monkeypatch
):
    from app.application.agent_orchestrator.approval_grant import issue_approval_grant
    from app.application.agent_orchestrator.approval_transaction import approve_and_enqueue
    from app.application.employee_runtime import triggers
    from app.application.employee_runtime.loader import load_employee_pack_from_disk
    from app.application.employee_runtime.triggers import EVENT_TASK_FAILED
    from app.domain.employee.trigger_binding import TriggerBinding
    from app.neuro_bus.events.events_base import NeuroEvent

    state = runtime_entry
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "personal")
    _configure_isolated_worker(state, monkeypatch)
    context = _platform_account(state)
    params = _request()["params"]
    eid = params["employee_id"]
    pack = load_employee_pack_from_disk(eid)
    monkeypatch.setattr(triggers, "list_installed_pack_records", lambda: [pack])
    event_type = EVENT_TASK_FAILED
    payload = {**params["input"], "task": params["task"], "employee_id": eid}
    sealed = triggers.bind_employee_event(event_type, payload, context)
    handler = triggers._make_handler(eid, TriggerBinding.from_manifest(eid, pack["manifest"]))
    handler(NeuroEvent(event_type, sealed))
    handler(NeuroEvent(event_type, sealed))
    originals = state.repository.list_recent()
    assert len(originals) == 1, sealed
    original = originals[0]
    signed = issue_approval_grant(original, principal_id=context["user_id"])
    approve_and_enqueue(
        state.repository,
        state.queue,
        run_id=original.run_id,
        token=signed["grant"],
        principal_id=context["user_id"],
        runtime_context=context,
        authenticated_actor_binding=context["_actor_authorization"],
    )
    observed = state.drain(original.run_id)
    assert observed.tool_calls, observed.error
    output = observed.tool_calls[0].output
    child = state.repository.get(str(output.get("agent_run_id") or ""))
    assert child is not None, output
    assert (
        child.intent == "xiaox.runtime"
        and child.metadata["runtime_context"]["parent_run_id"] == original.run_id
    )
    assert (
        child.metadata["_xiaox_input_data"]["employee_call"]["input"]["management_skill_id"]
        == "seo-sitemap-curator"
    )


def drain_original(state, run_id, monkeypatch):
    # The first parent may also be ready to reconcile while its partner is executing.
    # Select this real SQL queue entry using the worker's existing run_id filter.
    claim = state.queue.claim
    with monkeypatch.context() as patch:
        patch.setattr(state.queue, "claim", lambda owner, *, lease_seconds: claim(
            owner, run_id=run_id, lease_seconds=lease_seconds))
        return state.drain(run_id)


def test_new_service_receipt_binds_business_answers_and_keeps_old_task_identity():
    import runpy
    from pathlib import Path

    from app.application.admin_control.solution_reception import checked_output, selected_task

    old_form = "【修茈科技 · 客户需求问卷】\n■ 联系方式\n手机：13800000000\n■ 时间与对接\n系统对接：金蝶"
    case = {"status": "service", "landing_contact_id": 8, "work_order_id": "WO-123456abcdef",
            "requirements_sha256": "a" * 64, "requirements": old_form}
    old = selected_task(case)
    assert old["input"]["ticket"]["issue"] == old_form and "confirmed_questionnaire" not in old["input"]["ticket"]
    task = selected_task({**case, "service_questionnaire": {"系统对接": "金蝶"}})
    assert "13800000000" not in str(task) and task["input"]["ticket"]["confirmed_questionnaire"] == {"系统对接": "金蝶"}
    worker = Path(__file__).resolve().parents[2] / "mods/_employees/user-customer-service-officer/backend/employees/user_customer_service_officer.py"
    fact = runpy.run_path(str(worker))["run"](task["input"], {})
    employee = task["employee_id"]
    output = {"success": True, "employee_id": employee,
              "data": {"success": True, "employee_id": employee, "result": {
                  "task": task["task"], "handlers": ["direct_python"], "outputs": [
                      {"handler": "direct_python", "ok": True, "output": fact}]}}}
    assert checked_output(task, output) == fact
    fact["questionnaire_sha256"] = "0" * 64
    assert checked_output(task, output) is None


@pytest.mark.parametrize("sku", ["personal", "enterprise"])
def test_solution_reception_reads_scoped_original_employee_calls(dynamic_chat_runtime, monkeypatch, sku):
    from app.application.admin_control.solution_reception import dispatch_or_read, selected_task

    state = dynamic_chat_runtime
    _set_host(monkeypatch, sku)
    context = _platform_account(state)
    original = {"landing_contact_id": 8, "work_order_id": "WO-123456abcdef",
                "requirements_sha256": "a" * 64, "requirements": "试点库存核对"}
    state.review = lambda prompt: fixture_goal_review(prompt, kind="read")
    prior = None
    for stage in ("partner_intake", "service", "partner"):
        form = {"流程步骤": "核对库存后登记", "系统对接": "无需对接"}
        params = selected_task({**original, "status": stage, "known_fields": ["integration"],
                                "confirmed_questionnaire": form, "brief_questionnaire": form, "service_questionnaire": form,
                                "customer_service_run_id": prior,
                                "review": {"scope": "核对库存", "acceptance": "十条相符", "dependencies": "业务数据"}})
        state.receipts.clear()
        state.actions = [{"tool_id": "employee", "action": "execute", "call_id": stage, "params": params}]
        queued = dispatch_or_read(params, context)
        parent_id = queued["parent_run_id"]
        assert parent_id, queued
        replay = dispatch_or_read(params, context)
        assert replay["parent_run_id"] == parent_id and "child_run_id" not in replay
        drain_original(state, parent_id, monkeypatch)
        assert state.receipts, state.repository.get(parent_id).final_output
        pending = state.receipts[0]
        assert pending.get("pending_approval"), pending
        child = state.repository.get(pending["run_id"])
        waiting = dispatch_or_read(params, context)
        assert waiting["status"] == "awaiting_employee_approval", waiting
        assert waiting["approval_run_id"] == child.run_id
        url = f"/api/agent/runs/{child.run_id}"
        snapshot = state.client.get(url)
        assert snapshot.status_code == 200, snapshot.text
        approval = snapshot.json()["approval"]
        assert approval["step_id"] == waiting["approval_step_id"]
        decision = state.client.post(url + "/continue", json={"approval_grant": approval["grant"]})
        assert decision.is_success, decision.text
        observed = drain_original(state, child.run_id, monkeypatch)
        assert observed.tool_calls[0].metadata["verification"]["accepted"], observed.tool_calls[0].metadata
        read = dispatch_or_read(params, context)
        assert read["status"] == "employee_read" and read["child_run_id"] == child.run_id, read
        assert dispatch_or_read(params, context) == read
        if stage == "partner_intake":
            assert read["missing_fields"] == ["schedule"]
        elif stage == "service":
            prior = child.run_id
        else:
            assert "十条相符" in read["assessment"]


def _deferred_slot():
    from app.utils.path_io.json_records import canonical_digest

    contract = {
        "mission": "检查收录情况",
        "risk_level": "low",
        "mode": "observe_and_propose",
        "trigger": {"cron": "12 2 * * *"},
        "acceptance": ["提交报告"],
        "employee_id": "site-content-editor",
        "management_skill_id": "seo-sitemap-curator",
        "timezone": "Asia/Shanghai",
    }
    brief = (
        "岗位任务：检查收录情况\n执行模式：observe_and_propose；风险级别：low。\n"
        "验收回执：提交报告。\n必须使用真实输入与工具结果；缺少数据时明确标记，不得用回显或虚构数据冒充完成。"
    )
    source = {
        "kind": "cron",
        "job_run_id": 77,
        "job_id": "employee_cron:site-content-editor:seo-sitemap-curator",
        "scheduled_for": "2024-01-01T02:12:00+08:00",
        "cron": "12 2 * * *",
        "timezone": "Asia/Shanghai",
        "contract_sha256": canonical_digest(contract),
        "task_brief_sha256": canonical_digest(brief),
    }
    item = {
        "employee_id": contract["employee_id"],
        "management_skill_id": contract["management_skill_id"],
        "work_contract": contract,
        "source_record": source,
        "code": "management_dispatch_required",
        "ok": False,
        "status": "awaiting_host",
        "requires_approval": False,
        "task_id": "cron-site-content-editor-seo-sitemap-curator-1704046320",
    }
    return {"tasks": [item], "source_record": source}


def test_original_slot_rejects_incomplete_or_changed_receipts():
    from app.application.admin_control.cron_handoff import original_cron_order

    assert original_cron_order(_deferred_slot(), 77)
    assert not original_cron_order(_deferred_slot(), 78)
    for changed in (
        {"requires_approval": True},
        {"status": "completed"},
        {"task_id": "other"},
        {"management_skill_id": "other"},
        {"work_contract": None},
    ):
        detail = _deferred_slot()
        detail["tasks"][0].update(changed)
        assert not original_cron_order(detail, 77)
    for field in ("contract_sha256", "task_brief_sha256", "scheduled_for", "timezone", "job_id"):
        detail = _deferred_slot()
        detail["source_record"][field] = "changed"
        assert not original_cron_order(detail, 77)


@pytest.mark.parametrize(
    ("record_id", "inner_id"),
    [(77, 77.0), (1, True), (77, 78), (77, "77"), (77, None), (77, 77), (1, 1)],
)
def test_original_slot_requires_strict_source_identity(record_id, inner_id):
    import json

    from app.application.admin_control.cron_handoff import original_cron_order

    detail = _deferred_slot()
    detail["source_record"]["job_run_id"] = record_id
    detail["tasks"][0]["source_record"] = {
        **detail["source_record"],
        "job_run_id": inner_id,
    }
    detail = json.loads(json.dumps(detail, ensure_ascii=False))
    order = original_cron_order(detail, record_id)
    if type(inner_id) is int and inner_id == record_id:
        assert order["params"]["input"]["management_source_ref"] == detail["source_record"]
    else:
        assert order is None


@pytest.mark.parametrize(
    "kind",
    [
        "changed_outer",
        "changed_status",
        "invalid_contract",
        "nan_inner",
        "surrogate_inner",
        "deep_inner",
        "deep_contract",
    ],
)
def test_original_slot_rejects_malformed_source_digest(kind):
    from app.application.admin_control.cron_handoff import original_cron_order

    detail = _deferred_slot()
    item = detail["tasks"][0]
    if kind == "changed_outer":
        detail["source_record"]["job_run_id"] = 78
    elif kind == "changed_status":
        item["status"] = "completed"
    elif kind == "invalid_contract":
        item["work_contract"] = None
    elif kind == "nan_inner":
        item["source_record"] = {**detail["source_record"], "job_run_id": float("nan")}
    elif kind == "surrogate_inner":
        item["source_record"] = {**detail["source_record"], "job_run_id": "\ud800"}
    else:
        nested = 0
        for _ in range(20_000):
            nested = [nested]
        if kind == "deep_inner":
            item["source_record"] = {**detail["source_record"], "extra": nested}
        else:
            item["work_contract"]["extra"] = nested
    assert original_cron_order(detail, 77) is None


def test_original_slot_goes_to_one_xiaox_task_with_live_source(runtime_entry, monkeypatch):
    from unittest.mock import AsyncMock

    from app import node_role
    from app.application.admin_control.cron_handoff import claim_occurrence
    from app.fastapi_routes import xcmax_admin

    state = runtime_entry
    _platform_account(state)
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    monkeypatch.delenv("XCAGI_PASSIVE_NODE", raising=False)
    monkeypatch.setattr(node_role, "_company_platform_release", lambda: True)
    state.client.app.include_router(xcmax_admin.router)
    upstream = AsyncMock(return_value=_deferred_slot())
    monkeypatch.setattr(xcmax_admin, "_market_admin_proxy", upstream)
    path = "/api/xcmax/market-proxy/admin/duty-graph/handoffs/cron/77"
    preview = state.client.get(path)
    assert preview.status_code == 200, preview.text
    assert preview.json()["can_accept"] is True
    order = preview.json()["original_order"]
    assert "observe_and_propose" in order["params"]["task"]
    url = "/api/agent/tasks"
    assert state.client.post(url, json={**order, "task_id": "new"}).status_code == 409
    assert state.client.post(url, json={**order, "allow_write": True}).status_code == 409
    upstream.return_value["tasks"][0]["work_contract"]["mission"] = "changed"
    assert state.client.post(url, json=order).status_code == 409
    assert state.repository.list_recent() == []
    upstream.return_value = _deferred_slot()
    response = state.client.post(url, json=order)
    assert response.status_code == 202, response.text
    original_id = response.json()["data"]["run_id"]
    assert state.queue.get(original_id).state == "queued"
    assert not claim_occurrence(order, "another-operator")
    retry = state.client.post(url, json=order)
    assert retry.status_code == 202, retry.text
    assert retry.json()["data"]["run_id"] == original_id
    assert retry.json()["deduplicated"] is True
    assert len(state.repository.list_recent()) == 1
    assert state.client.get(url + "/" + order["task_id"]).status_code == 200
    assert upstream.await_count == 6
    with state.actor.factory.begin() as db:
        db.get(UserSession, state.actor.session_row_id).market_is_admin = False
    revoked = state.client.post(url, json=order)
    assert revoked.status_code == 503 and revoked.json()["detail"] == "desktop_host_required"
    assert upstream.await_count == 6


def test_tenant_admin_can_inspect_but_not_claim_platform_slot(runtime_entry, monkeypatch):
    from unittest.mock import AsyncMock

    from app import node_role
    from app.db.models.task_lifecycle import TaskLifecycleIdempotency
    from app.fastapi_routes import xcmax_admin

    state = runtime_entry
    _platform_account(state)
    with state.actor.factory.begin() as db:
        db.get(UserSession, state.actor.session_row_id).user.tenant_id = 7
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    monkeypatch.delenv("XCAGI_PASSIVE_NODE", raising=False)
    monkeypatch.setattr(node_role, "_company_platform_release", lambda: True)
    state.client.app.include_router(xcmax_admin.router)
    upstream = AsyncMock(return_value=_deferred_slot())
    monkeypatch.setattr(xcmax_admin, "_market_admin_proxy", upstream)
    detail = state.client.get("/api/xcmax/market-proxy/admin/duty-graph/handoffs/cron/77").json()
    assert detail["original_order"]["task_id"] and detail["can_accept"] is False
    denied = state.client.post("/api/agent/tasks", json=detail["original_order"])
    assert denied.status_code == 403
    assert upstream.await_count == 1
    assert state.repository.list_recent() == []
    with state.actor.factory.begin() as db:
        assert not db.query(TaskLifecycleIdempotency).filter_by(module="management_cron").first()


@pytest.mark.parametrize("original_reference", [False, True])
def test_one_designated_tenant_operator_can_claim_only_verified_cron(
    dynamic_chat_runtime, monkeypatch, original_reference
):
    from unittest.mock import AsyncMock

    from app import node_role
    from app.fastapi_routes import xcmax_admin
    from app.mod_sdk.product_plane import company_duty_session

    state = dynamic_chat_runtime
    _set_host(monkeypatch, "enterprise")
    _platform_account(state)
    with state.actor.factory.begin() as db:
        actor = db.get(UserSession, state.actor.session_row_id).user
        actor.tenant_id = 7
        uid = str(actor.id)
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    monkeypatch.delenv("XCAGI_PASSIVE_NODE", raising=False)
    monkeypatch.setattr(node_role, "_company_platform_release", lambda: True)
    state.client.app.include_router(xcmax_admin.router)
    upstream = AsyncMock(return_value=_deferred_slot())
    monkeypatch.setattr(xcmax_admin, "_market_admin_proxy", upstream)
    path = "/api/xcmax/market-proxy/admin/duty-graph/handoffs/cron/77"
    url = "/api/agent/tasks"
    monkeypatch.setenv("XCAGI_COMPANY_CRON_OPERATOR", f"9:{uid}")
    assert state.client.get(path).json()["can_accept"] is False
    monkeypatch.setenv("XCAGI_COMPANY_CRON_OPERATOR", f"7:{uid}")
    detail = state.client.get(path).json()
    assert detail["can_accept"] is True
    order = detail["original_order"]
    assert state.client.post(url, json={**order, "allow_write": True}).status_code == 409
    state.actions = [
        {
            "tool_id": "employee",
            "action": "execute",
            "call_id": "site-cron",
            "params": {"employee_call": "original"} if original_reference else order["params"],
        }
    ]
    state.review = lambda prompt: fixture_goal_review(prompt, kind="read")
    response = state.client.post(url, json=order)
    assert response.status_code == 202, response.text
    run_id = response.json()["data"]["run_id"]
    run = state.repository.get(run_id)
    assert run.metadata["runtime_context"]["tenant_id"] == "7"
    assert state.queue.get(run_id).state == "queued"
    assert not company_duty_session(
        "site-content-editor", request_runtime_context(state.actor.request)
    )
    assert state.client.post(url, json=_request()).status_code == 403
    assert state.client.post(url, json=order).json()["data"]["run_id"] == run_id
    state.drain(run_id)
    assert state.receipts, state.repository.get(run_id).final_output
    assert state.receipts[0].get("pending_approval"), state.receipts[0]
    child = state.repository.get(state.receipts[0]["run_id"])
    assert child.metadata["runtime_context"]["tenant_id"] == "7"
    assert child.steps[0].params == order["params"]
    assert not child.metadata["runtime_context"].get("conversation_id")
    from app.application.admin_control.cron_authority import scoped_occurrence
    from app.application.agent_orchestrator.approval_grant import issue_approval_grant
    from app.application.agent_orchestrator.approval_transaction import approve_and_enqueue

    context = request_runtime_context(state.actor.request)
    child_context = {**child.metadata["runtime_context"], "run_id": child.run_id}
    assert scoped_occurrence("site-content-editor", child_context, params=order["params"]), list(
        child_context
    )
    assert not scoped_occurrence(
        "site-content-editor", child_context, payload={"handler": "specialized"}
    )
    assert not scoped_occurrence("top-architect", child_context)
    assert not scoped_occurrence("site-content-editor", {**child_context, "task_id": "unrelated"})
    token = issue_approval_grant(child, principal_id=uid)["grant"]
    approve_and_enqueue(
        state.repository,
        state.queue,
        run_id=child.run_id,
        token=token,
        principal_id=uid,
        runtime_context=context,
        authenticated_actor_binding=context["_actor_authorization"],
    )
    observed = state.drain(child.run_id)
    assert observed.tool_calls, observed.final_output
    output = observed.tool_calls[0].output
    assert "employee_host_admin_required" not in str(output), output
    assert "seo-sitemap-curator" in str(output), output
    assert observed.tool_calls[0].metadata.get("verification"), output
    coverage = "/api/xcmax/local/employees/execution-coverage"
    pending = state.client.get(coverage)
    assert pending.status_code == 200, pending.text
    assert pending.json()["verified_employee_ids"] == []
    monkeypatch.delenv("XCAGI_COMPANY_CRON_OPERATOR")
    assert state.client.get(coverage).status_code == 403
    assert not scoped_occurrence("site-content-editor", child_context)
    assert state.client.post(url, json=order).status_code == 403
    assert len(state.repository.list_recent()) == 2


def test_original_slot_rejects_unencodable_request_without_claim(runtime_entry, monkeypatch):
    from unittest.mock import AsyncMock, Mock

    from app import node_role
    from app.application.admin_control.cron_handoff import original_cron_order
    from app.fastapi_routes import xcmax_admin
    from app.fastapi_routes.domains.agent import cron_handoff

    state = runtime_entry
    _platform_account(state)
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    monkeypatch.delenv("XCAGI_PASSIVE_NODE", raising=False)
    monkeypatch.setattr(node_role, "_company_platform_release", lambda: True)
    upstream = AsyncMock(return_value=_deferred_slot())
    monkeypatch.setattr(xcmax_admin, "_market_admin_proxy", upstream)
    claim = Mock()
    monkeypatch.setattr(cron_handoff, "claim_occurrence", claim)
    order = original_cron_order(_deferred_slot(), 77)
    assert order is not None

    for bad_value in (float("nan"), float("inf"), float("-inf"), "\ud800", "\udc00"):
        body = {**order, "params": {**order["params"], "unexpected": bad_value}}
        response = state.client.post(
            "/api/agent/tasks",
            content=json.dumps(body),
            headers={"Content-Type": "application/json"},
        )
        assert response.status_code == 422, response.text
        assert response.json()["detail"] == "无效的定时任务请求"
        assert state.repository.list_recent() == []
    claim.assert_not_called()
    assert upstream.await_count == 5


def test_read_only_rehearsal_is_issued_by_the_host_not_the_tenant(runtime_entry, monkeypatch):
    from app import node_role
    from app.application.admin_control.cron_handoff import duty_rehearsal
    from app.mod_sdk.duty_roster import all_planned_duty_employee_ids

    state = runtime_entry
    _set_host(monkeypatch, "enterprise")
    _platform_account(state)
    with state.actor.factory.begin() as db:
        actor = db.get(UserSession, state.actor.session_row_id).user
        actor.tenant_id = 7
        operator = f"7:{actor.id}"
    monkeypatch.setenv("XCAGI_PRODUCT_SKU", "enterprise")
    monkeypatch.delenv("XCAGI_PASSIVE_NODE", raising=False)
    monkeypatch.setattr(node_role, "_company_platform_release", lambda: True)
    monkeypatch.setenv("XCAGI_COMPANY_CRON_OPERATOR", operator)
    monkeypatch.delenv("XCAGI_COMPANY_DUTY_OPERATOR", raising=False)
    url = "/api/agent/tasks"
    body = {"duty_burn_in": "doc-knowledge-curator"}
    assert state.client.post(url, json=body).status_code == 403
    monkeypatch.setenv("XCAGI_COMPANY_DUTY_OPERATOR", operator)
    assert state.client.post(url, json={**body, "task": "publish"}).status_code == 422
    for owner in all_planned_duty_employee_ids():
        order = duty_rehearsal(owner, "2026-12-16")
        assert order["params"]["input"]["handler"] == "direct_python"
        assert state.client.post(url, json=order).status_code == 409
    response = state.client.post(url, json=body)
    assert response.status_code == 202, response.text
    run_id = response.json()["data"]["run_id"]
    assert state.client.post(url, json=body).json()["data"]["run_id"] == run_id
    assert state.queue.get(run_id).state == "queued"
