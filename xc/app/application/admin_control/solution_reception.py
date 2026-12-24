"""Read the original employee output from its sealed XiaoX parent and SQL child call."""

from __future__ import annotations

import re

from app.utils.path_io.json_records import canonical_digest

CUSTOMER = "user-customer-service-officer"
PARTNER = "ecosystem-partner-onboard-officer"
INTAKE_FIELDS = ("integration", "schedule", "sample")


def reception_action(employee, payload):
    source = payload.get("solution_source") if isinstance(payload, dict) else None
    return bool(
        isinstance(source, dict)
        and type(source.get("landing_contact_id")) is int
        and source["landing_contact_id"] > 0
        and re.fullmatch(r"WO-[0-9a-f]{12}", str(source.get("work_order_id") or ""))
        and re.fullmatch(r"[0-9a-f]{64}", str(source.get("requirements_sha256") or ""))
        and (employee, payload.get("action")) in {
            (CUSTOMER, "audit_ticket_grounding"), (PARTNER, "assess_solution_scope"),
            (PARTNER, "review_solution_intake"),
        }
    )


def selected_task(state: dict) -> dict:
    source = {k: state[k] for k in ("landing_contact_id", "work_order_id", "requirements_sha256")}
    if state["status"] == "partner_intake":
        return {"employee_id": PARTNER, "task": "核对咨询中尚需客户补充的实施资料",
                "input": {"action": "review_solution_intake", "solution_source": source,
                          "requirements": state["requirements"], "known_fields": state["known_fields"],
                          **({"confirmed_questionnaire": state["confirmed_questionnaire"]}
                             if state.get("confirmed_questionnaire") else {})}}
    questionnaire = state.get("service_questionnaire" if state["status"] == "service" else "brief_questionnaire")
    requirements = state["requirements"]
    if questionnaire is not None and requirements.startswith("【修茈科技 · 客户需求问卷】"):
        # The original submission includes a separate contact section. For
        # new tasks the frozen business attachment carries the actual inputs.
        requirements = "客户已提交业务问卷，业务资料见本任务的确认问卷。"
    if state["status"] == "service":
        return {"employee_id": CUSTOMER, "task": "核对客户已提交的咨询需求和原工单",
                "input": {"action": "audit_ticket_grounding", "solution_source": source,
                          "ticket": {"id": source["work_order_id"], "issue": requirements,
                                     "knowledge_sources": [{"source": "landing_contact", **source}],
                                     **({"confirmed_questionnaire": state["service_questionnaire"]}
                                        if state.get("service_questionnaire") else {})}}}
    return {"employee_id": PARTNER, "task": "评估企业交付范围、资源依赖及验收标准",
            "input": {"action": "assess_solution_scope", "solution_source": source,
                      "requirements": requirements, "review": state["review"],
                      "customer_service_run_id": state["customer_service_run_id"],
                      **({"confirmed_questionnaire": state["brief_questionnaire"]} if state.get("brief_questionnaire") else {}),
                      **({"customer_answers": state["brief_answers"]} if state.get("brief_answers") else {})}}


def checked_output(params, output):
    employee, payload = params["employee_id"], params["input"]
    if not reception_action(employee, payload) or not isinstance(output, dict):
        return None
    data = output.get("data") or {}
    if not isinstance(data, dict):
        return None
    result = data.get("result") or {}
    if not isinstance(result, dict):
        return None
    items = result.get("outputs") or []
    if not (output.get("success") is True and output.get("employee_id") == employee
            and data.get("success") is True and data.get("employee_id") == employee
            and result.get("task") == params["task"] and result.get("handlers") == ["direct_python"]
            and isinstance(items, list) and len(items) == 1 and isinstance(items[0], dict)
            and items[0].get("handler") == "direct_python" and items[0].get("ok") is True):
        return None
    fact = items[0].get("output")
    if not (isinstance(fact, dict) and fact.get("ok") is True
            and fact.get("read_only") is True and fact.get("side_effects") == []):
        return None
    source = payload["solution_source"]
    ticket = payload.get("ticket")
    if employee == CUSTOMER and not isinstance(ticket, dict):
        return None
    questionnaire = ticket.get("confirmed_questionnaire") if employee == CUSTOMER else payload.get("confirmed_questionnaire")
    if questionnaire and fact.get("questionnaire_sha256") != canonical_digest(questionnaire):
        return None
    if payload["action"] == "review_solution_intake":
        missing = fact.get("missing_fields")
        known = payload.get("known_fields")
        if (fact.get("status") == "intake_reviewed" and fact.get("solution_source") == source
                and isinstance(known, list) and isinstance(missing, list)
                and missing == [key for key in INTAKE_FIELDS if key in missing and key not in known]):
            return fact
        return None
    if employee == CUSTOMER:
        if (ticket.get("id") == fact.get("ticket_id") == source["work_order_id"]
                and ticket.get("issue") and ticket.get("knowledge_sources") == [{"source": "landing_contact", **source}]
                and fact.get("status") == "approved" and fact.get("issues") == []
                and fact.get("ready_for_response_draft") is True and fact.get("grounded_source_count") == 1):
            return fact
    else:
        review = payload.get("review") or {}
        fields = ("scope", "acceptance", "dependencies")
        if not all(isinstance(review.get(k), str) and review[k].strip() for k in fields):
            return None
        expected = "\n".join(label + review[k] for label, k in zip(
            ("交付范围：", "验收标准：", "资源与依赖："), fields, strict=True))
        if (fact.get("status") == "assessed" and fact.get("assessment") == expected
                and fact.get("requirements_sha256") == source["requirements_sha256"]
                and fact.get("customer_service_run_id") == payload.get("customer_service_run_id")
                and fact.get("customer_answers") == payload.get("customer_answers")
                and payload.get("customer_service_run_id")):
            return fact
    return None


