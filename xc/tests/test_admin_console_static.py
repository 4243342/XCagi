from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.fastapi_app import static_mounts


def test_admin_console_static_serves_history_fallback(monkeypatch, tmp_path: Path) -> None:
    dist = tmp_path / "templates" / "admin-vue-dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text(
        '<!doctype html><title>XCMAX 服务器后台</title><div id="app"></div>',
        encoding="utf-8",
    )
    (dist / "assets" / "app.js").write_text("console.log('admin')", encoding="utf-8")
    monkeypatch.setattr(static_mounts, "get_base_dir", lambda: str(tmp_path))

    app = FastAPI()
    static_mounts.mount_admin_console_static(app)
    client = TestClient(app)

    login = client.get("/admin/login")
    asset = client.get("/admin/assets/app.js")

    assert login.status_code == 200
    assert "XCMAX 服务器后台" in login.text
    assert asset.status_code == 200
    assert "console.log('admin')" in asset.text


def test_desktop_without_admin_dist_skips_without_missing_warning(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("app.utils.deployment.is_desktop_mode", lambda: True)
    monkeypatch.setattr("app.application.desktop_consent._host_key", lambda: b"x" * 64)
    monkeypatch.setattr(static_mounts, "get_base_dir", lambda: str(tmp_path))
    missing = []
    monkeypatch.setattr(
        static_mounts, "_note_missing_dist", lambda *args, **kwargs: missing.append(args)
    )

    static_mounts.mount_admin_console_static(FastAPI())

    assert missing == []


def test_admin_entry_is_not_cached_across_releases(monkeypatch, tmp_path: Path) -> None:
    dist = tmp_path / "templates" / "admin-vue-dist"
    assets = dist / "assets" / "js"
    assets.mkdir(parents=True)
    index = dist / "index.html"
    index.write_text('<script type="module" src="/admin/assets/js/index-old.js"></script>', encoding="utf-8")
    (assets / "index-old.js").write_text("export default 1", encoding="utf-8")
    monkeypatch.setattr(static_mounts, "get_base_dir", lambda: str(tmp_path))
    app = FastAPI()
    static_mounts.mount_admin_console_static(app)
    client = TestClient(app)
    routes = (
        "/admin", "/admin/", "/admin/index.html", "/admin/login",
        "/admin/employee-workbench", "/admin/workflow-employee-space",
        "/admin/duty-roster-graph?view=department",
    )
    for path in routes:
        response = client.get(path)
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        assert "index-old.js" in response.text

    # Reproduce a static entry swap without creating another application.
    (assets / "index-old.js").unlink()
    (assets / "index-new.js").write_text("export default 2", encoding="utf-8")
    index.write_text('<script type="module" src="/admin/assets/js/index-new.js"></script>', encoding="utf-8")
    for path in routes:
        response = client.get(path)
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        assert "index-new.js" in response.text
    assert client.get("/admin/assets/js/index-old.js").status_code == 404
    asset = client.get("/admin/assets/js/index-new.js")
    assert asset.status_code == 200
    assert asset.text == "export default 2"
    assert asset.headers.get("cache-control") != "no-store"

    index.unlink()
    missing = client.get("/admin/employee-workbench")
    assert missing.status_code == 404
    assert missing.headers["cache-control"] == "no-store"


def test_admin_chunks_do_not_resolve_business_scope(monkeypatch, tmp_path: Path) -> None:
    from types import SimpleNamespace

    from app.middleware import industry_context

    assets = tmp_path / "templates/admin-vue-dist/assets"
    assets.mkdir(parents=True)
    (assets / "view-a1.js").write_text("export default 1")
    monkeypatch.setattr(static_mounts, "get_base_dir", lambda: str(tmp_path))
    lookups = []

    def resolve(request):
        lookups.append(request.url.path)
        return SimpleNamespace(id=1, tenant_id=7, tier="admin")

    monkeypatch.setattr(industry_context, "get_current_user", resolve)
    app = FastAPI()
    app.add_middleware(industry_context.IndustryContextMiddleware)
    static_mounts.mount_admin_console_static(app)
    client = TestClient(app)
    js = client.get("/admin/assets/view-a1.js")
    assert js.status_code == 200
    assert lookups == []
    stale = {"Cookie": "xcagi_tutorial_run=stale"}
    assert client.get("/admin/assets/view-a1.js", headers=stale).status_code == 200
    css = client.get("/admin/assets/missing.css", headers=stale)
    assert css.status_code == 404
    assert lookups == []
    client.get("/api/agent/health")
    client.get("/admin/assets-other/view-a1.js")
    client.post("/admin/assets/view-a1.js")
    unmounted = FastAPI()
    unmounted.add_middleware(industry_context.IndustryContextMiddleware)
    TestClient(unmounted).get("/admin/assets/unmounted.js")
    assert lookups == [
        "/api/agent/health",
        "/admin/assets-other/view-a1.js",
        "/admin/assets/view-a1.js",
        "/admin/assets/unmounted.js",
    ]


def test_admin_shell_and_lazy_assets_survive_exhausted_request_pool(
    monkeypatch, tmp_path: Path
) -> None:
    import asyncio

    import anyio
    import httpx

    dist = tmp_path / "templates/admin-vue-dist"
    assets = dist / "assets"
    (assets / "js").mkdir(parents=True)
    (dist / "index.html").write_text("<title>admin</title>")
    views = [
        "EmployeeWorkbenchView",
        "EmployeeWorkspaceView",
        "DutyRosterGraphView",
        "AIEcosystemView",
    ]
    for name in views:
        (assets / f"js/{name}-abc.js").write_text(f"export default '{name}'")
    (assets / "view-a.css").write_text(".view {}")
    monkeypatch.setattr(static_mounts, "get_base_dir", lambda: str(tmp_path))
    app = FastAPI()
    static_mounts.mount_admin_console_static(app)

    async def verify() -> None:
        pool = anyio.to_thread.current_default_thread_limiter()
        original = pool.total_tokens
        pool.total_tokens = 1
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                async with pool:
                    with anyio.fail_after(2):
                        responses = await asyncio.gather(
                            client.get("/admin/"),
                            client.get("/admin/employee-workbench"),
                            client.get("/admin/assets/view-a.css"),
                            *(client.get(f"/admin/assets/js/{name}-abc.js") for name in views),
                        )
                        assert all(response.status_code == 200 for response in responses)
                        assert responses[0].headers["cache-control"] == "no-store"
                        assert responses[1].text == responses[0].text == "<title>admin</title>"
                        assert responses[2].text == ".view {}"
                        assert [res.text for res in responses[3:]] == [
                            f"export default '{name}'" for name in views
                        ]
                        path = "/admin/assets/view-a.css"
                        etag = responses[2].headers["etag"]
                        assert (
                            await client.get(path, headers={"If-None-Match": etag})
                        ).status_code == 304
                        assert (await client.head(path)).headers["content-length"] == "8"
                        assert (await client.get("/admin/assets/missing.js")).status_code == 404
                part = await client.get(path, headers={"Range": "bytes=0-2"})
                assert part.status_code == 206 and part.content == b".vi"
        finally:
            pool.total_tokens = original

    asyncio.run(verify())


def test_slow_session_read_does_not_block_concurrent_admin_chunks(
    monkeypatch, tmp_path: Path
) -> None:
    import asyncio
    import threading
    from types import SimpleNamespace

    import anyio
    import httpx
    from fastapi import Request

    from app.infrastructure.request_context import get_current_request
    from app.middleware import industry_context

    assets = tmp_path / "templates/admin-vue-dist/assets"
    assets.mkdir(parents=True)
    (assets / "view-a1.js").write_text("export default 1")
    (assets / "view-a1.css").write_text(".view {}")
    monkeypatch.setattr(static_mounts, "get_base_dir", lambda: str(tmp_path))
    app = FastAPI()
    app.add_middleware(industry_context.IndustryContextMiddleware)
    static_mounts.mount_admin_console_static(app)

    @app.get("/api/test-scope")
    async def read_scope(request: Request):
        assert get_current_request().scope is request.scope
        return {"industry": request.state.industry_id, "tenant": request.state.tenant_id}

    async def verify() -> None:
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        release = threading.Event()
        expired = threading.Event()

        def resolve(request):
            assert get_current_request() is request
            loop.call_soon_threadsafe(entered.set)
            if not release.wait(timeout=2):
                expired.set()
            return SimpleNamespace(id=1, tenant_id=7, tier="admin")

        monkeypatch.setattr(industry_context, "get_current_user", resolve)
        pool = anyio.to_thread.current_default_thread_limiter()
        original = pool.total_tokens
        pool.total_tokens = 1
        try:
            async with (
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as client,
                pool,
            ):
                request = asyncio.create_task(client.get("/api/test-scope"))
                try:
                    await asyncio.wait_for(entered.wait(), timeout=1)
                    js, css = await asyncio.gather(
                        client.get("/admin/assets/view-a1.js"),
                        client.get("/admin/assets/view-a1.css"),
                    )
                    assert js.text == "export default 1" and css.text == ".view {}"
                    assert not expired.is_set() and not request.done()
                finally:
                    release.set()
                response = await request
                assert response.json() == {"industry": "管理端", "tenant": 7}
                assert get_current_request() is None
        finally:
            pool.total_tokens = original

    asyncio.run(verify())
