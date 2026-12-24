"""Installed employee pack discovery and authenticated, synchronous task delivery."""

from __future__ import annotations

import hashlib
import logging
import os
import uuid
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

if TYPE_CHECKING:
    from app.domain.task_lifecycle.employee_work import EmployeeWork

logger = logging.getLogger(__name__)


def _execute_pack(work, *, pack_entry: str):
    from app.application.employee_runtime.executor import execute_employee_task_local
    from app.application.tools.workflow_spreadsheet_scope import employee_output_receipts

    result = execute_employee_task_local(
        work.employee_id,
        work.task,
        work.payload,
        user_id=work.user_id,
        workspace_root=work.workspace_root,
        runtime_context=work.runtime_context,
        pack_entry=pack_entry,
    )
    # Hosted office downloads require a tenant. Personal desktop callers keep
    # the native package file path in the original tool receipt.
    if result.get("success") is True and work.tenant_id:
        artifacts = employee_output_receipts(
            work.employee_id, result, work.runtime_context, work.workspace_root
        )
        if artifacts:
            result["artifacts"] = artifacts
    return result


def _pack_response(receipt: dict[str, Any], *, member_result: bool = False) -> JSONResponse:
    business = receipt.get("result")
    business = business if isinstance(business, dict) else {}
    outputs = business.get("outputs")
    handler = (
        outputs[0]
        if isinstance(outputs, list) and len(outputs) == 1 and isinstance(outputs[0], dict)
        else {}
    )
    native = handler.get("output")
    ok = receipt.get("success") is True
    message = str(receipt.get("message") or receipt.get("error") or "")
    # Delegation replaces the caller's result with the refreshed, scope-checked child.
    child = receipt.get("child_receipt")
    agent = handler
    if (
        isinstance(child, dict)
        and child.get("source") == "child_run"
        and child.get("parent_run_id") == receipt.get("run_id")
        and child.get("run_id") == receipt.get("child_run_id")
        and isinstance(child.get("final_output"), dict)
    ):
        agent = child["final_output"].get("xiaox_result") or {}
    if isinstance(agent, dict) and agent.get("handler") == "agent":
        from app.mod_sdk.manifest_employee_runtime import ManifestEmployeeRuntime

        native = ManifestEmployeeRuntime.agent_result(
            {
                **agent,
                "ok": ok and agent.get("ok") is True,
                "error": message or agent.get("error") or "员工未交付已核验的结果",
            }
        )
    if not isinstance(native, dict) or "ok" not in native:
        native = {
            "ok": ok,
            "summary": message or str(business.get("summary") or ""),
            "items": [native] if ok and isinstance(native, dict) else [],
            "warnings": [],
            "error": "" if ok else message,
            "meta": {},
        }
    elif not ok and native.get("ok"):
        native = {**native, "ok": False, "error": message or "员工任务尚未核验"}
    fields = (
        "run_id",
        "agent_run_id",
        "task_id",
        "idempotency_key",
        "execution_state",
        "execution_status",
        "approval_request_id",
        "deduplicated",
        "requires_reconciliation",
        "retryable",
        "error_code",
        "artifacts",
    )
    body = {key: receipt[key] for key in fields if key in receipt}
    # The direct worker emits an output only after its business function
    # returns. A host exception, access check or dispatch failure has no such output.
    native_returned = (
        receipt.get("source") == "employee_runtime.local"
        and business.get("handlers") == ["direct_python"]
        and handler.get("handler") == "direct_python"
        and handler.get("ok") is False
        and isinstance(handler.get("output"), dict)
        and handler["output"].get("ok") is False
    )
    denial_codes = (
        "tool_identity_required",
        "tool_permission_denied",
        "employee_file_access_denied",
        "employee_host_admin_required",
    )
    denied = receipt.get("error_code") in denial_codes or native.get("error_code") in denial_codes
    for_host_reconciliation = receipt.get("requires_reconciliation") or receipt.get(
        "reconciliation_required"
    )
    delivered = ok or (
        receipt.get("execution_state") == "failed"
        and not denied
        and not for_host_reconciliation
        and (native_returned or (member_result and business.get("member_returned") is True))
        and native.get("ok") is False
    )
    body.update(success=delivered, data=native)
    if not delivered:
        body["error"] = native.get("error") or message
    code = 200
    if denied:
        code = 403
    elif receipt.get("execution_state") in {
        "unknown",
        "running",
        "queued",
        "waiting_input",
        "waiting_auth",
        "waiting_user",
        "waiting_approval",
    }:
        code = 202
    return JSONResponse(body, status_code=code)


