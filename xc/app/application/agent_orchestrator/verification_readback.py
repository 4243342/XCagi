"""Read original business evidence; never dispatch or repair the producing action.

Adapters are chosen by the host action contract, not by an executor's claimed
``verified`` field or the presence of an arbitrary output file.
"""

from __future__ import annotations

import csv
import json
import zipfile
from pathlib import Path
from typing import Any
from xml.etree.ElementTree import ParseError

from app.application.agent_orchestrator.verification_management_documents import (
    _management_documents,
)
from app.application.agent_orchestrator.verification_receipt_shape import _report as _report
from app.domain.workbook_write_contract import WORKBOOK_READER
from app.utils.operational_errors import RECOVERABLE_ERRORS

_EMPLOYEE_COMPLETION_ACTIONS = frozenset({"run_tools", "child_return", "chain"})
_FILE_ACTIONS = frozenset(
    {
        ("reports", "export"),
        ("excel_analysis", "export"),
        ("generate_office_document", "execute"),
        ("customers", "export"),
        ("shipment_records", "export"),
    }
)
_GENERATORS = {
    WORKBOOK_READER: ".json",
    "excel-generate-employee": ".xlsx",
    "csv-generate-employee": ".csv",
    "word-generate-employee": ".docx",
    "pdf-generate-employee": ".pdf",
    "ppt-generate-employee": ".pptx",
}
_MAX_FILE_BYTES = 32 * 1024 * 1024


def _management_employee_scope(run: Any, step: Any, call: Any, context: dict[str, Any]) -> bool:
    from app.application.admin_control.duty_dispatch import reserved_employee_child
    from app.application.admin_control.solution_reception import reception_action
    from app.application.agent_orchestrator.result_verification import latest_step_call
    from app.application.agent_orchestrator.run_repository import get_agent_run_repository
    from app.application.agent_orchestrator.run_sql_repository import SQLAlchemyAgentRunRepository
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest

    selection = step.params.get("input") or {}
    if (
        (step.tool_id, step.action) != ("employee", "execute")
        or not isinstance(selection, dict)
        or not ((selection.get("handler"), selection.get("tool")) == ("specialized", "list_docs")
                or reception_action(step.params.get("employee_id"), selection))
    ):
        return False
    repo = get_agent_run_repository()
    if not isinstance(repo, SQLAlchemyAgentRunRepository):
        return False
    child = repo.get(run.run_id)
    if child is None or len(child.steps) != 1:
        return False
    actual = child.steps[0]
    original = child.metadata.get("runtime_context") or {}
    parent = repo.get(str(original.get("parent_run_id") or ""))
    saved = latest_step_call(child, actual)
    if (
        parent is None
        or saved is None
        or parent.intent != "xiaox.runtime"
        or original.get("_actor_authorization") != context.get("_actor_authorization")
        or not (parent.user_id == child.user_id == run.user_id)
        or context.get("user_id") != original.get("user_id")
        or context.get("task_id") != original.get("task_id")
        or any(
            context.get(key) != original.get(key) for key in ("workspace_id", "mod_id", "active_mod_id")
        )
        or (
            parent.metadata.get("management_dispatch_sha256")
            and parent.metadata["management_dispatch_sha256"] != canonical_digest(actual.params)
        )
        or saved.metadata.get("verification_output_sha256") != canonical_digest(saved.output)
        or original.get("parent_run_id") != context.get("parent_run_id")
        or (actual.step_id, actual.node_id, actual.params)
        != (step.step_id, step.node_id, step.params)
        or (saved.call_id, saved.params, saved.output) != (call.call_id, call.params, call.output)
        or not reserved_employee_child(child, parent)
    ):
        return False
    return any(
        row.get("child_run_id") == child.run_id
        and row.get("child_task_id") == original.get("task_id")
        for row in (parent.metadata.get("xiaox_runtime") or {}).get("calls", {}).values()
    )


