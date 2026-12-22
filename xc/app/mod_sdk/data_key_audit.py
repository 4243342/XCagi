"""Narrow bridge for the installed business key audit module and its employee."""

from __future__ import annotations

import csv
import hashlib
import io
import json
from collections.abc import Callable
from contextlib import ExitStack

from fastapi import HTTPException, Request

MODULE_ID = "xcagi-data-key-audit"
EMPLOYEE_ID = "data-key-audit-employee"


def _verified_module(owner: str, *, mods_root: str | None = None) -> dict:
    from app.infrastructure.mods.install_receipts import read_verified_install

    install = read_verified_install(MODULE_ID, mods_root=mods_root)
    if (
        not install
        or install.get("requires_restart")
        or install.get("runtime_status") not in {"running", "backend_loaded"}
        or install.get("owner_scope") not in ("", None, owner)
    ):
        raise PermissionError("数据主键审计模块未完成当前账号的签名安装及启用")
    return install


def _verified_employee(mods_root: str | None) -> None:
    from app.application.employee_runtime.loader import verify_direct_python_pack_trust
    from app.infrastructure.mods.install_receipts import _root
    from app.infrastructure.mods.management.paths import trusted_child_path

    employee_root = trusted_child_path(str(_root(mods_root)), "_employees", directory=True)
    pack = trusted_child_path(employee_root, EMPLOYEE_ID, directory=True) if employee_root else None
    if not pack or not verify_direct_python_pack_trust(pack, allow_bundled=False)[0]:
        raise PermissionError("数据主键质检员未完成签名安装")


def _authorize(context: dict, *, employee: bool, mods_root: str | None = None) -> dict:
    from app.infrastructure.auth.agent_mod_scope import AgentModAuthorizationError, _bound_actor

    try:
        products = (MODULE_ID, EMPLOYEE_ID) if employee else (MODULE_ID,)
        actor = _bound_actor(context, required_mod_ids=products)
        tenant = str(actor.tenant_id or "")
        if not tenant or str(context.get("tenant_id") or "") != tenant:
            raise AgentModAuthorizationError("企业租户授权不匹配")
        allowed_scope = {"", EMPLOYEE_ID} if employee else {"", MODULE_ID}
        if context["_actor_authorization"].get("mod_id") not in allowed_scope:
            raise AgentModAuthorizationError("请求绑定了其他扩展")
        if employee:
            _verified_employee(mods_root)
        return _verified_module(f"tenant:{tenant}", mods_root=mods_root)
    except AgentModAuthorizationError as exc:
        raise PermissionError("当前企业账号缺少有效商品授权") from exc


def is_audit_employee(employee_id: str) -> bool:
    normalized = employee_id.replace("_", "-")
    return normalized in {EMPLOYEE_ID, EMPLOYEE_ID.removesuffix("-employee")}


def employee_admission_denial(
    employee_id: str, context: dict, *, payload: dict | None = None
) -> dict | None:
    if not is_audit_employee(employee_id):
        return None
    try:
        _authorize(context, employee=True)
    except (PermissionError, ValueError, OSError):
        return {
            "success": False,
            "error_code": "data_key_audit_entitlement_required",
            "error": "请核对当前企业账号的模块与员工授权，以及已验证的模块和员工安装状态",
            "retryable": False,
        }
    # This SKU has only a deterministic audit handler. Do not let a caller
    # divert the employee to the generic specialized-tool dispatcher.
    if str((payload or {}).get("handler") or "").strip() == "specialized":
        return {
            "success": False,
            "error_code": "data_key_audit_action_unsupported",
            "error": "主键质检员仅支持主键审计，不支持专属工具转发",
            "retryable": False,
        }
    return None


class AuditReceiptError(ValueError):
    """The installed module returned an unverifiable audit result."""


def _receipt_source(payload: dict) -> tuple[str, list[str]] | None:
    if not isinstance(payload, dict):
        return None
    raw, keys = payload.get("csv_text"), payload.get("key_columns")
    if (
        not isinstance(raw, str)
        or not isinstance(keys, list)
        or not 1 <= len(keys) <= 5
        or any(not isinstance(key, str) for key in keys)
    ):
        return None
    return raw, [key.strip() for key in keys]