def _implicit_pack_key(
    path: str, inputs: dict[str, Any], employee_id: str, context: dict[str, Any]
) -> str:
    from app.application.admin_control.employee_run import read_employee_receipt
    from app.application.agent_orchestrator.tool_permission import actor_tool_denial
    from app.application.employee_runtime.loader import load_employee_pack_from_disk
    from app.application.employee_runtime.office_workers import is_trusted_workbook_pack
    from app.application.office_parse_app_service import EMPLOYEE_BY_SUFFIX
    from app.application.tools.workflow_spreadsheet_scope import (
        office_reader_source,
        workflow_file_snapshot,
    )
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest as canonical_hash

    key = "pack_" + canonical_hash([path, inputs])
    source = office_reader_source(inputs)
    if employee_id not in EMPLOYEE_BY_SUFFIX.values() or not source:
        return key
    if actor_tool_denial("employee", "execute", context, {"employee_id": employee_id}):
        return key
    try:
        if not is_trusted_workbook_pack(employee_id, load_employee_pack_from_disk(employee_id)):
            return key
    except (OSError, ValueError):
        return key
    # A historical unversioned admission with unsettled effects still owns its call.
    previous = read_employee_receipt(employee_id, key, context)
    if previous and previous["execution_state"] not in {
        "completed",
        "failed",
        "cancelled",
        "rejected",
    }:
        return key
    try:
        with workflow_file_snapshot(source, context) as snapshot, snapshot.open("rb") as stream:
            revision = hashlib.file_digest(stream, "sha256").hexdigest()
    except (OSError, ValueError):
        # The admitted worker returns the original file-access error, with an
        # auditable task. A previous successful snapshot cannot satisfy this read.
        revision = "unavailable"
    context["_pack_reader_sha256"] = revision
    return "pack_" + canonical_hash([path, inputs, revision])