def _scope_matches(run: Any, step: Any, call: Any, context: dict[str, Any]) -> bool:
    saved = run.metadata.get("runtime_context") or {}
    tenant = str(context.get("tenant_id") or "")
    owner = str(context.get("user_id") or "")
    return bool(
        (tenant or _management_employee_scope(run, step, call, context))
        and owner
        and isinstance(saved, dict)
        and str(saved.get("tenant_id") or "") == tenant
        and str(saved.get("user_id") or run.user_id) == owner
        and str(saved.get("mod_id") or saved.get("active_mod_id") or "")
        == str(context.get("mod_id") or context.get("active_mod_id") or "")
        and context.get("run_id") == run.run_id
        and context.get("step_id") == step.step_id
        and call.step_id == step.step_id
        and call.node_id == step.node_id
        and call.tool_id == step.tool_id
        and call.action == step.action
        and call.params == step.params
        and (
            not call.metadata.get("idempotency_key")
            or call.metadata["idempotency_key"] == context.get("idempotency_key")
        )
    )


def _catalog(step: Any, context: dict[str, Any]) -> dict[str, Any]:
    from app.application.dataset_rag.store_identity import StoreIdentityError
    from app.mod_sdk.catalog_product_store import verify_catalog_action

    try:
        readback = verify_catalog_action(dict(step.params), context, release=False)
    except StoreIdentityError:
        return _report("inconclusive", "result_source_unavailable", "independent_readback")
    proof = readback.get("business_verification") or {}
    if not isinstance(proof, dict) or proof.get("verified") is not True:
        return _report("inconclusive", "result_receipt_unavailable", "catalog_transaction")
    outcome = readback.get("operation_outcome")
    evidence = {
        "operation_id": step.params.get("operation_id"),
        "operation_outcome": outcome,
        "historical_effect_verified": readback.get("historical_effect_verified") is True,
        "current_matches": readback.get("current_matches") is True,
        "fresh_save": False,
    }
    if readback.get("success") is True and outcome == "saved" and evidence["current_matches"]:
        return _report("verified", "result_verified", "catalog_transaction", **evidence)
    if outcome == "rejected_no_effect":
        return _report("verified", "result_catalog_rejected", "catalog_transaction", **evidence)
    if (
        outcome == "saved"
        and readback.get("outcome") == "historical_saved"
        and evidence["historical_effect_verified"]
        and readback.get("current_matches") is False
        and readback.get("fresh_save") is False
        and proof.get("source_binding_verified") is True
        and proof.get("method") == "catalog_price_receipt_v1"
    ):
        # Verify the signed original effect, without claiming it is still current.
        # The catalog projection retains historical_saved and business success=False.
        return _report(
            "verified", "result_catalog_historical_verified", "catalog_transaction", **evidence
        )
    return _report(
        "inconclusive",
        "result_catalog_state_changed",
        "catalog_transaction",
        **evidence,
    )


