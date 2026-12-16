"""Apply only the immutable configuration authorized for this desktop owner and work order."""

from __future__ import annotations

import json
import re
import zipfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol
from uuid import UUID, uuid4

from fastapi import HTTPException, Request

from app.application.enterprise_solution_handoff import _Scope, _scope, enterprise_solution_plans
from app.application.mod_store.schemas import ModStoreInstallResult
from app.application.tenant_rbac_app_service import TenantIdentityError
from app.infrastructure.mods.package import ModPackageError, ModSignatureError
from app.utils.operational_errors import RECOVERABLE_ERRORS

_PACKAGE_ERRORS = (
    HTTPException,
    ModPackageError,
    ModSignatureError,
    zipfile.BadZipFile,
    *RECOVERABLE_ERRORS,
)
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,127}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_KINDS = {"system", "industry", "custom", "foundation", "employee"}
_MALFORMED = "市场返回的方案清单无效，请重新核对原工单。"


def validate_manifest(manifest: Any) -> dict:
    steps = manifest.get("steps") if isinstance(manifest, dict) else None
    if not isinstance(steps, list) or not 1 <= len(steps) <= 32:
        raise TenantIdentityError(_MALFORMED)
    identities = {}
    clean = []
    for step in steps:
        if (
            not isinstance(step, dict)
            or not isinstance(step.get("action"), str)
            or not step["action"].strip()
        ):
            raise TenantIdentityError(_MALFORMED)
        items = step.get("items")
        if not isinstance(items, list) or not 1 <= len(items) <= 32:
            raise TenantIdentityError(_MALFORMED)
        rows = []
        for item in items:
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("name"), str)
                or not item["name"].strip()
            ):
                raise TenantIdentityError(_MALFORMED)
            kind = item.get("kind")
            if not isinstance(kind, str) or kind not in _KINDS:
                raise TenantIdentityError(_MALFORMED)
            row = {key: item.get(key) for key in ("name", "kind", "status")}
            if row["status"] == "pending_custom" and kind == "custom":
                if any(item.get(key) is not None for key in ("package_id", "version", "sha256")):
                    raise TenantIdentityError(_MALFORMED)
            elif row["status"] == "ready":
                for key, pattern in (
                    ("package_id", _ID),
                    ("version", _VERSION),
                    ("sha256", _DIGEST),
                ):
                    if not isinstance(item.get(key), str) or not pattern.fullmatch(item[key]):
                        raise TenantIdentityError(_MALFORMED)
                    row[key] = item[key]
                identity = (kind, row["version"], row["sha256"])
                if identities.setdefault(row["package_id"], identity) != identity:
                    raise TenantIdentityError(_MALFORMED)
            else:
                raise TenantIdentityError(_MALFORMED)
            rows.append(row)
        clean.append({"action": step["action"], "items": rows})
    return {"steps": clean}


def _authorize(request: Request, scope: _Scope, item: dict, manifest: dict, owner: str) -> None:
    from app.mod_sdk.product_plane import employee_pack_allowed_in_runtime
    from app.mod_sdk.runtime_frontend import authorize_manifest_scope

    if item["kind"] == "employee" and not employee_pack_allowed_in_runtime(
        item["package_id"], manifest
    ):
        raise HTTPException(403, "当前桌面不能使用此员工")
    # Historical public catalog mods omitted scope. Accepted private releases always
    # require this owner and the session's actual private-mod entitlement.
    policy = dict(manifest)
    if item["kind"] == "custom":
        policy["scope"] = "account"
    elif "scope" not in policy and not policy.get("entitlement_mod_id"):
        policy["scope"] = "global"
    authorize_manifest_scope(request, item["package_id"], policy, owner, scope.owner)


