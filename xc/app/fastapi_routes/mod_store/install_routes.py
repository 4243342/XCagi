"""Local upload and catalog or customer-seed installation."""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile

from app.application.mod_store.schemas import ModStoreInstallResult

from .commands import LocalCommands
from .packages import PackageInstaller


class InstallRoutes:
    """Local upload and catalog or customer-seed installation."""

    def __init__(
        self,
        *,
        packages: Callable[[], PackageInstaller],
        commands: Callable[[], LocalCommands],
    ) -> None:
        router = self.router = APIRouter()

        @router.post("/upload", response_model=ModStoreInstallResult)
        async def mod_store_upload(
            request: Request,
            file: UploadFile = File(..., description="Mod 包文件 (.xcmod、.xcemp 或 .zip)"),
            activate: Annotated[bool | None, Query(description="安装后是否立即激活")] = None,
            form_activate: Annotated[bool | None, Form(alias="activate")] = None,
        ) -> ModStoreInstallResult:
            """上传 Mod 包到本机并自动安装。

            进化状态闭环（2026-07-20）：
              - 接受 multipart/form-data 文件上传（最大 100MB）
              - 校验文件扩展名（.xcmod / .xcemp / .zip）
              - 落地到临时文件后调用 ``mod_manager.install_mod_package``
              - 返回安装结果（含 manifest 元数据）
            """
            from app.application.tenant_workspace_prefs import (
                resolve_workspace_owner_id,
            )
            from app.infrastructure.auth.dependencies import (
                get_logged_in_user,
                session_id_from_request,
            )

            def resolve_owner_scope() -> str:
                if not session_id_from_request(request):
                    return ""
                user = get_logged_in_user(request)
                owner = resolve_workspace_owner_id(request, user)
                if not owner:
                    raise HTTPException(status_code=403, detail="无法确认工作区归属")
                return owner

            try:
                owner_scope = resolve_owner_scope()
                if (
                    activate is not None
                    and form_activate is not None
                    and activate != form_activate
                ):
                    raise HTTPException(status_code=422, detail="activate 参数冲突")
            except HTTPException:
                await file.close()
                raise
            resolved_activate = activate if activate is not None else form_activate
            return await packages().upload(
                file,
                True if resolved_activate is None else resolved_activate,
                owner_scope=owner_scope,
                owner_scope_check=resolve_owner_scope,
            )

        self.mod_store_upload = mod_store_upload

        @router.post("/install", response_model=ModStoreInstallResult)
        async def mod_store_install(request: Request) -> ModStoreInstallResult:
            return await commands().install(request)

        self.mod_store_install = mod_store_install

        @router.post("/install-industry-seed", response_model=ModStoreInstallResult)
        async def mod_store_install_industry_seed(request: Request) -> ModStoreInstallResult:
            """L2：从 industry-seeds 池安装所选行业中性 Mod；池缺失时 Catalog 兜底。"""
            return await commands().install_industry_seed(request)

        self.mod_store_install_industry_seed = mod_store_install_industry_seed

        @router.post("/install-customer-delivery-seed", response_model=ModStoreInstallResult)
        async def mod_store_install_customer_delivery_seed(
            request: Request,
        ) -> ModStoreInstallResult:
            """账号定制交付：从服务器下载客户种子包并导入本地业务数据。"""
            return await commands().install_customer_delivery_seed(request)

        self.mod_store_install_customer_delivery_seed = mod_store_install_customer_delivery_seed