def _verify_receipt(source: tuple[str, list[str]] | None, result: dict) -> None:
    error = "审计回执与本次输入或结果契约不匹配"
    if source is None or not isinstance(result, dict):
        raise AuditReceiptError(error)
    raw, keys = source
    try:
        expected = hashlib.sha256(
            json.dumps([raw, keys], ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
    except UnicodeError:
        raise AuditReceiptError(error) from None
    count = result.get("record_count")
    missing = result.get("missing_key_records")
    groups = result.get("duplicate_groups")
    if (
        set(result) != {
            "schema",
            "source_sha256",
            "key_columns",
            "record_count",
            "missing_key_records",
            "duplicate_groups",
            "duplicate_record_count",
            "verdict",
            "record_index_base",
            "source_modified",
        }
        or result.get("schema") != "business_key_audit.v1"
        or result.get("source_sha256") != expected
        or result.get("key_columns") != keys
        or result.get("source_modified") is not False
        or type(result.get("record_index_base")) is not int
        or result["record_index_base"] != 1
        or type(count) is not int
        or not 1 <= count <= 2000
        or not isinstance(missing, list)
        or not isinstance(groups, list)
        or type(result.get("duplicate_record_count")) is not int
    ):
        raise AuditReceiptError(error)
    seen: set[int] = set()

    def check_records(records: list) -> None:
        for record in records:
            if type(record) is not int or not 1 <= record <= count or record in seen:
                raise AuditReceiptError(error)
            seen.add(record)

    check_records(missing)
    duplicates = 0
    for group in groups:
        if not isinstance(group, list) or len(group) < 2:
            raise AuditReceiptError(error)
        check_records(group)
        duplicates += len(group)
    if (
        result["duplicate_record_count"] != duplicates
        or result.get("verdict") != ("review_required" if seen else "pass")
    ):
        raise AuditReceiptError(error)

    # Verify CSV shape, cardinality and the declared key partition.
    if len(raw) > 200_000 or len(set(keys)) != len(keys):
        raise AuditReceiptError(error)
    try:
        reader = csv.reader(io.StringIO(raw.removeprefix("\ufeff"), newline=""), strict=True)
        header = [cell.strip() for cell in next(reader, [])]
        if (
            not 1 <= len(header) <= 100
            or not all(header)
            or len(set(header)) != len(header)
            or any(key not in header for key in keys)
        ):
            raise AuditReceiptError(error)
        indexes = [header.index(key) for key in keys]
        missing_records = set(missing)
        # Positive labels identify declared duplicate groups; negative labels
        # identify individual records. Verify the claimed partition, not a new receipt.
        group_by_record = {record: label for label, group in enumerate(groups, 1) for record in group}
        label_by_key: dict[tuple[str, ...], int] = {}
        key_by_label: dict[int, tuple[str, ...]] = {}
        actual_count = 0
        for actual_count, row in enumerate(reader, 1):
            if actual_count > count or len(row) != len(header):
                raise AuditReceiptError(error)
            key = tuple(row[index].strip() for index in indexes)
            if (actual_count in missing_records) != (not all(key)):
                raise AuditReceiptError(error)
            if actual_count in missing_records:
                continue
            label = group_by_record.get(actual_count, -actual_count)
            if label_by_key.setdefault(key, label) != label or key_by_label.setdefault(label, key) != key:
                raise AuditReceiptError(error)
    except csv.Error:
        raise AuditReceiptError(error) from None
    if actual_count != count:
        raise AuditReceiptError(error)


def run_installed(payload: dict, *, context: dict, employee: bool) -> dict:
    from app.infrastructure.mods.install_receipts import _root, _state_dir, state_lock
    from app.mod_sdk.mods_bus import import_mod_backend_py

    # The installation writers already use this receipt lock. Reauthorize at
    # execution, consume that exact verified receipt, and keep the package
    # stable through the bounded read-only audit. Never fall back to source.
    root = _root(None)
    with ExitStack() as locks:
        # Same sorted member lock order as the bundle installer.
        for mod_id in sorted((MODULE_ID, EMPLOYEE_ID) if employee else (MODULE_ID,)):
            locks.enter_context(state_lock(_state_dir(root, mod_id)))
        install = _authorize(context, employee=employee, mods_root=str(root))
        module = import_mod_backend_py(install["installed_root"], MODULE_ID, "audit")
        if module is None or not callable(getattr(module, "audit", None)):
            raise PermissionError("数据主键审计模块后端不可用")
        # Snapshot the request before dispatch; a stale or malformed result must
        # never become a successful manual or employee business receipt.
        source = _receipt_source(payload)
        result = module.audit(payload)
        _verify_receipt(source, result)
        return result


def employee_audit_runner(context: dict) -> Callable[[dict], dict]:
    # Host-only closure; do not place the sealed actor binding in worker input.
    def run(payload: dict) -> dict:
        return run_installed(payload, context=context, employee=True)

    return run


def audit_request(request: Request, payload: dict) -> dict:
    from app.fastapi_routes.domains.agent.route_support import request_runtime_context

    try:
        return run_installed(payload, context=request_runtime_context(request), employee=False)
    except AuditReceiptError as exc:
        raise HTTPException(502, str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(403, "当前账号无权使用该模块或模块未启用") from exc
    except OSError as exc:
        raise HTTPException(503, "模块安装状态暂不可用，请稍后重试") from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
