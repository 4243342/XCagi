"""Vue 产物静态目录挂载。"""

from __future__ import annotations

import errno
import logging
import os
import stat

import anyio
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import Headers
from starlette.types import Receive, Scope, Send

from app.fastapi_app.dashboard_assets import DASHBOARD_FILES, dashboard_root
from app.utils.operational_errors import RECOVERABLE_ERRORS
from app.utils.path_io.path_utils import get_base_dir

logger = logging.getLogger(__name__)


class _DashboardStaticFiles(StaticFiles):
    def lookup_path(self, path: str) -> tuple[str, os.stat_result | None]:
        if path not in DASHBOARD_FILES:
            return "", None
        candidate = os.path.join(str(self.directory), path)
        # StaticFiles confines symlinks to its root. Here the root also contains
        # private files, so even a symlink *within* that root must be rejected.
        if os.path.realpath(candidate) != candidate:
            return "", None
        return super().lookup_path(path)


def _note_missing_dist(message: str, directory: str) -> None:
    """开发服由 Vite 提供页面，缺生产 dist 时不记警告。"""
    dev = (os.environ.get("XCAGI_DEV_SERVER") or "").strip().lower() in {"1", "true", "yes", "on"}
    (logger.info if dev else logger.warning)(message, directory)


def resolve_xcmax_dashboard_dir() -> str | None:
    """Resolve the independently published dashboard artifact directory."""
    root = dashboard_root()
    entry = root / "XCAGI-Full-Pipeline.html"
    return str(root) if entry.is_file() and entry.resolve() == entry else None


def mount_xcmax_dashboard_static(app: FastAPI) -> None:
    """挂载 /xcmax-dashboard -> 发布的全景 HTML/JS/CSS（AutomationPolicy iframe）。"""
    try:
        from app.utils.deployment import is_desktop_mode

        if is_desktop_mode():
            logger.info("桌面模式跳过 /xcmax-dashboard 挂载（运维面仅网页）")
            return
    except RECOVERABLE_ERRORS as exc:
        logger.debug("desktop mode probe for xcmax dashboard skipped: %s", exc)
    directory = resolve_xcmax_dashboard_dir()
    if not directory:
        logger.warning(
            "xcmax-dashboard 目录未找到，跳过挂载（请配置 XCAGI_DASHBOARD_ASSETS_ROOT 或安装全景发布工件）"
        )
        return
    try:
        dashboard = _DashboardStaticFiles(directory=os.path.realpath(directory))

        def xcmax_dashboard_pytest_coverage_compat():
            for rel in (
                ".cache/xcmax/xcmax-pytest-coverage.json",
                "xcmax-pytest-coverage.json",
                "xc/metrics/coverage-dual-summary.json",
            ):
                path, info = dashboard.lookup_path(rel)
                if info is not None and os.path.isfile(path):
                    return FileResponse(path, media_type="application/json")
            return JSONResponse(
                {
                    "success": False,
                    "error_code": "coverage_json_missing",
                    "message": "xcmax pytest coverage json not found",
                },
                status_code=404,
            )

        for coverage_path in (
            "/xcmax-dashboard/.cache/xcmax/xcmax-pytest-coverage.json",
            "/xcmax-dashboard/xcmax-pytest-coverage.json",
        ):
            app.add_api_route(
                coverage_path,
                xcmax_dashboard_pytest_coverage_compat,
                methods=["GET"],
                include_in_schema=False,
            )

        app.mount(
            "/xcmax-dashboard",
            dashboard,
            name="xcmax_dashboard",
        )
        logger.info("Mounted xcmax-dashboard: /xcmax-dashboard -> %s", directory)
    except RECOVERABLE_ERRORS as e:
        logger.warning("挂载 /xcmax-dashboard 失败: %s", e)


# Starlette normally uses the same AnyIO limiter for static file stats, reads
# and synchronous API handlers. Keep small console builds readable even when
# a burst of blocked business requests occupies every default thread token.
def _admin_file_body(response: Response, scope: Scope) -> Response:
    if not isinstance(response, FileResponse) or "range" in Headers(scope=scope):
        return response
    if scope["method"] == "HEAD":
        return Response(headers=response.headers)
    # Large files and partial reads keep Starlette's streaming implementation.
    limit = 8 * 1024 * 1024
    if response.stat_result is None or response.stat_result.st_size > limit:
        return response
    with open(response.path, "rb") as stream:
        data = stream.read(response.stat_result.st_size + 1)
    if len(data) != response.stat_result.st_size:
        # A deployment replaced the file between lookup and open.
        return FileResponse(response.path, headers={"Cache-Control": "no-store"})
    return Response(data, headers=response.headers)