def _files(
    run: Any,
    step: Any,
    call: Any,
    output: dict[str, Any],
    context: dict[str, Any],
    suffix: str,
) -> dict[str, Any]:
    from app.application.agent_orchestrator.artifact_files import (
        RUN_FILE_MIME_TYPES,
        artifact_path,
        compare_run_file_table,
        inspect_run_file_structure,
        read_verified_run_file,
    )
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest as canonical_hash

    artifacts = output.get("artifacts")
    if not isinstance(artifacts, list) or not artifacts or len(artifacts) > 32:
        return _report("inconclusive", "result_artifact_missing", "run_artifact")
    office = (step.tool_id, step.action) == ("generate_office_document", "execute")
    business_export = (
        step.tool_id in {"customers", "shipment_records", "reports"} and step.action == "export"
    )
    if business_export:
        suffix = ".xlsx"
    declared_format = str(step.params.get("output_format") or "").strip().lower()
    if office:
        templated = any(
            step.params.get(key) for key in ("template_id", "template_name", "template")
        )
        if declared_format in {"xlsx", "docx"}:
            suffix = f".{declared_format}"
        elif templated:
            suffix = ""
        else:
            suffix = ".xlsx" if (step.params.get("rows") or step.params.get("values")) else ".docx"
    checks = []
    for artifact in artifacts:
        permitted_types = {"file", "office_document"} if office else {"file"}
        if not isinstance(artifact, dict) or artifact.get("artifact_type") not in permitted_types:
            return _report("failed", "result_artifact_identity_mismatch", "run_artifact")
        artifact_id = artifact.get("artifact_id")
        metadata = artifact.get("metadata")
        if not isinstance(artifact_id, str) or not isinstance(metadata, dict):
            return _report("failed", "result_artifact_identity_mismatch", "run_artifact")
        expected_uri = f"/api/agent/runs/{run.run_id}/artifacts/{artifact_id}"
        if artifact.get("uri") != expected_uri or any(
            (office or business_export or suffix == ".json" or field in metadata)
            and str(metadata.get(field)) != expected
            for field, expected in (
                ("run_id", run.run_id),
                ("tenant_id", str(context["tenant_id"])),
                ("owner_user_id", str(context["user_id"])),
                ("step_id", step.step_id),
                ("node_id", step.node_id),
                ("call_id", call.call_id),
                ("params_sha256", canonical_hash(step.params)),
            )
        ):
            return _report("failed", "result_artifact_scope_mismatch", "run_artifact")
        path = artifact_path(run.run_id, artifact_id)
        actual_suffix = path.suffix
        permitted = (
            {".docx", ".xlsx"}
            if office and not suffix
            else ({suffix} if suffix else {".xlsx", ".xlsm", ".csv"})
        )
        size = metadata.get("size_bytes")
        if (
            actual_suffix not in permitted
            or Path(str(artifact.get("name") or "")).suffix.lower() != actual_suffix
            or artifact.get("mime_type") != RUN_FILE_MIME_TYPES[actual_suffix]
            or type(size) is not int
            or not 0 < size <= _MAX_FILE_BYTES
            or path.stat().st_size > _MAX_FILE_BYTES
        ):
            return _report("failed", "result_artifact_invalid", "run_artifact")
        if actual_suffix in {".docx", ".pptx", ".pdf"} and any(
            not metadata.get(field) for field in ("run_id", "tenant_id", "owner_user_id")
        ):
            return _report("inconclusive", "result_artifact_owner_missing", "run_artifact")
        content = read_verified_run_file(run.run_id, artifact)
        if actual_suffix == ".json":
            workbook = json.loads(content)
            sheets = workbook.get("sheets") if isinstance(workbook, dict) else None
            if (
                not isinstance(sheets, list)
                or not sheets
                or workbook.get("sheet_count") != len(sheets)
            ):
                return _report("failed", "result_artifact_invalid", "run_artifact")
            structure = {"format": "json", "sheets": len(sheets)}
        else:
            structure = inspect_run_file_structure(content, actual_suffix)
        rows = step.params.get("rows" if step.tool_id == "excel_analysis" else "data")
        comparison = compare_run_file_table(rows, content, actual_suffix) if not suffix else {}
        from app.domain.office_draft import (
            DRAFT,
            content_digest,
            draft_proposal,
            verify_document_content,
        )

        publication = {}
        if office and DRAFT in step.params:
            proposal = draft_proposal(step.params)
            marker = metadata.get(DRAFT)
            if (
                not isinstance(marker, dict)
                or marker.get("content_sha256") != content_digest(proposal)
                or marker.get("previous_version") != proposal["previous_version"]
                or type(marker.get("version")) is not int
                or marker["version"] < 1
                or not verify_document_content(content, proposal)
            ):
                return _report("failed", "draft_content_mismatch", "run_artifact")
            publication["draft_sha256"] = canonical_hash(marker)
        checks.append(
            _report(
                "verified",
                "result_verified",
                "run_artifact",
                artifact_id=artifact_id,
                sha256=metadata["sha256"],
                size_bytes=len(content),
                run_id=run.run_id,
                tenant_id=str(context["tenant_id"]),
                owner_user_id=str(context["user_id"]),
                verification_scope="artifact_integrity",
                **publication,
                **comparison,
                **structure,
            )["checks"][0]
        )
    return {"status": "verified", "code": "result_verified", "checks": checks}