def dispatch_or_read(params: dict, context: dict) -> dict:
    from app.application.admin_control.duty_dispatch import (
        dispatch_management_employee,
        reserved_employee_child,
    )
    from app.application.admin_control.employee_run import employee_task_id, read_employee_receipt
    from app.application.agent_orchestrator.result_verification import _accepted_report_valid
    from app.application.agent_orchestrator.run_repository import get_agent_run_repository
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository

    source = params["input"]["solution_source"]
    key = f"solution:{source['work_order_id']}:{params['employee_id']}"
    if params["input"].get("action") == "review_solution_intake":
        key += ":intake"
    context = {**context, "tenant_id": context.get("tenant_id") or "", "turn_id": key,
               "source": "admin_employee_workspace"}
    # Queued or approval-pending parents may have an in-progress replay response.
    # Read the original SQL task before admitting any new work.
    admission = read_employee_receipt(params["employee_id"], key, context)
    if admission is None:
        admission = dispatch_management_employee(params, context, task_id=employee_task_id(context, key))
    result = {"status": admission.get("execution_state") or "awaiting_host", "parent_run_id": admission.get("run_id"),
              "employee_id": params["employee_id"], "work_order_id": source["work_order_id"]}
    if admission.get("error_code") and (
        not result["parent_run_id"] or admission["error_code"] != "runtime_request_in_progress"
    ):
        return {**result, "error_code": admission["error_code"]}
    repo = get_agent_run_repository()
    if not isinstance(repo, SQLAlchemyAgentRunRepository) or not result["parent_run_id"]:
        return result
    parent = repo.get(result["parent_run_id"])
    if (not parent or parent.intent != "xiaox.runtime" or parent.metadata.get("management_dispatch_sha256") != canonical_digest(params)
            or parent.metadata["runtime_context"].get("_actor_authorization") != context["_actor_authorization"]):
        return {**result, "status": "awaiting_reconciliation"}
    result["status"] = parent.status
    for row in (parent.metadata.get("xiaox_runtime") or {}).get("calls", {}).values():
        if row.get("params") != params or not row.get("child_run_id"):
            continue
        child = repo.get(row["child_run_id"])
        if (not child or not reserved_employee_child(child, parent)
                or child.metadata["runtime_context"].get("parent_run_id") != parent.run_id
                or child.steps[0].params != params):
            continue
        step = child.steps[0]
        if child.status == "waiting_user" and step.status == "waiting_user":
            return {**result, "status": "awaiting_employee_approval", "approval_run_id": child.run_id,
                    "approval_step_id": step.step_id, "task_summary": params["task"]}
        if child.status != "completed" or len(child.tool_calls) != 1:
            continue
        call = child.tool_calls[0]
        proof = call.metadata.get("verification") or {}
        if (call.params != params or call.step_id != child.steps[0].step_id
                or child.metadata["runtime_context"].get("parent_run_id") != parent.run_id
                or proof.get("code") != "solution_employee_output_verified"
                or not _accepted_report_valid(child, child.steps[0], call)):
            continue
        fact = checked_output(params, call.output)
        if fact:
            return {**result, "status": "employee_read", "child_run_id": child.run_id,
                    "requirements_sha256": source["requirements_sha256"], "assessment": fact.get("assessment", ""),
                    **({"questionnaire_sha256": fact["questionnaire_sha256"]} if fact.get("questionnaire_sha256") else {}),
                    **({"missing_fields": fact["missing_fields"]} if "missing_fields" in fact else {})}
    return result