class _AdminAssets(StaticFiles):
    def __init__(self, directory: str, limiter: anyio.CapacityLimiter) -> None:
        super().__init__(directory=directory)
        self._limiter = limiter

    def _bundle(self, path: str, scope: Scope) -> Response:
        try:
            full_path, info = self.lookup_path(path)
            if not info or not stat.S_ISREG(info.st_mode):
                raise HTTPException(status_code=404)
            # Use Starlette's own conditional request, MIME and ETag handling.
            return _admin_file_body(self.file_response(full_path, info, scope), scope)
        except PermissionError as exc:
            raise HTTPException(status_code=401) from exc
        except (FileNotFoundError, NotADirectoryError, ValueError) as exc:
            raise HTTPException(status_code=404) from exc
        except OSError as exc:
            if exc.errno == errno.ENAMETOOLONG:
                raise HTTPException(status_code=404) from exc
            raise

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = self.get_path(scope)
        if scope.get("method") in {"GET", "HEAD"} and path.endswith((".js", ".css")):
            response = await anyio.to_thread.run_sync(
                self._bundle, path, scope, limiter=self._limiter
            )
            await response(scope, receive, send)
            return
        await super().__call__(scope, receive, send)


def mount_admin_console_static(app: FastAPI) -> None:
    from app.application.desktop_consent import _host_key
    from app.utils.deployment import is_desktop_mode

    if is_desktop_mode() and len(_host_key()) != 64:
        return

    admin_dist = os.path.join(get_base_dir(), "templates", "admin-vue-dist")
    if not os.path.isdir(admin_dist):
        if is_desktop_mode():
            # 桌面包不构建 admin-console（管理端仅网页 SSOT），无需每次启动告警缺目录。
            logger.info("桌面模式未内置 Admin console dist，跳过 /admin 挂载: %s", admin_dist)
        else:
            _note_missing_dist("Admin console dist 目录不存在，跳过 /admin 挂载: %s", admin_dist)
        return

    files = anyio.CapacityLimiter(4)
    for sub in (
        "assets",
        "data-sources",
        "font-awesome",
        "sounds",
        "startup",
        "static",
        "workflow",
        "yuangong",
    ):
        directory = os.path.join(admin_dist, sub)
        if not os.path.isdir(directory):
            continue
        mount_path = f"/admin/{sub}"
        try:
            static = (
                _AdminAssets(directory, files)
                if sub == "assets"
                else StaticFiles(directory=directory)
            )
            app.mount(mount_path, static, name=f"admin-console-{sub}")
            if sub == "assets":
                app.state.admin_console_assets_mounted = True
            logger.info("Mounted admin console static: %s -> %s", mount_path, directory)
        except RECOVERABLE_ERRORS as e:
            logger.warning("挂载 %s 失败: %s", mount_path, e)

    def _entry(scope: Scope, fallback: str) -> Response:
        root = os.path.abspath(admin_dist)
        index = os.path.join(root, "index.html")
        candidate = os.path.abspath(os.path.join(root, fallback))
        if candidate != index and candidate.startswith(root + os.sep) and os.path.isfile(candidate):
            return FileResponse(candidate)
        # Explicit index URLs and SPA history URLs share the no-store policy.
        try:
            info = os.stat(index)
            if stat.S_ISREG(info.st_mode):
                response = FileResponse(
                    index,
                    media_type="text/html",
                    headers={"Cache-Control": "no-store"},
                    stat_result=info,
                )
                return _admin_file_body(response, scope)
        except FileNotFoundError:
            pass
        return JSONResponse(
            {"success": False, "message": "管理端构建产物缺少 index.html"},
            status_code=404,
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/admin", include_in_schema=False)
    @app.get("/admin/", include_in_schema=False)
    async def admin_console_index(request: Request) -> Response:
        return await anyio.to_thread.run_sync(_entry, request.scope, "", limiter=files)

    @app.get("/admin/{fallback:path}", include_in_schema=False)
    async def admin_console_history_fallback(request: Request, fallback: str) -> Response:
        return await anyio.to_thread.run_sync(_entry, request.scope, fallback, limiter=files)


def mount_vue_dist_public_static(app: FastAPI) -> None:
    """挂载与 Vite ``public/`` 对齐的根路径静态目录（须在 SPA fallback 之前）。"""
    vue_dist = os.path.join(get_base_dir(), "templates", "vue-dist")
    if not os.path.isdir(vue_dist):
        _note_missing_dist("Vue dist 目录不存在，跳过 public 静态挂载: %s", vue_dist)
        return
    for sub in ("font-awesome", "startup", "yuangong", "workflow", "platform"):
        directory = os.path.join(vue_dist, sub)
        if not os.path.isdir(directory):
            continue
        mount_path = f"/{sub}"
        try:
            app.mount(mount_path, StaticFiles(directory=directory), name=f"vue-dist-{sub}")
            logger.info("Mounted Vue static: %s -> %s", mount_path, directory)
        except RECOVERABLE_ERRORS as e:
            logger.warning("挂载 %s 失败: %s", mount_path, e)


def mount_vue_dist_assets_dir(app: FastAPI) -> None:
    """挂载 Vite 产物 ``vue-dist/assets`` 到 ``/assets``（须在 SPA fallback 之前）。"""
    vue_dist = os.path.join(get_base_dir(), "templates", "vue-dist")
    assets_dir = os.path.join(vue_dist, "assets")
    if not os.path.isdir(assets_dir):
        _note_missing_dist("Vue dist assets 目录不存在，跳过 /assets 挂载: %s", assets_dir)
        return
    try:
        app.mount("/assets", StaticFiles(directory=assets_dir), name="vue_dist_assets")
        logger.info("Mounted Vue dist assets: /assets -> %s", assets_dir)
    except RECOVERABLE_ERRORS as e:
        logger.warning("挂载 /assets 失败: %s", e)