def _proof(request: Request, scope: _Scope, item: dict) -> tuple[str, str]:
    from app.infrastructure.mods.install_receipts import PROCESS_ID, read_verified_install
    from app.infrastructure.mods.mod_manager import get_mod_manager
    from app.mod_sdk.runtime_frontend import _verified_file

    pid = item["package_id"]
    if item["kind"] in {"employee", "foundation"}:
        from app.infrastructure.mods.solution_employee_proof import verified_employee_manifest
        from app.mod_sdk.employee_tool_registry import build_employee_pack_tools_detail
        from app.mod_sdk.host_foundation import host_foundation_bridges_ready

        employee = verified_employee_manifest(item)
        if employee:
            _authorize(request, scope, item, employee, "")
            config = employee.get("config") or {}
            if config.get("host_foundation_pack"):
                ready = host_foundation_bridges_ready(config.get("edition"))
            else:
                ready = any(
                    row.get("pack_id") == pid and row.get("runtime_ok") is True
                    for row in build_employee_pack_tools_detail()
                )
            return (
                ("verified", "签名、员工包内容和运行注册已核验。")
                if ready
                else ("pending", "员工包内容已核验，运行注册尚未就绪。")
            )
        if item["kind"] == "employee":
            return "pending", "尚未核验已安装的签名员工包。"
    manager = get_mod_manager()
    root = Path(manager.mods_root)
    # Inspecting an uninstalled item must not create an empty installation receipt directory.
    if not (root / ".install-receipts" / pid / "receipt.json").is_file():
        return "pending", "尚未核验清单指定的版本和安装包。"
    proof = read_verified_install(pid, mods_root=str(root))
    if not proof or (proof.get("package_version"), proof.get("package_sha256")) != (
        item["version"],
        item["sha256"],
    ):
        return "pending", "尚未核验清单指定的版本和安装包。"
    manifest = json.loads(_verified_file(proof, "manifest.json"))
    _authorize(request, scope, item, manifest, proof["owner_scope"])
    if proof["requires_restart"]:
        return "restart_required", "签名包已安装，重启客户端后复核。"
    active = manager.get_mod(pid)
    if (
        proof.get("runtime_process_id") == PROCESS_ID
        and proof["runtime_status"] in {"running", "backend_loaded"}
        and active is not None
        and active.version == item["version"]
        and active.mod_path
        and Path(active.mod_path).resolve() == Path(proof["installed_root"]).resolve()
    ):
        frontend = manifest.get("frontend")
        backend = manifest.get("backend")
        if (
            isinstance(frontend, dict)
            and isinstance(frontend.get("runtime"), dict)
            and isinstance(backend, dict)
            and backend.get("entry")
            and proof["runtime_status"] != "running"
        ):
            return "http_pending", "签名包已加载，供模块界面调用的后端接口尚未就绪。"
        return "verified", "签名、安装文件和当前进程加载状态已核验。"
    return "pending", "签名包已安装，尚未核验当前进程加载状态。"


class SolutionInstaller(Protocol):
    async def from_solution(
        self, item: dict, authorization: str, authorize: Callable[[dict], Awaitable[str]]
    ) -> ModStoreInstallResult: ...


@dataclass(frozen=True)
class _DesktopPlan:
    request: Request
    user_id: int
    session_id: str
    scope: _Scope
    plan: dict
    packages: Callable[[], SolutionInstaller]

    def check_scope(self) -> None:
        if _scope(self.user_id, self.session_id) != self.scope:
            raise TenantIdentityError("企业账号或工作区已变化，请重新核对方案。")

    async def authorize_download(self, item: dict, manifest: dict) -> str:
        # An entitlement or a login can change while a large archive downloads.
        fresh = await _find_plan(self.user_id, self.session_id, self.plan["work_order_no"])
        if fresh.get("approval_digest") != self.plan["approval_digest"]:
            raise TenantIdentityError("已核销方案发生变化，请重新读取。")
        _require_workspace_install(fresh, item)
        if not _has_access(fresh, item):
            raise HTTPException(403, "此包的市场使用权益已变更")
        self.check_scope()
        bound = (
            item["kind"] == "custom"
            or manifest.get("scope") == "account"
            or manifest.get("entitlement_mod_id")
        )
        owner = self.scope.owner if bound else ""
        _authorize(self.request, self.scope, item, manifest, owner)
        return owner

    async def check_item(self, item: dict, apply: bool) -> tuple[str, str]:
        try:
            # This applies equally to packages already installed on the shared host.
            _require_workspace_install(self.plan, item)
            if not _has_access(self.plan, item):
                return "failed", "市场未确认当前账号拥有此版本的使用权益，请核对授权或购买状态。"
            outcome = _proof(self.request, self.scope, item)
            if not apply or outcome[0] in {"verified", "restart_required"}:
                return outcome
            if outcome[0] != "http_pending":
                token = self.scope.token
                authorization = token if token.lower().startswith("bearer ") else f"Bearer {token}"
                installed = await self.packages().from_solution(
                    item, authorization, lambda manifest: self.authorize_download(item, manifest)
                )
                outcome = _proof(self.request, self.scope, item)
                if not installed.success and outcome[0] not in {"verified", "http_pending"}:
                    return "failed", "安装或激活未完成，请核对版本、依赖和本机授权后重试。"
            if outcome[0] == "http_pending":
                from app.infrastructure.mods.mod_manager import ensure_mod_api_ready

                self.check_scope()
                ensure_mod_api_ready(item["package_id"], self.session_id)
                outcome = _proof(self.request, self.scope, item)
            return outcome
        except _DeferredInstall as exc:
            return "pending", str(exc)
        except TenantIdentityError:
            raise
        except _PACKAGE_ERRORS:
            return "failed", "无法核验当前账号权益、签名包或本机安装状态。"

    def matches_report(self, saved: Any, items: list[dict]) -> bool:
        if not isinstance(saved, dict) or not isinstance(saved.get("receipt_id"), str):
            return False
        try:
            UUID(saved["receipt_id"])
        except ValueError:
            return False
        return (
            saved.get("approval_digest") == self.plan["approval_digest"]
            and saved.get("workspace_life_id") == self.scope.life_id
            and saved.get("items") == items
            # Python treats False and 0 as equal. Only integer positions identify items.
            and all(
                type(row.get("step_index")) is int and type(row.get("item_index")) is int
                for row in saved["items"]
            )
        )

    async def report(self, items: list[dict]) -> bool:
        from app.application.market_account import _proxy_json

        previous = self.plan.get("configuration_receipt")
        if previous is not None and not isinstance(previous, dict):
            return False
        # A fresh /mine read can acknowledge a committed POST after a lost response.
        if self.matches_report(previous, items):
            return True
        receipt = {
            "receipt_id": str(uuid4()),
            "approval_digest": self.plan["approval_digest"],
            "workspace_life_id": self.scope.life_id,
            "items": items,
            "previous_receipt_id": (previous or {}).get("receipt_id"),
        }
        try:
            answer = await _proxy_json(
                "POST",
                f"/api/enterprise-solutions/{self.plan['landing_contact_id']}/receipt",
                json_body=receipt,
                authorization=self.scope.token,
                sensitive=True,
                retries=2,
                return_error_payload=True,
                timeout=10.0,
            )
        except (HTTPException, *RECOVERABLE_ERRORS):
            return False
        saved = (
            answer.get("receipt") if isinstance(answer, dict) and answer.get("ok") is True else None
        )
        return self.matches_report(saved, items) and saved["receipt_id"] == receipt["receipt_id"]