def run_employee_pack_request(
    request: Request,
    employee_id: str,
    stem: str,
    payload: dict[str, Any],
    *,
    member: tuple[str, Callable[[EmployeeWork], dict[str, Any]]] | None = None,
):
    from app.application.agent_orchestrator.runtime_context import without_runtime_identity
    from app.fastapi_routes.domains.agent.route_support import request_runtime_context

    context = request_runtime_context(request)
    from app.application.admin_control.employee_run import execute_admitted_employee
    from app.application.agent_orchestrator.unified_task import UnifiedTaskConflictError
    from app.application.office_parse_app_service import EMPLOYEE_BY_SUFFIX
    from app.domain.task_lifecycle.employee_work import EmployeeWork
    from app.domain.workbook_write_contract import WORKBOOK_WRITER
    from app.fastapi_routes.admin_control.employee_execution import _request_key
    from app.infrastructure.auth.agent_mod_scope import _bound_actor
    from app.infrastructure.tenant_scope import owned_tenant_scope, tenant_scope
    from app.mod_sdk.owner_workspace import owner_workspace

    tenant = str(context.get("tenant_id") or "")
    context["tenant_id"] = tenant
    host_workspace = Path(context["workspace_root"])
    actor = _bound_actor(context)
    platform = actor.role == "admin" and actor.tier == "admin" and actor.tenant_id is None
    if platform and member is None:
        from app.utils.path_io.path_utils import get_app_data_dir

        # Existing installations store host-owned package files here. A tenant
        # cannot claim that shared directory through a request or a relative path.
        workspace = Path(
            os.environ.get("EMPLOYEE_WORKSPACE_ROOT")
            or Path(get_app_data_dir()) / "mods" / "_employees" / "workspace"
        ).resolve()
        workspace.mkdir(parents=True, exist_ok=True)
    elif platform:
        workspace = host_workspace
    else:
        workspace = owner_workspace(employee_id, owner_id=f"{tenant}/{actor.id}").root
    context["workspace_root"] = str(workspace)
    if payload.get("workspace_root") and str(payload["workspace_root"]) not in {
        str(host_workspace),
        str(workspace),
    }:
        raise HTTPException(403, detail="员工工作区必须使用服务器配置")
    inputs = without_runtime_identity(payload)
    key = _request_key(inputs, request)
    for field in (
        "idempotency_key",
        "turn_id",
        "session_id",
        "run_id",
        "agent_run_id",
        "task_id",
        "runtime_context",
        "_runtime_context",
        "employee_id",
        "pack_id",
    ):
        inputs.pop(field, None)
    # File readers and the reviewed writer resolve uploads and prior artifact URLs
    # inside their existing actor-bound tool. Other file paths belong to this workspace.
    file_fields = ["output_relpath", "output_path", "template_relpath", "template_path"]
    if employee_id not in {*EMPLOYEE_BY_SUFFIX.values(), WORKBOOK_WRITER}:
        file_fields.extend(("file_path", "path", "excel_path"))
    for field in file_fields:
        raw = inputs.get(field)
        if raw and not (workspace / str(raw)).resolve().is_relative_to(workspace.resolve()):
            raise HTTPException(403, detail="文件不属于当前员工工作区")
    task = str(
        inputs.get("task") or inputs.get("user_request") or inputs.get("action") or employee_id
    )
    try:
        with owned_tenant_scope(int(tenant)) if tenant else tenant_scope(None):
            if member is None:
                execute = partial(_execute_pack, pack_entry=stem)
                source = "employee_pack"
                key = key or _implicit_pack_key(request.url.path, inputs, employee_id, context)
            else:
                from app.domain.task_lifecycle.agent_runtime_contract import (
                    canonical_digest as canonical_hash,
                )

                mod_id, execute = member
                source = "workflow_mod_employee"
                # Reusing an explicit key reopens the original mounted member's observation.
                key = "member_" + canonical_hash([mod_id, employee_id, key or uuid.uuid4().hex])
            work = EmployeeWork(
                employee_id=employee_id,
                task=task,
                payload=inputs,
                user_id=int(actor.id),
                tenant_id=int(tenant) if tenant else 0,
                session_id="",
                workspace_root=str(workspace),
                idempotency_key=key,
                runtime_context=context,
            )
            receipt = execute_admitted_employee(work, execute, source=source)
    except UnifiedTaskConflictError:
        return JSONResponse(
            {
                "success": False,
                "error_code": "task_idempotency_conflict",
                "data": {"ok": False, "error": "原请求标识已绑定不同任务"},
            },
            status_code=409,
        )
    return _pack_response(receipt, member_result=member is not None)


def build_employee_pack(mod_id: str, stem: str, label: str, backend_dir: str) -> dict[str, Any]:
    """Preserve the pack manifest's registration and discovery contract."""

    def register_fastapi_routes(app, mid: str) -> None:
        router = APIRouter(prefix=f"/api/mod/{mid}", tags=[f"emp-pack-{mid}"])

        @router.get("/employees")
        async def list_employees():
            return {"success": True, "data": [{"id": mod_id, "label": label, "summary": ""}]}

        @router.get("/employees/" + mod_id + "/status")
        async def emp_status():
            return {"success": True, "data": {"employee_id": mod_id, "status": "ready"}}

        @router.post("/employees/" + mod_id + "/run")
        def emp_run(request: Request, payload: dict[str, Any] | None = None):
            return run_employee_pack_request(request, mod_id, stem, payload or {})

        app.include_router(router)
        logger.info("employee_pack routes registered mod_id=%s emp=%s", mid, mod_id)

    def mod_init() -> None:
        logger.info("employee_pack backend init")

    return {
        "EMPLOYEE_ID": mod_id,
        "STEM": stem,
        "LABEL": label,
        "register_fastapi_routes": register_fastapi_routes,
        "mod_init": mod_init,
    }
