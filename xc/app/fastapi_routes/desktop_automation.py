"""Application profiles and authenticated Agent workflows for the desktop host."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.application import desktop_consent
from app.application.agent_orchestrator.runtime_context import request_runtime_context
from app.application.computer_use import ComputerUseService
from app.desktop_automation.profiles import ProfileStoreUnavailable
from app.fastapi_routes.tools_execute import run_tools_execute_agent
from app.infrastructure.auth.dependencies import get_logged_in_user, require_admin_user

router = APIRouter(
    prefix="/api/desktop/automation",
    tags=["desktop-automation"],
    dependencies=[Depends(get_logged_in_user)],
)


class RunWorkflowBody(BaseModel):
    app_id: str = Field(..., min_length=1, max_length=64)
    workflow: Literal["open_app", "app_status"]
    params: dict[str, Any] = Field(default_factory=dict)
    driver: Literal["", "mac"] = ""


class DesktopConsent(BaseModel):
    action: Literal["prepare", "allow", "stop", "state"]
    signature: str = Field(default="", pattern=r"^[a-f0-9]{0,64}$")


@router.post("/control")
async def desktop_control(body: DesktopConsent, request: Request):
    if not request.client or request.client.host not in {"127.0.0.1", "::1"}:
        raise HTTPException(status_code=403, detail="只能在本机工作台使用电脑控制")
    from app.application.desktop_admin_gate import local_admin_request
    from app.fastapi_routes.workspace_prefs_routes import get_enterprise_intelligence

    actor = request_runtime_context(request).get("_actor_authorization") or {}
    level = 0
    if body.action != "stop":
        if local_admin_request.get():
            level = await desktop_consent.platform_level(request)
        else:
            snapshot = await get_enterprise_intelligence(request, Response())
            level = desktop_consent.effective_level(snapshot, platform=False)
    try:
        if level < 4 and body.action != "stop":
            if desktop_consent._session(actor):
                desktop_consent.consent(actor, "stop")
            if body.action != "state":
                raise PermissionError("本机控制需要 L4 或以上")
        challenge = (
            ""
            if body.action == "state"
            else desktop_consent.consent(actor, body.action, body.signature)
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return {"success": True, "level": level, "challenge": challenge, "active": desktop_consent.allows(actor)}


@router.post("/reception")
async def reception(body: dict[str, str], request: Request, background: BackgroundTasks):
    from app.application.desktop_admin_gate import local_admin_request
    from app.application.douyin_reception import respond

    if not local_admin_request.get() or not request.client or request.client.host != "127.0.0.1":
        raise HTTPException(status_code=403, detail="仅限本机小X")
    try:
        return await respond(request, request_runtime_context(request), body, background)
    except (PermissionError, ValueError) as exc:
        return {"error": str(exc)}


@router.post("/wechat-reception")
async def wechat_reception(body: dict[str, Any], request: Request):
    from app.application.desktop_admin_gate import local_admin_request
    from app.application.wechat_reception import generate_reply

    if not local_admin_request.get() or not request.client or request.client.host != "127.0.0.1":
        raise HTTPException(status_code=403, detail="仅限本机小X")
    return await generate_reply(request, request_runtime_context(request), body)


class LiveQuestion(BaseModel):
    question: str = Field(min_length=1, max_length=120)
    history: list[tuple[str, str]] = Field(default_factory=list, max_length=2)


@router.post("/live-answer")
async def answer_on_stage(body: LiveQuestion, request: Request):
    from app.application.live_answer import live_answer

    if not request.client or request.client.host not in {"127.0.0.1", "::1"}:
        raise HTTPException(status_code=403, detail="仅限本机直播工作台")
    if any(len(q) > 120 or len(a) > 80 for q, a in body.history):
        raise HTTPException(status_code=422, detail="对话超长")
    return await live_answer(request, request_runtime_context(request), body.question, body.history)


class RegisterProfileBody(BaseModel):
    profile: dict[str, Any]


_PROFILE_RESPONSES = {503: {"description": "Application profile store unavailable"}}


def _profiles_unavailable():
    return JSONResponse(
        status_code=503,
        content={
            "success": False,
            "error_code": "desktop_profiles_unavailable",
            "message": "无法读取或保存桌面应用档案",
        },
    )


@router.get("/status", responses=_PROFILE_RESPONSES)
def automation_status():
    service = ComputerUseService()
    try:
        count = len(service.list_profiles())
    except ProfileStoreUnavailable:
        return _profiles_unavailable()
    return {
        "success": True,
        "data": {
            "scope": "application_profiles",
            "profiles": count,
            "drivers": {
                "windows": False,
                "mac": service.profile_driver_available(),
                "mcp_wechat": False,
            },
        },
    }


@router.get("/profiles", responses=_PROFILE_RESPONSES)
def list_profiles():
    try:
        profiles = ComputerUseService().list_profiles()
    except ProfileStoreUnavailable:
        return _profiles_unavailable()
    return {"success": True, "data": {"profiles": profiles}}


@router.get("/profiles/{app_id}", responses=_PROFILE_RESPONSES)
def get_profile(app_id: str):
    try:
        profile = ComputerUseService().get_profile(app_id)
    except ProfileStoreUnavailable:
        return _profiles_unavailable()
    if not profile:
        raise HTTPException(status_code=404, detail="profile not found")
    return {"success": True, "data": profile}


@router.post("/profiles", dependencies=[Depends(require_admin_user)], responses=_PROFILE_RESPONSES)
def register_profile(body: RegisterProfileBody):
    result = ComputerUseService().register_profile(body.profile)
    if result.get("error_code") == "desktop_profiles_unavailable":
        return _profiles_unavailable()
    return {"success": result.get("success", False), "data": result}


@router.post("/workflow/run", responses={202: {"description": "Awaiting approval or completion"}})
def run_workflow(body: RunWorkflowBody, request: Request, response: Response):
    """Open a registered app or read its status. For open_app, send an Idempotency-Key header."""
    receipt, status = run_tools_execute_agent(
        request=request,
        body={
            "tool_id": "desktop_automation",
            "action": body.workflow,
            "params": {"app_id": body.app_id},
        },
        route_path="/api/desktop/automation/workflow/run",
    )
    response.status_code = status
    data = receipt.get("result", {"success": False, "error": receipt.get("message")})
    return {**receipt, "data": data}
