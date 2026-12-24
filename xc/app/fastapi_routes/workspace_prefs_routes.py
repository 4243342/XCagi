"""工作区偏好 API — 租户级跨设备同步。"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any

from anyio import CapacityLimiter
from anyio.lowlevel import RunVar
from anyio.to_thread import run_sync
from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from app.application.enterprise_autonomy_grants import (
    WorkspaceAutonomyAuthorizationError,
    direct_grant_session,
)
from app.application.tenant_workspace_prefs import (
    ENTERPRISE_LEVEL_KEY,
    ENTERPRISE_MODEL_KEY,
    PERSONAL_LEVEL_KEY,
    WorkspaceIdentityHostRequired,
    WorkspacePrefsScopeConflict,
    WorkspacePrefsVersionConflict,
    _host_verified_autonomy_level,
    bind_selected_industry_for_user,
    enterprise_autonomy_facts,
    enterprise_intelligence_scope,
    get_workspace_prefs,
    patch_workspace_prefs,
    personal_intelligence_owner,
    resolve_workspace_owner_id,
    workspace_intelligence_level,
    workspace_life_identity,
    workspace_membership_binding,
    workspace_model_choice,
    workspace_prefs_revision,
)
from app.domain.identity import autonomy_facts
from app.infrastructure.auth.dependencies import (
    get_logged_in_user,
    resolve_session_user,
    session_id_from_request,
)
from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/workspace", tags=["workspace"])
_PREFS_WRITES: RunVar[CapacityLimiter] = RunVar("workspace_prefs_writes")
_PREFS_JOBS: set[asyncio.Task[Any]] = set()


class WorkspacePrefsPatch(BaseModel):
    model_config = ConfigDict(extra="ignore")

    # Optional during the rolling client upgrade; clients that supply it get
    # explicit compare-and-swap protection against another device's changes.
    expected_revision: int | None = Field(default=None, ge=0, strict=True)
    expected_owner_id: str | None = Field(default=None, min_length=1, max_length=160)

    selected_industry_id: str | None = Field(default=None, max_length=32)
    industry_mod_id: str | None = None
    workflow_ai_employees: dict[str, bool] | None = None
    product_flow_completed: bool | None = None
    host_pack_acknowledged: bool | None = None


class EnterprisePreferenceUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_owner_id: str = Field(min_length=1, max_length=160)
    expected_revision: int = Field(ge=0, strict=True)


class IntelligenceUpdate(EnterprisePreferenceUpdate):
    level: int | None = Field(ge=1, le=6, strict=True)


class ModelUpdate(EnterprisePreferenceUpdate):
    provider: str | None = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,31}$")
    model: str | None = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_./:@+\-]{0,255}$")


def _enterprise_scope(request: Request) -> tuple[Any, str, bool]:
    actor = get_logged_in_user(request)
    scope = enterprise_intelligence_scope(actor)
    if scope is None:
        raise HTTPException(status_code=403, detail="缺少有效的企业身份")
    return actor, *scope


def _intelligence_snapshot(
    actor_id: int, owner: str, editable: bool, prefs: dict[str, Any]
) -> dict[str, Any]:
    personal = owner == f"session:{actor_id}"
    level = workspace_intelligence_level(prefs, personal=personal)
    try:
        identity = workspace_life_identity(actor_id)
        facts = {} if personal else enterprise_autonomy_facts(actor_id, prefs, identity)
    except WorkspaceIdentityHostRequired:
        raise
    except ValueError as exc:
        # Incomplete legacy ownership must not certify autonomy, yet levels remain readable.
        logger.warning("workspace intelligence identity unavailable: %s", exc)
        identity = None
        facts = autonomy_facts(
            membership=None,
            enterprise_active=False,
            execution_level=1 if level is None else level,
            personal=personal,
        )
    return {
        "owner_id": owner,
        "editable": editable,
        "level": level,
        "revision": workspace_prefs_revision(prefs),
        "life_identity": identity,
        **facts,
    }


def _get_intelligence(request: Request):
    actor = get_logged_in_user(request)
    scope = enterprise_intelligence_scope(actor)
    if personal_intelligence_owner(actor, actor.id) and (scope is None or scope[1]):
        scope = f"session:{actor.id}", True
    if scope is None:
        raise HTTPException(403, "缺少有效的个人或企业身份")
    owner, editable = scope
    if editable and owner.startswith("tenant:"):
        from app.db.session import get_host_db

        with get_host_db() as db:
            editable = direct_grant_session(
                db, actor.id, actor.tenant_id, session_id_from_request(request)
            )
    try:
        return actor.id, _intelligence_snapshot(
            actor.id, owner, editable, get_workspace_prefs(owner, strict=True)
        )
    except WorkspaceIdentityHostRequired as exc:
        raise HTTPException(503, "请连接主运行电脑以核验生命身份") from exc


async def _with_subscription(actor_id: int, snapshot: dict[str, Any]) -> dict[str, Any]:
    if snapshot.get("life_identity") is None:
        snapshot["subscription_level"] = None
        return snapshot
    from app.application.market_account import fetch_market_subscription_level

    try:
        binding = await run_sync(workspace_membership_binding, actor_id, snapshot)
        membership = await fetch_market_subscription_level(*binding) if binding else None
        snapshot["subscription_level"] = membership
        if await run_sync(workspace_membership_binding, actor_id, snapshot) != binding:
            raise WorkspacePrefsScopeConflict("workspace_membership_binding_changed")
    except ValueError as exc:
        raise HTTPException(409, "账号或会员归属已变化，请重新读取智能等级") from exc
    if snapshot["owner_id"] == f"session:{actor_id}":
        snapshot.update(
            autonomy_facts(
                membership=membership,
                enterprise_active=False,
                execution_level=snapshot["level"],
                verified_level=await run_sync(
                    _host_verified_autonomy_level, snapshot["life_identity"]
                ),
                personal=True,
            )
        )
    return snapshot


@router.get("/intelligence")
async def get_enterprise_intelligence(request: Request, response: Response):
    response.headers["Cache-Control"] = "private, no-store"
    return await _with_subscription(*(await run_sync(_get_intelligence, request)))


def _save_intelligence(
    body: IntelligenceUpdate, actor_id: int, snapshot: dict[str, Any], credential: str
) -> dict[str, Any]:
    owner = snapshot["owner_id"]
    personal = owner == f"session:{actor_id}"
    if not snapshot["editable"]:
        raise HTTPException(status_code=403, detail="仅本企业主账号可修改智能等级")
    if body.expected_owner_id != owner:
        raise HTTPException(status_code=409, detail="账号归属已变化，请重新读取智能等级")
    if personal and body.level is None:
        raise HTTPException(422, "个人账号请选择 L1 至 L6")
    if body.level is not None and body.level > snapshot["entitled_autonomy_level"]:
        raise HTTPException(status_code=403, detail="所选等级超出当前授权范围")
    try:
        prefs = patch_workspace_prefs(
            owner,
            {PERSONAL_LEVEL_KEY if personal else ENTERPRISE_LEVEL_KEY: body.level},
            expected_revision=body.expected_revision,
            personal_actor_id=actor_id if personal else None,
            enterprise_actor_id=None if personal else actor_id,
            expected_life_id=None if personal else snapshot["life_identity"]["life_id"],
            grant_session_id=None if personal else credential,
        )
    except WorkspaceAutonomyAuthorizationError as exc:
        raise HTTPException(403, "当前会话或企业授权已变化，请重新读取") from exc
    except WorkspacePrefsScopeConflict as exc:
        raise HTTPException(409, "账号归属已变化，请重新读取智能等级") from exc
    except WorkspacePrefsVersionConflict as exc:
        raise HTTPException(409, "智能等级设置已变化，请重新读取") from exc
    return _intelligence_snapshot(actor_id, owner, True, prefs)


@router.put("/intelligence")
async def set_enterprise_intelligence(body: IntelligenceUpdate, request: Request):
    actor_id, snapshot = await run_sync(_get_intelligence, request)
    if snapshot["owner_id"] == f"session:{actor_id}":
        snapshot = await _with_subscription(actor_id, snapshot)
    saved = await run_sync(
        _save_intelligence, body, actor_id, snapshot, session_id_from_request(request)
    )
    from app.application.desktop_consent import revoke_on_downgrade

    snapshot = await _with_subscription(actor_id, saved)
    await run_sync(revoke_on_downgrade, request, snapshot)
    return snapshot


def _model_snapshot(owner: str, editable: bool, prefs: dict[str, Any]) -> dict[str, Any]:
    provider, model, _ = workspace_model_choice(prefs) or (None, None, None)
    return {
        "owner_id": owner,
        "editable": editable,
        "provider": provider,
        "model": model,
        "revision": workspace_prefs_revision(prefs),
    }


@router.get("/enterprise-solutions")
async def get_enterprise_solutions(request: Request, response: Response):
    from app.application.desktop_admin_gate import is_desktop_runtime
    from app.application.enterprise_solution_handoff import enterprise_solution_plans
    from app.application.tenant_rbac_app_service import TenantIdentityError

    response.headers["Cache-Control"] = "private, no-store"
    actor = get_logged_in_user(request)
    if not is_desktop_runtime():
        raise HTTPException(403, "请在企业桌面的小C中读取方案。")
    try:
        plans = await enterprise_solution_plans(actor.id, session_id_from_request(request))
    except TenantIdentityError as exc:
        raise HTTPException(403, str(exc)) from None
    except RECOVERABLE_ERRORS:
        raise HTTPException(503, "暂时无法核验小C工作区，请稍后重试。") from None
    return {"plans": plans}


async def _configure_enterprise_solution(work_order_no: str, request: Request, response: Response, *, apply: bool):
    from app.application.desktop_admin_gate import is_desktop_runtime
    from app.application.enterprise_solution_configuration import configure_solution
    from app.application.tenant_rbac_app_service import TenantIdentityError
    from app.fastapi_routes.mod_store_routes import _packages

    response.headers["Cache-Control"] = "private, no-store"
    actor = get_logged_in_user(request)
    if not is_desktop_runtime():
        raise HTTPException(403, "请在企业桌面的小C中操作方案。")
    try:
        return await configure_solution(
            request, actor.id, session_id_from_request(request), work_order_no, apply=apply, packages=_packages,
        )
    except TenantIdentityError as exc:
        raise HTTPException(403, str(exc)) from None
    except RECOVERABLE_ERRORS:
        raise HTTPException(503, "暂时无法核验小C工作区，请稍后重试。") from None


@router.post("/enterprise-solutions/{work_order_no}/apply")
async def apply_enterprise_solution(work_order_no: str, request: Request, response: Response):
    return await _configure_enterprise_solution(work_order_no, request, response, apply=True)


@router.get("/enterprise-solutions/{work_order_no}/verification")
async def verify_enterprise_solution(work_order_no: str, request: Request, response: Response):
    return await _configure_enterprise_solution(work_order_no, request, response, apply=False)


@router.get("/model")
def get_enterprise_model(request: Request, response: Response):
    _, owner, editable = _enterprise_scope(request)
    response.headers["Cache-Control"] = "private, no-store"
    editable = editable and not os.environ.get("XCAGI_AGENT_RUNTIME_CONFIG", "").strip()
    return _model_snapshot(owner, editable, get_workspace_prefs(owner, strict=True))


@router.put("/model")
def set_enterprise_model(body: ModelUpdate, request: Request):
    from app.application.agent_runtime.configuration import (
        RuntimeSetupError,
        validate_account_model_choice,
    )
    from app.application.modstore_conversation_app import request_model_scope

    actor, owner, editable = _enterprise_scope(request)
    if not editable:
        raise HTTPException(403, "仅本企业主账号可修改默认模型")
    if os.environ.get("XCAGI_AGENT_RUNTIME_CONFIG", "").strip():
        raise HTTPException(403, "模型由部署配置管理")
    conflict = HTTPException(409, "企业设置已变化，请重新读取默认模型")
    if body.expected_owner_id != owner or body.expected_revision != workspace_prefs_revision(
        get_workspace_prefs(owner, strict=True)
    ):
        raise conflict
    if (body.provider is None) != (body.model is None):
        raise HTTPException(422, "请同时选择供应商和模型")
    choice = None
    if body.provider and body.model:
        try:
            with request_model_scope(request):
                key_source = validate_account_model_choice(
                    str(actor.id), (body.provider, body.model)
                )
        except RuntimeSetupError as exc:
            status = 503 if exc.code == "runtime_platform_unavailable" else 422
            raise HTTPException(status, exc.public_message) from None
        choice = {"provider": body.provider, "model": body.model, "key_source": key_source}
        current, current_owner, editable = _enterprise_scope(request)
        if current.id != actor.id or current_owner != owner or not editable:
            raise conflict
    try:
        prefs = patch_workspace_prefs(
            owner,
            {ENTERPRISE_MODEL_KEY: choice},
            expected_revision=body.expected_revision,
            enterprise_actor_id=actor.id,
        )
    except (WorkspacePrefsVersionConflict, WorkspacePrefsScopeConflict):
        raise conflict from None
    return _model_snapshot(owner, True, prefs)


async def _try_grant_market_entitlements(
    session_id: str,
    selected_industry_id: str,
) -> dict[str, Any] | None:
    industry_id = str(selected_industry_id or "").strip()
    if not industry_id:
        return None
    try:
        from app.application.market_account import (
            grant_market_enterprise_entitlements_for_session,
        )

        result = await grant_market_enterprise_entitlements_for_session(session_id, industry_id)
    except RECOVERABLE_ERRORS as exc:
        logger.exception("workspace prefs market entitlement sync failed")
        result = {"success": False, "message": str(exc)}
    if not result.get("success"):
        logger.warning(
            "workspace prefs saved while market entitlement sync failed: industry=%s message=%s",
            industry_id,
            result.get("message"),
        )
    return result


def get_workspace_prefs_endpoint(request: Request) -> dict[str, Any]:
    """Read shared workspace preferences for non-HTTP adapters."""
    try:
        user = resolve_session_user(request)
        if user is None:
            return {"success": True, "data": {}, "owner_id": None, "revision": 0}
        owner_id = resolve_workspace_owner_id(request, user)
        prefs = get_workspace_prefs(owner_id, strict=True) if owner_id else {}
        try:
            identity = workspace_life_identity(user.id)
        except ValueError:
            # Legacy incomplete ownership cannot revoke reads or certify new AI actions.
            logger.warning("workspace life ownership is not yet verified", exc_info=True)
            identity = None
        return {
            "success": True,
            "data": prefs,
            "owner_id": owner_id,
            "revision": workspace_prefs_revision(prefs),
            "life_identity": identity,
            "life_identity_status": "verified_binding" if identity is not None else "unverified",
        }
    except RECOVERABLE_ERRORS as exc:
        logger.exception("get_workspace_prefs_endpoint failed")
        raise HTTPException(503, "当前工作区身份或状态无法核验，请稍后重试") from exc


@router.get("/prefs")
def get_workspace_prefs_http_endpoint(
    request: Request, response: Response, include_self_profile: bool = False
) -> dict[str, Any]:
    """读取当前工作区偏好；按需附上原主体的实时自我档案。"""
    response.headers["Cache-Control"] = "private, no-store"
    snapshot = get_workspace_prefs_endpoint(request)
    if not include_self_profile:
        return snapshot

    from app.application.workspace_self_profile import workspace_self_profile
    from app.fastapi_routes.domains.agent.route_support import request_runtime_context
    from app.infrastructure.auth.agent_mod_scope import AgentModAuthorizationError

    context = request_runtime_context(request)
    try:
        profile = workspace_self_profile(context, expected_identity=snapshot.get("life_identity"))
    except AgentModAuthorizationError as exc:
        raise HTTPException(403, "读取自我档案时账号授权已失效") from exc
    except WorkspacePrefsScopeConflict as exc:
        raise HTTPException(409, "读取自我档案时权威范围已变化，请重试") from exc
    return {**snapshot, "self_profile": profile}


def _patch_local_prefs(body: WorkspacePrefsPatch, request: Request):
    user = get_logged_in_user(request)
    owner_id = resolve_workspace_owner_id(request, user)
    if not owner_id:
        raise HTTPException(status_code=400, detail="无法解析工作区归属，请先完成企业登录")
    if body.expected_owner_id is not None and body.expected_owner_id != owner_id:
        raise HTTPException(
            status_code=409,
            detail={"error_code": "workspace_prefs_owner_changed"},
        )

    partial: dict[str, Any] = body.model_dump(
        exclude_none=True, exclude={"expected_revision", "expected_owner_id"}
    )
    selected_industry_id = str(partial.get("selected_industry_id") or "").strip()
    if selected_industry_id:
        from app.mod_sdk.industry_baseline import industry_choice_error

        if error := industry_choice_error(selected_industry_id, user):
            raise HTTPException(status_code=422, detail=error)
    if body.expected_revision is None:
        prefs = patch_workspace_prefs(owner_id, partial)
    else:
        prefs = patch_workspace_prefs(owner_id, partial, expected_revision=body.expected_revision)
    if selected_industry_id:
        industry_mod_id = str(partial.get("industry_mod_id") or "").strip()
        if body.expected_revision is not None:
            # Keep the CAS write a single preference revision. Legacy callers
            # retain their prior industry-binding behavior during rollout.
            bind_selected_industry_for_user(
                user,
                selected_industry_id,
                industry_mod_id=industry_mod_id,
                owner_id=owner_id,
                persist_workspace_prefs=False,
            )
        else:
            prefs = (
                bind_selected_industry_for_user(
                    user, selected_industry_id, industry_mod_id=industry_mod_id, owner_id=owner_id
                )
                or prefs
            )
    return prefs, owner_id, selected_industry_id, session_id_from_request(request)


async def _run_local_write(body, request, limiter, token):
    try:
        return await run_sync(_patch_local_prefs, body, request)
    finally:
        limiter.release_on_behalf_of(token)


def _forget_local_write(job):
    _PREFS_JOBS.discard(job)
    if not job.cancelled():
        job.exception()  # Observe errors even when the requesting connection has gone away.


@router.patch("/prefs")
async def patch_workspace_prefs_endpoint(body: WorkspacePrefsPatch, request: Request):
    """合并更新工作区偏好（跨设备同步）。"""
    try:
        limiter = _PREFS_WRITES.get(None)
        if limiter is None:
            limiter = CapacityLimiter(1)  # Preserve per-loop write order without blocking it.
            _PREFS_WRITES.set(limiter)
        token = asyncio.current_task()
        await limiter.acquire()
        job = asyncio.create_task(_run_local_write(body, request, limiter, token))
        _PREFS_JOBS.add(job)
        job.add_done_callback(_forget_local_write)
        prefs, owner_id, selected_industry_id, session_id = await asyncio.shield(job)
        market_entitlements = await _try_grant_market_entitlements(
            session_id,
            selected_industry_id,
        )
        return {
            "success": True,
            "data": prefs,
            "owner_id": owner_id,
            "revision": workspace_prefs_revision(prefs),
            "market_entitlements": market_entitlements,
        }
    except HTTPException:
        raise
    except WorkspacePrefsVersionConflict as exc:
        raise HTTPException(
            status_code=409,
            detail={"error_code": "workspace_prefs_version_conflict", "message": str(exc)},
        ) from exc
    except RECOVERABLE_ERRORS as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