def _employee_admission(run, step, call, output, context) -> dict[str, Any]:
    from app.application.employee_runtime.task_continuity import (
        SOURCE,
        _public_task,
        _step_from,
        load_employee_task_ledger,
        task_admission_origin,
    )
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest as canonical_hash
    from app.infrastructure.workspace import workspace_root

    source = "employee_task_ledger"
    params = step.params
    payload = dict(params["input"]) if isinstance(params.get("input"), dict) else {}
    for key, value in params.items():
        if key not in {
            "employee_id",
            "pack_id",
            "tool_name",
            "id",
            "task",
            "user_request",
            "input",
        }:
            payload.setdefault(key, value)
    if (
        str(payload.get("continuity_action") or "").strip() != "start"
        or payload.get("execute_limit") is not None
    ):
        return _report("inconclusive", "result_verifier_unavailable", source)
    root = workspace_root()
    origin = task_admission_origin({**context, "node_id": step.node_id}, root)
    contract = call.metadata.get("verification_contract") or {}
    if (
        any(
            not origin[key]
            for key in ("run_id", "step_id", "node_id", "idempotency_key", "user_id", "tenant_id")
        )
        or origin["workspace_sha256"] != contract.get("workspace_sha256")
        or context.get("node_id", step.node_id) != step.node_id
    ):
        return _report("failed", "result_employee_scope_mismatch", source)
    ledger = load_employee_task_ledger(root)
    matches = [row for row in ledger["tasks"].values() if row.get("agent_admission") == origin]
    if len(matches) != 1:
        return _report("inconclusive", "result_employee_admission_unavailable", source)
    row = matches[0]
    data = output.get("data") or {}
    task_id = row["task_id"]
    events = [item for item in ledger["events"] if item.get("task_id") == task_id]
    if (
        ledger["tasks"].get(task_id) is not row
        or str(row.get("user_id")) != origin["user_id"]
        or str(row.get("tenant_id")) != origin["tenant_id"]
        or row.get("owner_employee") != "clerk"
        or row.get("holder_employee") != "clerk"
        or data.get("source") != SOURCE
        or data.get("task_id") != task_id
        or data.get("employee_id") != "clerk"
        or data.get("business_success") is not False
        or data.get("task") != _public_task(row)
        or len(events) != 1
        or events[0].get("kind") != "task_created"
        or events != data.get("events")
        or events[0].get("evidence") != data.get("evidence")
    ):
        return _report("failed", "result_employee_admission_mismatch", source)
    expected_steps = [
        _step_from(task_id, raw, index) for index, raw in enumerate(payload.get("steps") or [])
    ]
    expected = {
        "goal": str(
            payload.get("goal")
            or str(
                params.get("task")
                or params.get("user_request")
                or params.get("message")
                or run.message
                or ""
            ).strip()
        ),
        "conditions": dict(payload.get("conditions") or {}),
        "constraints": list(payload.get("constraints") or []),
        "business_data": dict(payload.get("business_data") or {}),
        "requirements": list(payload.get("requirements") or []),
        "steps": expected_steps,
        "status": "running",
        "error_code": "",
        "error_message": "",
        "result_payload": {},
        "completed_steps": [],
        "authorized_employees": ["clerk"],
        "grants": {"clerk": ["*"]},
    }
    if any(row.get(key) != value for key, value in expected.items()):
        return _report("inconclusive", "result_employee_admission_changed", source)
    return _report(
        "verified",
        "result_verified",
        source,
        scope="task_admission",
        task_id=task_id,
        current_child_status=row["status"],
        admission_verified=True,
        business_effect_verified=False,
        origin_sha256=canonical_hash(origin),
        task_sha256=canonical_hash(row),
    )


