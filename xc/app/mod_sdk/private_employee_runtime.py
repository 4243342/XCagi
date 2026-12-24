"""Run delivered employees inside an authenticated, signed Mod installation."""

from __future__ import annotations

import hashlib
import inspect
import os
import re
import uuid
from pathlib import Path
from typing import Any

from anyio import from_thread
from fastapi import APIRouter, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse

from app.mod_sdk.owner_workspace import owner_context, owner_workspace
from app.mod_sdk.runtime_frontend import authorized_install


def _runtime(request: Request, mod_id: str):
    install, manifest, owner = authorized_install(request, mod_id)
    if install.get("runtime_status") != "running":
        raise HTTPException(409, "员工扩展后端尚未就绪")
    config = manifest.get("private_employee_runtime")
    if not isinstance(config, dict) or config.get("sdk_version") != 1:
        raise HTTPException(409, "员工扩展运行合同无效")
    return install, config, owner


def _module(install: dict[str, Any], mod_id: str, stem: str):
    from app.mod_sdk.mods_bus import import_mod_backend_py

    if not re.fullmatch(r"[A-Za-z_]\w*(?:/[A-Za-z_]\w*)*", stem):
        raise HTTPException(409, "员工实现入口无效")
    module = import_mod_backend_py(install["installed_root"], mod_id, stem)
    if module is None:
        raise HTTPException(409, "员工实现尚未加载")
    return module


def _work_input(data: dict[str, Any], root: Path) -> None:
    for field in ("file_path", "path", "output_path"):
        value = str(data.get(field) or "").strip()
        if not value:
            continue
        candidate = os.path.abspath(os.path.join(str(root), value))
        if not candidate.startswith(str(root) + os.sep):
            raise HTTPException(403, "员工文件必须属于当前账号工作区")
        path = Path(candidate)
        current = root
        for component in path.relative_to(root).parts:
            current = current / component
            if current.is_symlink():
                raise HTTPException(403, "员工文件不可使用符号链接")
        resolved = path.resolve()
        if not resolved.is_relative_to(root):
            raise HTTPException(403, "员工文件必须属于当前账号工作区")
        data[field] = str(resolved)
    data["workspace_root"] = str(root)


async def _invoke_signed_employee(request, mod_id, admitted):
    from app.application.agent_orchestrator.tool_permission import actor_tool_denial
    from app.application.employee_runtime.executor import _build_enriched_ctx
    from app.infrastructure.auth.dependencies import session_id_from_request

    # Authorization and the verified installation are re-read after task admission.
    # A removed, changed or reassigned pack cannot consume the earlier grant.
    install, config, owner = _runtime(request, mod_id)
    workspace = owner_workspace(mod_id, owner_id=owner)
    if (
        install["package_sha256"] != admitted.payload["package_sha256"]
        or config["employee_id"] != admitted.employee_id
        or str(workspace.root) != admitted.workspace_root
    ):
        raise HTTPException(409, "原签名员工安装或工作区已变化")
    if (
        actor_tool_denial(
            "employee", "execute", admitted.runtime_context, {"employee_id": admitted.employee_id}
        )
        is not None
    ):
        raise HTTPException(403, "当前账号无权执行员工")
    data = dict(admitted.payload["input"])
    _work_input(data, workspace.root.resolve())
    module = _module(install, mod_id, str(config.get("run_module") or ""))
    handler = getattr(module, "run", None)
    if not callable(handler):
        raise HTTPException(409, "员工未提供实际 run(payload, ctx) 实现")
    ctx = _build_enriched_ctx(str(config["employee_id"]), str(workspace.root))
    ctx.update(
        mod_id=mod_id,
        owner_id=owner,
        user_id=admitted.user_id,
        request=request,
        session_id=session_id_from_request(request),
        run_id=admitted.runtime_context["run_id"],
        task_id=admitted.runtime_context["task_id"],
        step_id=admitted.runtime_context["step_id"],
        call_id=admitted.runtime_context["call_id"],
    )
    with owner_context(owner):
        if inspect.iscoroutinefunction(handler):
            result = await handler(data, ctx)
        else:
            result = await run_in_threadpool(handler, data, ctx)
            if inspect.isawaitable(result):
                result = await result
    if not isinstance(result, dict):
        raise HTTPException(409, "员工未返回可验证业务结果")
    files: list[str] = []

    def collect(value: Any) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                if key.endswith("path") and isinstance(item, str):
                    path = Path(item)
                    path = path if path.is_absolute() else workspace.root / path
                    if (
                        path.resolve().is_relative_to(workspace.root.resolve())
                        and path.is_file()
                        and not path.is_symlink()
                    ):
                        relative = path.resolve().relative_to(workspace.root.resolve()).as_posix()
                        if relative not in files:
                            files.append(relative)
                collect(item)
        elif isinstance(value, list):
            for item in value:
                collect(item)

    collect(result)
    return {
        "success": result.get("ok", result.get("success")) is True,
        "data": result,
        "files": files,
        "private_file_sha256": {name: _file_sha256(workspace, name) for name in files},
    }


def _file_sha256(workspace, relative_path: str) -> str:
    with workspace.existing_file(relative_path).open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