async def _find_plan(user_id: int, session_id: str, work_order_no: str) -> dict:
    plans = await enterprise_solution_plans(user_id, session_id)
    matches = [plan for plan in plans if plan["work_order_no"] == work_order_no]
    if len(matches) != 1:
        raise HTTPException(404, "当前企业工作区没有此已核销方案。")
    return matches[0]


class _DeferredInstall(Exception):
    """Market-managed or unknown delivery mode. Preserve the step as pending."""


def _require_workspace_install(plan: dict, item: dict) -> None:
    modes = plan.get("package_install_modes")
    mode = modes.get(item["package_id"]) if isinstance(modes, dict) else None
    if mode == "market_managed":
        raise _DeferredInstall(
            "此付费公开包由市场管理。请在修茈市场「钱包 → 已购资产」管理购买和安装（/wallet/purchased）。"
        )
    if mode != "workspace":
        raise _DeferredInstall("市场尚未确认该版本可以在此工作区安装。请刷新方案后重试。")


def _has_access(plan: dict, item: dict) -> bool:
    access = plan.get("package_access")
    return isinstance(access, dict) and access.get(item["package_id"]) is True


async def configure_solution(
    request: Request,
    user_id: int,
    session_id: str,
    work_order_no: str,
    *,
    apply: bool,
    packages: Callable[[], SolutionInstaller],
) -> dict:
    scope = _scope(user_id, session_id)
    plan = await _find_plan(user_id, session_id, work_order_no)
    if not plan.get("manifest"):
        raise HTTPException(409, "此历史方案只有交付说明，请按原工单实施。")
    # Bind the click to the approval actually shown before any local operation.
    expected = request.headers.get("if-match")
    if expected is not None and expected != f'"{plan["approval_digest"]}"':
        raise HTTPException(412, "方案已更新，请重新读取并核对后再操作。")
    desktop = _DesktopPlan(request, user_id, session_id, scope, plan, packages)
    desktop.check_scope()
    results = []
    handled = {}
    for step_index, step in enumerate(plan["manifest"]["steps"]):
        for item_index, item in enumerate(step["items"]):
            if item["status"] == "pending_custom":
                status, detail = "pending_custom", "本项未指定可安装制品，配置与交付方式待确认。"
            else:
                pid = item["package_id"]
                if pid not in handled:
                    handled[pid] = await desktop.check_item(item, apply)
                status, detail = handled[pid]
            results.append(
                {
                    "step_index": step_index,
                    "item_index": item_index,
                    "status": "pending"
                    if status in {"restart_required", "http_pending"}
                    else status,
                    "detail": detail,
                }
            )
    desktop.check_scope()
    result = {
        "work_order_no": work_order_no,
        "approval_digest": plan["approval_digest"],
        "items": results,
    }
    if apply:
        result["reported"] = await desktop.report(results)
        desktop.check_scope()
    else:
        result["reported"] = desktop.matches_report(plan.get("configuration_receipt"), results)
    return result