def verify_independent_result(
    *, run: Any, step: Any, call: Any, output: dict[str, Any], context: dict[str, Any]
) -> dict[str, Any]:
    """Read server-selected evidence under the original authenticated task scope."""
    from app.application.agent_orchestrator.tool_spec import execution_tool_identity

    action = execution_tool_identity(step.tool_id, step.action, step.params)
    if action[0] == "excel_vector_index" and action[1] in {"execute", "delete"}:
        from app.application.excel_vector_verification import verify_excel_vector

        if not _scope_matches(run, step, call, context):
            return _report("failed", "result_scope_mismatch", "task_scope")
        return verify_excel_vector(step, call, output, context)
    if action == ("super_employee", "develop"):
        from app.application.agent_orchestrator.tool_permission import actor_tool_denial
        from app.application.super_employee.engineering import verify_engineering
        from app.application.super_employee.engineering_action import (
            engineering_request_id,
            original_engineering_call,
        )

        source = "engineering_git_receipt"
        denied = actor_tool_denial(*action, context, step.params)
        if denied is not None or not original_engineering_call(run, step, call, context):
            return _report("inconclusive", "engineering_scope_unavailable", source)
        if not verify_engineering(
            workspace_id=step.params["workspace_id"],
            request_id=engineering_request_id(run, step, call),
            result=output,
            operation=step.params.get("operation", "change"),
            publish=step.params.get("publish", False),
            open_pr=step.params.get("open_pr", False),
            patch=step.params.get("patch"),
        ):
            return _report("failed", "engineering_receipt_mismatch", source)
        return _report(
            "verified",
            "result_verified",
            source,
            workspace_id=step.params["workspace_id"],
            operation=step.params.get("operation", "change"),
            branch=output["branch"],
            commit=output["commit"],
            tree=output["tree"],
            verification=output["verification"],
            published=output["published"],
            **({"pull_request": output["pull_request"]} if step.params.get("open_pr") else {}),
        )
    if action == ("super_employee", "execute"):
        from app.application.super_employee.canonical import verify_receipt

        return verify_receipt(run=run, step=step, call=call, output=output, context=context)
    attachment_read = action == ("conversation_history", "read_attachment")
    employee = (
        str(
            next(
                (
                    step.params[key]
                    for key in ("employee_id", "pack_id", "tool_name", "id")
                    if step.params.get(key)
                ),
                "",
            )
        ).strip()
        if action == ("employee", "execute")
        else ""
    )
    file_action = action in _FILE_ACTIONS or (
        action == ("employee", "execute") and employee in _GENERATORS
    )
    from app.domain.workbook_write_contract import WORKBOOK_WRITER

    workbook_write = action == ("employee", "execute") and employee == WORKBOOK_WRITER
    from app.application.agent_orchestrator.verification_development import development_action

    development = action == ("employee", "execute") and bool(development_action(step.params)[1])
    workbook_read = step.tool_id == "excel_analysis" and step.action in {
        "read",
        "structure",
        "query",
        "statistics",
        "aggregate",
    }
    catalog_action = step.tool_id == "catalog_products_v1" and step.action in {
        "append_price",
        "correct_price",
    }
    from app.application.agent_orchestrator.verification_transactions import (
        FINANCE_ACTIONS,
        PURCHASE_ACTIONS,
        SALES_ACTIONS,
    )

    sales_action = step.tool_id == "sales" and step.action in SALES_ACTIONS
    sales_closed_loop = action in {
        ("sales", "execute_closed_loop"),
        ("sales", "verify_closed_loop"),
    }
    purchase_action = step.tool_id == "purchase" and step.action in PURCHASE_ACTIONS
    finance_action = step.tool_id == "finance" and step.action in FINANCE_ACTIONS
    cognition_action = step.tool_id == "enterprise_cognition" and step.action in {
        "bind_goal",
        "plan",
        "evaluate",
    }
    kellai_action = action == ("kellai", "send")
    from app.application.agent_orchestrator.verification_surface import (
        supports_surface_verification,
    )

    surface_action = supports_surface_verification(step.tool_id, step.action)
    from app.application.agent_orchestrator.verification_multitask import (
        OPERATIONS,
        canonical_employee_request,
        employee_payload,
    )

    employee_completion = (
        action == ("employee", "execute")
        and str(employee_payload(step.params).get("continuity_action") or "").strip() in OPERATIONS
    )
    employee_admission = action == ("employee", "execute") and employee == "clerk"
    employee_canonical = action == ("employee", "execute") and canonical_employee_request(
        step.params
    )
    employee_assignments = (
        action == ("employee", "execute")
        and isinstance(step.params.get("input"), dict)
        and "assignments" in step.params["input"]
    )
    office_stage = action == ("excel_import", "office_stage")
    template_mutation = step.tool_id == "document_template" and step.action in {
        "create",
        "update",
        "delete",
    }
    business_write = action == ("business_db", "write")
    business_read = action in {
        ("sales", "query"),
        ("sales", "list"),
        ("sales", "get_orders"),
        ("business_db", "read"),
        ("business_db", "query"),
        ("business_db", "list"),
        ("customers", "query"),
        ("products", "query"),
        ("products", "exists"),
        ("materials", "query"),
        ("materials", "list"),
        ("shipment_records", "query"),
        ("shipment_records", "list"),
    }
    shipment_mutation = step.tool_id == "shipment_records" and step.action in {
        "create",
        "update",
        "delete",
    }
    # 发货单文档生成：结果为受控 shipment_outputs 下的 xlsx，生成时登记为 run 产物，
    # 走 artifact 完整性核验，而不是落入「无核验器」被判 blocked。
    shipment_generate = action == ("shipment_orders", "generate")
    inventory_action = step.tool_id == "inventory" and step.action in {
        "stock_in", "stock_out", "transfer", "setup_warehouse", "inventory_count"
    }
    dataset_ingest = action in {
        ("dataset_rag", "ingest_document"),
        ("dataset_rag", "rollback_version"),
        ("dataset_rag", "delete_document"),
    }
    dataset_rebuild = step.tool_id == "dataset_rag" and step.action in {
        "rebuild_index",
        "cancel_rebuild",
    }
    customer_write = step.tool_id == "customers" and step.action in {
        "update",
        "delete",
        "batch_delete",
    }
    elt_preview = action == ("elt_import", "preview")
    elt_execution = action == ("elt_import", "execute")
    memory_action = step.tool_id == "memory_v2" and step.action in {
        "propose_candidate",
        "confirm",
        "reject",
        "correct",
        "delete",
    }
    if not (
        action in {("customers", "create"), ("products", "create")}
        or catalog_action
        or file_action
        or attachment_read
        or workbook_write
        or development
        or workbook_read
        or sales_action
        or sales_closed_loop
        or purchase_action
        or finance_action
        or cognition_action
        or kellai_action
        or surface_action
        or employee_admission
        or employee_canonical
        or bool(employee)
        or employee_assignments
        or elt_preview
        or employee_completion
        or office_stage
        or template_mutation
        or business_write
        or business_read
        or shipment_mutation
        or shipment_generate
        or inventory_action
        or dataset_ingest
        or dataset_rebuild
        or customer_write
        or elt_execution
        or memory_action
    ):
        return _report("inconclusive", "result_verifier_unavailable", "host_registry")
    if not _scope_matches(run, step, call, context):
        return _report("failed", "result_scope_mismatch", "task_scope")
    if employee and output.get("employee_id", employee) != employee:
        return _report("failed", "result_employee_mismatch", "task_scope")
    try:
        from fastapi import HTTPException

        from app.infrastructure.auth.agent_mod_scope import (
            AgentModAuthorizationError,
            _bound_actor,
            agent_dataset_access_context,
        )

        try:
            actor = _bound_actor(context)
        except AgentModAuthorizationError:
            return _report("inconclusive", "result_read_permission_unavailable", "task_scope")
        from app.application.admin_control.solution_reception import (
            checked_output,
            reception_action,
        )

        if employee and not context.get("tenant_id") and reception_action(employee, step.params.get("input")):
            if output == call.output and checked_output(step.params, output):
                return _report("verified", "solution_employee_output_verified", "solution_employee_task",
                               employee_id=employee, **step.params["input"]["solution_source"])
            return _report("failed", "solution_employee_output_mismatch", "solution_employee_task")
        if (
            employee and not context.get("tenant_id") and isinstance(step.params.get("input"), dict)
            and step.params["input"].get("handler") == "specialized"
            and step.params["input"].get("tool") == "list_docs"
        ):
            if output != call.output:
                return _report("failed", "management_skill_receipt_mismatch", "task_scope")
            return _management_documents(step, output)
        if attachment_read:
            from app.application.agent_orchestrator.attachment_inputs import (
                read_bound_chat_attachment,
            )

            data = read_bound_chat_attachment(
                step.params["upload_id"], context, offset=step.params.get("offset")
            )
            if output.get("data") != data:
                return _report("failed", "result_attachment_mismatch", "owned_attachment")
            return _report(
                "verified",
                "result_verified",
                "owned_attachment",
                upload_id=data["upload_id"],
                sha256=data["sha256"],
                coverage=data["coverage"],
            )
        if surface_action:
            from app.application.agent_orchestrator.verification_surface import (
                verify_surface_result,
            )

            return verify_surface_result(run, step, call, output, context)
        if employee_assignments:
            from app.application.employee_runtime.orchestrator import verify_assignment_completion

            return verify_assignment_completion(run, step, call, context, output=output) or _report(
                "inconclusive", "employee_assignment_unverified", "employee_assignment_run"
            )
        if development:
            from app.application.agent_orchestrator.verification_development import (
                verify_development,
            )

            return verify_development(run, step, call, output, context)
        if workbook_write:
            from app.application.agent_orchestrator.verification_workbook import verify_workbook

            return verify_workbook(run, step, call, output, context)
        if workbook_read:
            from app.application.agent_orchestrator.verification_workbook import (
                verify_workbook_read,
            )

            return verify_workbook_read(step, output, context)
        if employee_canonical:
            from app.application.agent_orchestrator.verification_multitask import (
                verify_canonical_employee_completion,
            )

            return verify_canonical_employee_completion(run, step, call, output, context, employee)
        if employee_completion:
            from app.application.agent_orchestrator.verification_multitask import (
                verify_employee_completion,
            )

            return verify_employee_completion(run, step, call, output, context, employee)
        if employee and not file_action and not employee_admission:
            from app.application.agent_orchestrator.subtask_contracts import (
                verify_native_employee_completion,
            )
            from app.application.agent_orchestrator.verification_cognition import (
                verify_super_employee_completion,
            )

            for reader in (verify_super_employee_completion, verify_native_employee_completion):
                report = reader(run, step, call, output, context)
                if report is not None:
                    return report
        if employee_admission:
            return _employee_admission(run, step, call, output, context)
        if office_stage:
            from app.application.elt.docking_approval import verify_office_stage_submission

            return verify_office_stage_submission(run, output, context)
        if template_mutation:
            from app.application.template_mutation_receipt import verify_template_mutation

            return verify_template_mutation(run, step, call, output, context)
        if memory_action:
            from app.application.memory_v2_facade import verify_memory_mutation

            return verify_memory_mutation(step, call, output, context)
        if business_write:
            from app.application.business_db_write_verification import (
                verify_independent_business_write,
            )

            return verify_independent_business_write(step, output, context)
        if business_read:
            from app.application.business_db_write_verification import (
                verify_independent_business_read,
            )

            return verify_independent_business_read(step, output, context)
        if shipment_mutation:
            from app.application.shipment_app_service import verify_agent_shipment_mutation

            return verify_agent_shipment_mutation(step, output, context)
        if action == ("inventory", "setup_warehouse"):
            from app.application.inventory_default_warehouse import verify_warehouse_setup

            return verify_warehouse_setup(step, output, context)
        if inventory_action:
            from app.application.agent_orchestrator.task_background import task_execution_context
            from app.application.inventory_app_service import verify_agent_stock_movement

            if step.action in {"stock_in", "stock_out", "transfer"} and (
                call.metadata.get("idempotency_key") != task_execution_context(run, step)["idempotency_key"]
            ):
                return _report("failed", "result_scope_mismatch", "task_scope")
            return verify_agent_stock_movement(step, output, context, run=run, call=call)
        if sales_closed_loop:
            from app.application.sales.verification import (
                verify_agent_closed_loop,
                verify_agent_closed_loop_read,
            )

            return (
                verify_agent_closed_loop_read(step, output, context)
                if step.action == "verify_closed_loop"
                else verify_agent_closed_loop(step, output, context)
            )
        if dataset_rebuild:
            from app.application.dataset_rag.rebuild_coordinator import verify_agent_rebuild

            return verify_agent_rebuild(step, call, output, context)
        if dataset_ingest:
            from app.application.dataset_rag.document_lifecycle import verify_agent_document

            return verify_agent_document(step, call, output, context)
        if customer_write:
            from app.application.business_db_write_verification import (
                verify_independent_customer_write,
            )

            return verify_independent_customer_write(step, output, context)
        if elt_preview:
            from app.application.elt.preview_confirmation import verify_agent_preview

            return verify_agent_preview(call, output, context)
        if elt_execution:
            from app.application.elt.preview_confirmation import verify_agent_execution

            return verify_agent_execution(step, call, output, context)
        if sales_action:
            from app.application.agent_orchestrator.verification_transactions import (
                verify_sales_result,
            )

            return verify_sales_result(step, call, output, context)
        if purchase_action:
            from app.application.agent_orchestrator.verification_transactions import (
                verify_purchase_result,
            )

            return verify_purchase_result(step, call, output, context)
        if finance_action:
            from app.application.agent_orchestrator.verification_transactions import (
                verify_finance_result,
            )

            return verify_finance_result(step, call, output, context)
        if cognition_action:
            from app.application.agent_orchestrator.verification_cognition import (
                verify_cognition_result,
            )

            return verify_cognition_result(run, step, output, context)
        if kellai_action:
            from app.application.agent_orchestrator.verification_kellai import (
                verify_kellai_delivery,
            )

            return verify_kellai_delivery(run, step, call, context)
        if action in {("customers", "create"), ("customers", "export")}:
            from app.infrastructure.auth.business_scope_gate import (
                check_owned_business_permission,
            )

            try:
                tenant = check_owned_business_permission(actor, "customer.view")
            except HTTPException:
                return _report("inconclusive", "result_read_permission_unavailable", "task_scope")
            if str(tenant) != str(context["tenant_id"]):
                return _report("failed", "result_scope_mismatch", "task_scope")
            if action == ("customers", "create"):
                from app.application.business_db_write_verification import verify_customer_creation

                return verify_customer_creation(step, output, context)
        if action == ("products", "create"):
            from app.application.business_db_write_verification import verify_product_creation

            return verify_product_creation(step, output, context)
        if catalog_action:
            if (
                not {"product.view", "dataset.read"}
                <= agent_dataset_access_context(context).permissions
            ):
                return _report("inconclusive", "result_read_permission_unavailable", "task_scope")
            return _catalog(step, context)
        if action == ("shipment_records", "export"):
            from app.domain.shared_services.auth_service import get_auth_service

            if "shipment.view" not in get_auth_service().get_user_permissions(actor):
                return _report("inconclusive", "result_read_permission_unavailable", "task_scope")
        if action == ("reports", "export"):
            from app.application.agent_orchestrator.verification_reports import verify_report_export

            return verify_report_export(run, step, call, output, context)
        return _files(run, step, call, output, context, _GENERATORS.get(employee, ""))
    except (PermissionError, OSError, RuntimeError, ImportError):
        return _report("inconclusive", "result_source_unavailable", "independent_readback")
    except (AgentModAuthorizationError, HTTPException):
        return _report("inconclusive", "result_read_permission_unavailable", "task_scope")
    except (
        ValueError,
        zipfile.BadZipFile,
        csv.Error,
        ParseError,
    ):
        return _report("failed", "result_evidence_mismatch", "independent_readback")
    except RECOVERABLE_ERRORS:
        return _report("inconclusive", "result_source_unavailable", "independent_readback")