async def run_employee(request: Request, mod_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    from app.application.admin_control.employee_run import execute_admitted_employee
    from app.application.agent_orchestrator.runtime_context import without_runtime_identity
    from app.application.agent_orchestrator.unified_task import UnifiedTaskConflictError
    from app.domain.task_lifecycle.agent_runtime_contract import canonical_digest as canonical_hash
    from app.domain.task_lifecycle.employee_work import EmployeeWork
    from app.fastapi_routes.admin_control.employee_execution import _request_key
    from app.fastapi_routes.domains.agent.route_support import request_runtime_context
    from app.infrastructure.tenant_scope import owned_tenant_scope, tenant_scope

    install, config, owner = _runtime(request, mod_id)
    context = request_runtime_context(request)
    tenant = str(context.get("tenant_id") or "")
    workspace = owner_workspace(mod_id, owner_id=owner)
    context.update(tenant_id=tenant, workspace_root=str(workspace.root))
    inputs = without_runtime_identity(payload)
    key = _request_key(inputs, request)
    for field in (
        "owner",
        "owner_id",
        "session_id",
        "idempotency_key",
        "turn_id",
        "_runtime_context",
        "runtime_context",
    ):
        inputs.pop(field, None)
    _work_input(inputs.copy(), workspace.root.resolve())
    workspace.root.mkdir(parents=True, exist_ok=True)
    employee_id = str(config["employee_id"])
    key = key or "private_" + canonical_hash([mod_id, employee_id, inputs])
    work = EmployeeWork(
        employee_id=employee_id,
        task=str(inputs.get("task") or inputs.get("action") or employee_id),
        user_id=int(context["user_id"]),
        tenant_id=int(tenant) if tenant else 0,
        idempotency_key=key,
        session_id="",
        workspace_root=str(workspace.root),
        runtime_context=context,
        payload={"mod_id": mod_id, "package_sha256": install["package_sha256"], "input": inputs},
    )

    def invoke(admitted):
        try:
            return from_thread.run(_invoke_signed_employee, request, mod_id, admitted)
        except HTTPException as exc:
            return {
                "success": False,
                "private_http_status": exc.status_code,
                "error": str(exc.detail),
            }

    def publish():
        with owned_tenant_scope(int(tenant)) if tenant else tenant_scope(None):
            return execute_admitted_employee(work, invoke, source="private_employee")

    try:
        receipt = await run_in_threadpool(publish)
    except UnifiedTaskConflictError as exc:
        raise HTTPException(409, "原请求已绑定不同的安装、输入或授权") from exc
    if receipt.get("error_code") in {"tool_identity_required", "tool_permission_denied"}:
        raise HTTPException(403, "当前账号无权执行员工")
    if receipt.get("private_http_status"):
        raise HTTPException(int(receipt["private_http_status"]), receipt.get("error"))
    if receipt.get("deduplicated"):
        for name, digest in (receipt.get("private_file_sha256") or {}).items():
            try:
                valid = _file_sha256(workspace, name) == digest
            except (OSError, ValueError, HTTPException):
                valid = False
            if not valid:
                receipt.update(
                    success=False,
                    execution_state="unknown",
                    requires_reconciliation=True,
                    error_code="private_employee_file_changed",
                    files=[],
                )
                if isinstance(receipt.get("data"), dict):
                    data = dict(receipt["data"])
                    for field in ("ok", "success"):
                        if field in data:
                            data[field] = False
                    data["error"] = "原员工交付文件已变化"
                    receipt["data"] = data
                break
    fields = (
        "success",
        "run_id",
        "agent_run_id",
        "task_id",
        "idempotency_key",
        "deduplicated",
        "execution_state",
        "requires_reconciliation",
        "retryable",
        "error_code",
    )
    return {
        **{field: receipt[field] for field in fields if field in receipt},
        "data": receipt.get("data") or {},
        "files": receipt.get("files") or [],
    }


async def verify_employee_delivery(request: Request, mod_id: str) -> dict[str, Any]:
    """Delegate to the source's real business probe without registering global employees."""
    install, config, owner = _runtime(request, mod_id)
    source = _module(install, mod_id, str(config.get("probe_module") or ""))
    probe = getattr(source, "verify_delivery", None)
    if not callable(probe):
        raise HTTPException(409, "员工交付缺少实际业务验证探针")
    with owner_context(owner):
        result = probe(request)
        if inspect.isawaitable(result):
            result = await result
    if not isinstance(result, dict):
        raise HTTPException(409, "员工业务探针未返回结果")
    return result


def register_private_employee_routes(app, mod_id: str) -> None:
    router = APIRouter(prefix=f"/api/mod/{mod_id}/employee")

    @router.post("/run")
    async def run(request: Request, payload: dict[str, Any]) -> dict[str, Any]:
        return await run_employee(request, mod_id, payload)

    @router.post("/input")
    async def upload(request: Request, file: UploadFile) -> dict[str, Any]:
        _install, _config, owner = _runtime(request, mod_id)
        workspace = owner_workspace(mod_id, owner_id=owner)
        workspace.root.mkdir(parents=True, exist_ok=True)
        suffix = Path(file.filename or "input").suffix[:16]
        name = "input-" + uuid.uuid4().hex + suffix
        content = await file.read(10 * 1024 * 1024 + 1)
        if len(content) > 10 * 1024 * 1024:
            raise HTTPException(413, "员工输入文件不能超过 10 MB")
        workspace.file_path(name).write_bytes(content)
        return {"success": True, "file_path": name}

    @router.get("/files")
    async def download(request: Request, path: str):
        _install, _config, owner = _runtime(request, mod_id)
        workspace = owner_workspace(mod_id, owner_id=owner)
        try:
            file = workspace.existing_file(path)
        except (OSError, ValueError):
            raise HTTPException(404, "当前账号文件不存在") from None
        return FileResponse(file, filename=file.name)

    app.include_router(router)
