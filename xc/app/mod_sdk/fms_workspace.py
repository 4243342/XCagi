"""Host contract for the FMS Mod's tenant-scoped reads and approved writes."""

from contextlib import contextmanager
from typing import Any

from fastapi import HTTPException, Request
from starlette.datastructures import MutableHeaders

from app.application.facades.session_facade import get_auth_service
from app.application.finance_app_service import FinanceAppService
from app.db.tenant_filter import tenant_filter_installed
from app.fastapi_routes.tools_execute import run_tools_execute_agent
from app.infrastructure.auth.dependencies import get_logged_in_user
from app.infrastructure.tenant_scope import owned_tenant_scope
from app.mod_sdk.owner_workspace import module_read_permissions
from app.mod_sdk.runtime_frontend import authorized_install

FMS_WORKSPACE_API_VERSION = 1
MOD_ID = "xcagi-fms"
READ = "tool.finance.ledger_query"
CREATE = "tool.finance.create_transaction"


@contextmanager
def finance_workspace(request: Request, *, write: bool = False):
    user = get_logged_in_user(request)
    _, manifest, _ = authorized_install(request, MOD_ID)
    if MOD_ID not in manifest.get("required_entitlement_mod_ids", []):
        raise HTTPException(409, "财务模块缺少必需的权益声明")
    tenant = getattr(user, "tenant_id", None)
    if type(tenant) is not int or tenant <= 0:
        raise HTTPException(403, "财务工作台需要已绑定企业的账号")
    if getattr(request.state, "tutorial_active", False) is True:
        tenant = getattr(request.state, "tenant_id", None)
        if type(tenant) is not int or tenant <= 0:
            raise HTTPException(403, "无法确认演练数据范围")
    codes = module_read_permissions(request, user, set(get_auth_service().get_user_permissions(user)), MOD_ID)
    if READ not in codes or (write and CREATE not in codes):
        raise HTTPException(403, "当前账号缺少所需的财务权限")
    if not tenant_filter_installed():
        raise HTTPException(503, "企业数据隔离尚未就绪")
    with owned_tenant_scope(tenant):
        yield FinanceAppService(), CREATE in codes


def submit_voucher(request: Request, request_id: str, params: dict[str, Any]):
    # Bind the server-owned Mod id into the same actor proof used on approval
    # and resume, even for clients with no active-Mod header or a stale one.
    scope = {**request.scope, "headers": list(request.scope["headers"])}
    MutableHeaders(scope=scope)["X-XCAGI-Active-Mod-Id"] = MOD_ID
    with finance_workspace(request, write=True):
        return run_tools_execute_agent(
            request=Request(scope),
            body={
                "tool_id": "finance",
                "action": "create_transaction",
                "request_id": request_id,
                "params": params,
            },
            route_path=f"/api/mod/{MOD_ID}/transactions",
        )
