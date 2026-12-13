"""Isolated native signed Mod + real Chromium; no production or fabricated API response."""

import hashlib
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import threading
import time
from contextlib import closing
from pathlib import Path

import pytest
import uvicorn
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse

from app.db.models.tenant import Tenant
from app.db.models.user import Session as LoginSession
from app.enterprise.mod_entitlements import request_entitlement_scope, set_session_entitlements
from app.fastapi_routes.mods_routes import get_mods_router
from app.infrastructure.mods import mod_manager
from app.infrastructure.mods.install_receipts import read_verified_install
from app.infrastructure.mods.mod_auth import ModContextMiddleware
from app.infrastructure.mods.package import ModPackage
from app.infrastructure.mods.registry import ModRegistry
from tests.fixtures.backend_ci_isolation import trusted_actor as trusted_actor
from tests.fixtures.browser_runtime import browser_executable as browser_executable
from tests.fixtures.browser_runtime import playwright_runtime as playwright_runtime

FHD = Path(__file__).resolve().parents[1]
EVIDENCE = Path(os.environ.get("XCAGI_MOD_CANDIDATE_EVIDENCE_DIR", ""))
MOD = "xcagi-data-key-audit"


pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(
        os.environ.get("XCAGI_MOD_CANDIDATE_BROWSER") != "1",
        reason="Set XCAGI_MOD_CANDIDATE_BROWSER=1 for original signed UI acceptance",
    ),
]
FRONT = FHD / "frontend"


def test_signed_candidate_in_chromium(tmp_path, monkeypatch, trusted_actor, browser_executable):
    assert os.environ.get("XCAGI_MOD_CANDIDATE_EVIDENCE_DIR"), (
        "Set an isolated browser evidence directory"
    )
    from playwright.sync_api import sync_playwright

    EVIDENCE.mkdir(parents=True, exist_ok=True)
    mods = tmp_path / "mods"
    mods.mkdir()
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path / "data"))
    manager = mod_manager.ModManager(str(mods))
    monkeypatch.setattr(mod_manager, "get_mod_manager", lambda: manager)
    monkeypatch.setattr(ModRegistry, "_instance", ModRegistry())
    key = Ed25519PrivateKey.generate()
    pem = tmp_path / "signing-key.pem"
    pem.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    pem.chmod(0o600)
    monkeypatch.setattr(
        "app.infrastructure.mods.trusted_keys.load_trusted_public_keys", lambda: [key.public_key()]
    )
    owner = trusted_actor(tenant_id=71, mod_id=MOD)
    with owner.factory.begin() as db:
        row = db.get(LoginSession, owner.session_row_id)
        row.market_user_id = 73
        row.entitled_mod_ids_json = json.dumps([MOD])
    host = FastAPI()
    host.include_router(get_mods_router())
    posts = []

    @host.middleware("http")
    async def count_posts(request: Request, call_next):
        if request.method == "POST" and request.url.path == f"/api/mod/{MOD}/audit":
            posts.append(True)
        return await call_next(request)

    source = tmp_path / "source" / MOD
    shutil.copytree(FHD / "mods/tools" / MOD, source)
    subprocess.run(
        ["node", str(FHD / "scripts/dev/build-runtime-mod-frontend.mjs"), str(source)],
        check=True,
        capture_output=True,
    )
    with request_entitlement_scope():
        set_session_entitlements(
            market_user_id=73, market_username="isolated-audit-test", entitled_client_mod_ids={MOD}
        )
        package = ModPackage(str(source)).create_package(
            str(tmp_path / "packages"), include_signature=True, private_key=str(pem)
        )
        ok, detail, _ = manager.install_mod_package(package, owner_scope="tenant:71")
        assert ok, detail
        assert mod_manager._register_single_mod_http_routes(host, manager, MOD)
    install = read_verified_install(MOD, mods_root=str(mods))
    assert (
        install["package_version"] == json.loads((source / "manifest.json").read_text())["version"]
    )

    @host.get("/", response_class=HTMLResponse)
    def page():
        return """<!doctype html><html lang="zh"><meta charset="utf-8"><title>业务数据主键审计</title><main id="app"></main><script type="module">
        const response=await fetch('/api/mods/runtime/xcagi-data-key-audit');
        if(!response.ok) throw Error('runtime:'+response.status+':'+await response.text());
        const metadata=(await response.json()).data;
        const {mount}=await import(metadata.entry_url);
        const controller=new AbortController();
        mount(document.querySelector('#app'),{signal:controller.signal,request:(path,init)=>fetch('/api/mod/xcagi-data-key-audit'+path,init)});
        </script></html>"""

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(host, host="127.0.0.1", port=port, log_level="error", access_log=False)
    )
    thread = threading.Thread(target=lambda: server.run(sockets=[sock]), daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    assert server.started
    errors = []
    receipt = {}
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(
                executable_path=browser_executable, headless=True, chromium_sandbox=True
            )
            context = browser.new_context(
                extra_http_headers=owner.headers, viewport={"width": 1280, "height": 900}
            )
            page = context.new_page()
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(f"http://127.0.0.1:{port}/")
            try:
                page.get_by_role("heading", name="业务数据主键审计").wait_for(timeout=20000)
            except Exception:
                raise AssertionError(errors) from None
            csv = page.get_by_role("textbox", name="CSV 文本", exact=True)
            keys = page.get_by_role("textbox", name="主键列，每行一个", exact=True)
            assert csv.get_attribute("maxlength") is None
            csv.fill("id,site\n001,A\n001,A\n,B")
            keys.fill("id\nsite")
            page.get_by_role("button", name="开始审计").click()
            page.get_by_role("status").filter(has_text="存在异常，待复核").wait_for()
            assert "重复主键组：1、2" in page.locator("pre").inner_text() and len(posts) == 1
            page.get_by_role("button", name="清空数据").click()
            raw = (
                "id,note\n"
                + "".join(f"{i:04}," + ("x" * 994) + "\n" for i in range(199))
                + "0999,"
                + ("x" * 986)
                + "\n"
                + "0000,last\n"
            )
            assert len(raw) > 200000
            csv.focus()
            page.keyboard.insert_text(raw)
            keys.fill("id")
            page.get_by_role("button", name="开始审计").click()
            page.get_by_role("status").filter(has_text="200000").wait_for()
            assert (
                csv.input_value() == raw
                and len(posts) == 1
                and not page.locator("pre").inner_text()
            )
            page.screenshot(
                path=str(EVIDENCE / "data-key-audit-native-overlimit.png"), full_page=True
            )
            page.get_by_role("button", name="清空数据").click()
            original = "\ufeffid,site\r\n001,A\r\n001,A\r\n,B\r\n"
            file = tmp_path / "original.csv"
            file.write_bytes(original.encode())
            page.get_by_label("选择 CSV 文件").set_input_files(str(file))
            keys.fill("id\nsite")
            page.get_by_role("button", name="开始审计").click()
            page.get_by_role("status").filter(has_text="存在异常，待复核").wait_for()
            digest = hashlib.sha256(original.encode()).hexdigest()
            audit_digest = hashlib.sha256(
                json.dumps(
                    [original, ["id", "site"]], ensure_ascii=False, separators=(",", ":")
                ).encode()
            ).hexdigest()
            assert audit_digest in page.locator("pre").inner_text()
            assert len(posts) == 2 and not errors, errors
            page.screenshot(
                path=str(EVIDENCE / "data-key-audit-native-file-readback.png"), full_page=True
            )
            receipt = {
                "package_version": install["package_version"],
                "source_sha": subprocess.check_output(
                    ["git", "rev-parse", "HEAD"], cwd=FHD, text=True
                ).strip(),
                "real_native_signed_install": True,
                "signature_uses_isolated_test_key": True,
                "original_scoped_host_session": True,
                "fixture_entitlement_only": True,
                "production_requests": False,
                "full_desktop_or_market_acceptance": False,
                "browser": browser.version,
                "chromium_sandbox": True,
                "small_real_backend_duplicate_receipt": True,
                "native_insert_text_preserved_oversize": len(raw),
                "oversize_backend_calls": 0,
                "original_bom_crlf_sha256_verified": True,
                "original_file_sha256": digest,
                "audit_input_and_key_sha256": audit_digest,
                "page_errors": errors,
            }
            context.close()
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        sock.close()
        pem.unlink(missing_ok=True)
    assert not thread.is_alive()
    (EVIDENCE / "data-key-audit-native-browser-acceptance.json").write_text(
        json.dumps(receipt, indent=2) + "\n"
    )


def _check_fractional_history(page, tmp_path, prefix):
    # Simulate an upgrade. Two old half-unit receipts leave whole totals.
    (path,) = tmp_path.rglob("handovers.db")
    with closing(sqlite3.connect(path)) as db, db:
        db.executemany(
            "INSERT INTO receipt(dispatch,code,evidence,accepted,rejected,reason) VALUES(?,?,?,?,?,?)",
            [("BATCH1", code, f"OLD-{code}", 500, 500, "原单差异") for code in ("H1", "H2")],
        )
        original = db.execute("SELECT * FROM receipt ORDER BY rowid").fetchall()
    page.reload()
    page.get_by_role("button", name="BATCH1", exact=False).click()
    detail = page.locator("article")
    detail.get_by_role("alert").filter(has_text="2 笔历史回执").wait_for(timeout=5000)
    assert "验收 5，差异 2，待确认 3" in detail.inner_text()
    assert detail.get_by_role("button", name="确认回执").count() == 0
    for code in ("H1", "H2"):
        entry = detail.locator("li").filter(has_text=f"OLD-{code}")
        assert "数量待核对" in entry.inner_text()
        assert "验收 0.5，差异 0.5" in entry.inner_text()
        assert entry.get_by_role("button", name="登记差异处置").is_visible()
    # Keep supplemental views separate from the eight required root screenshots.
    review = EVIDENCE / "quantity-review"
    review.mkdir(exist_ok=True)
    page.screenshot(path=str(review / f"{prefix}-history-review.png"), full_page=True)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT * FROM receipt ORDER BY rowid").fetchall() == original


@pytest.mark.parametrize("MOD", ["coating-industry", "accessories-packaging-industry"])
def test_original_industry_view_and_signed_backend(
    tmp_path, monkeypatch, trusted_actor, browser_executable, MOD
):
    assert os.environ.get("XCAGI_MOD_CANDIDATE_EVIDENCE_DIR"), (
        "Set an isolated browser evidence directory"
    )
    from playwright.sync_api import sync_playwright

    EVIDENCE.mkdir(parents=True, exist_ok=True)
    coating = MOD == "coating-industry"
    count_unit, second_unit = ("桶", "千克") if coating else ("件", "箱")
    prefix = "coating" if coating else "accessories-packaging"
    mods = tmp_path / "mods"
    mods.mkdir()
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("XCAGI_DATA_DIR", str(tmp_path / "data"))
    manager = mod_manager.ModManager(str(mods))
    monkeypatch.setattr(mod_manager, "get_mod_manager", lambda: manager)
    monkeypatch.setattr(ModRegistry, "_instance", ModRegistry())
    key = Ed25519PrivateKey.generate()
    pem = tmp_path / "signing-key.pem"
    pem.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    pem.chmod(0o600)
    monkeypatch.setattr(
        "app.infrastructure.mods.trusted_keys.load_trusted_public_keys", lambda: [key.public_key()]
    )
    owner = trusted_actor(tenant_id=71, mod_id=MOD)
    with owner.factory.begin() as db:
        db.add(Tenant(id=71, code="coating-browser-fixture", owner_user_id=owner.user_id))
        row = db.get(LoginSession, owner.session_row_id)
        row.market_user_id = 73
        row.entitled_mod_ids_json = json.dumps([MOD])
    host = FastAPI()
    host.add_middleware(ModContextMiddleware)
    host.include_router(get_mods_router())
    with request_entitlement_scope():
        set_session_entitlements(
            market_user_id=73,
            market_username="isolated-coating-test",
            entitled_client_mod_ids={MOD},
        )
        package = ModPackage(str(FHD / "mods/industry" / MOD)).create_package(
            str(tmp_path / "packages"), include_signature=True, private_key=str(pem)
        )
        ok, detail, _ = manager.install_mod_package(package, owner_scope="tenant:71")
        assert ok, detail
        assert mod_manager._register_single_mod_http_routes(host, manager, MOD)
    install = read_verified_install(MOD, mods_root=str(mods))
    assert (
        install["package_version"]
        == json.loads((FHD / "mods/industry" / MOD / "manifest.json").read_text())["version"]
    )
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    api = sock.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(host, host="127.0.0.1", port=api, log_level="error", access_log=False)
    )
    thread = threading.Thread(target=lambda: server.run(sockets=[sock]), daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    assert server.started
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        web = reserved.getsockname()[1]
    surface = tmp_path / "web"
    surface.mkdir()
    html = FRONT / ".codex-coating-acceptance.html"
    assert not html.exists()
    vue = "/@fs" + str(FRONT / "node_modules/vue/dist/vue.runtime.esm-bundler.js")
    html.write_text(
        '<!doctype html><html lang="zh"><meta charset="utf-8"><main id="app"></main><script type="module">import {createApp} from '
        + json.dumps("vue")
        + ';import View from "/src/components/industry/IndustryHandover.vue";createApp(View,{modId:'
        + json.dumps(MOD)
        + '}).mount("#app");</script></html>'
    )
    env = os.environ.copy()
    env.update(
        VITE_API_BASE=f"http://127.0.0.1:{api}",
        VITE_DEV_PORT=str(web),
        VITE_XCAGI_PRODUCT_SKU="enterprise",
    )
    log = (tmp_path / "coating-ui-vite.log").open("w")
    process = subprocess.Popen(
        [
            "node",
            str(FRONT / "node_modules/vite/bin/vite.js"),
            "--host",
            "127.0.0.1",
            "--port",
            str(web),
            "--strictPort",
        ],
        cwd=FRONT,
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    errors = []
    try:
        import urllib.request

        for _ in range(200):
            assert process.poll() is None, "candidate Vite terminated"
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{web}/", timeout=0.2)
                break
            except Exception:
                time.sleep(0.1)
        else:
            raise AssertionError("candidate Vite not ready")
        with sync_playwright() as p:
            browser = p.chromium.launch(
                executable_path=browser_executable, headless=True, chromium_sandbox=True
            )
            context = browser.new_context(
                extra_http_headers=owner.headers, viewport={"width": 1400, "height": 1000}
            )
            page = context.new_page()
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(f"http://127.0.0.1:{web}/" + html.name)
            try:
                page.get_by_role("heading", level=1).wait_for(timeout=20000)
            except Exception:
                raise AssertionError(
                    {"errors": errors, "body": page.locator("body").inner_text()[:300]}
                ) from None
            form = page.locator("section > form").first
            values = [
                "BATCH1",
                "原生测试涂料" if coating else "测试包装盒",
                "ERP-FIXTURE1",
                "本地测试经销商",
                "1.5",
            ]
            for control, value in zip(form.locator("input").all(), values):
                control.fill(value)
            form.locator("select").select_option(count_unit)
            form.get_by_role("button", name="登记交接").click()
            page.get_by_role("alert").filter(has_text=f"整数{count_unit}").wait_for()
            assert page.locator("article").count() == 0
            page.screenshot(
                path=str(EVIDENCE / f"{prefix}-native-fraction-rejected.png"), full_page=True
            )
            form.locator("input").nth(4).fill("10")
            form.get_by_role("button", name="登记交接").click()
            page.locator("article h2").filter(has_text="BATCH1").wait_for()
            receipt = page.locator("article form").first
            receipt.locator("input").nth(0).fill("CR1")
            receipt.locator("input").nth(1).fill("POD-FIXTURE1")
            receipt.locator("input").nth(2).fill("1.5")
            receipt.get_by_role("button", name="确认回执").click()
            page.get_by_role("alert").filter(has_text=f"整数{count_unit}").wait_for()
            assert receipt.locator("input").nth(2).input_value() == "1.5"
            receipt.locator("input").nth(2).fill("4")
            receipt.locator("input").nth(3).fill("1")
            receipt.locator("input").nth(4).fill("包装损坏")
            receipt.get_by_role("button", name="确认回执").click()
            page.locator("article").filter(
                has_text=f"验收 4，差异 1，待确认 5 {count_unit}"
            ).wait_for()
            kg = [
                "WEIGHT1",
                "原生测试散装涂料" if coating else "测试包装箱",
                "ERP-FIXTURE2",
                "本地测试经销商",
                "10.015" if coating else "10",
            ]
            for control, value in zip(form.locator("input").all(), kg):
                control.fill(value)
            form.locator("select").select_option(second_unit)
            form.get_by_role("button", name="登记交接").click()
            page.locator("article h2").filter(has_text="WEIGHT1").wait_for()
            receipt = page.locator("article form").first
            receipt.locator("input").nth(0).fill("KR1")
            receipt.locator("input").nth(1).fill("POD-FIXTURE2")
            receipt.locator("input").nth(2).fill("6.015" if coating else "6")
            receipt.get_by_role("button", name="确认回执").click()
            page.locator("article").filter(
                has_text=f"验收 {'6.015' if coating else '6'}，差异 0，待确认 4 {second_unit}"
            ).wait_for()
            form.locator("select").select_option(count_unit)
            assert form.locator("input[inputmode]").get_attribute("inputmode") == "numeric"
            assert receipt.locator("input[inputmode]").first.get_attribute("inputmode") == (
                "decimal" if coating else "numeric"
            )
            response = context.request.get(f"http://127.0.0.1:{web}/api/mod/{MOD}/handovers")
            assert response.status == 200 and len(response.json()["records"]) == 2
            assert not errors, errors
            page.screenshot(
                path=str(EVIDENCE / f"{prefix}-native-weight-receipt.png"), full_page=True
            )
            _check_fractional_history(page, tmp_path, prefix)
            assert not errors, errors
            result = {
                "fractional_history_reviewed_without_changes": True,
                "package_version": install["package_version"],
                "source_sha": subprocess.check_output(
                    ["git", "rev-parse", "HEAD"], cwd=FHD, text=True
                ).strip(),
                "package_sha256": install["package_sha256"],
                "real_signed_install": True,
                "fixture_signing_key_and_entitlements": True,
                "original_vue_component": True,
                "original_native_backend_and_sqlite": True,
                "browser": browser.version,
                "chromium_sandbox": True,
                "module_id": MOD,
                "fractional_count_dispatch_rejected": True,
                "fractional_count_receipt_rejected_and_preserved": True,
                "whole_count_partial_receipt_readback": True,
                "second_unit_receipt_readback": second_unit,
                "unit_modes_remain_bound_to_original_receipt": True,
                "own_persisted_dispatches": 2,
                "production_or_market_acceptance": False,
                "page_errors": errors,
            }
            (EVIDENCE / f"{prefix}-native-browser-acceptance.json").write_text(
                json.dumps(result, indent=2) + "\n"
            )
            context.close()
            browser.close()
    finally:
        process.terminate()
        process.wait(timeout=10)
        log.close()
        html.unlink(missing_ok=True)
        server.should_exit = True
        thread.join(timeout=10)
        sock.close()
        pem.unlink(missing_ok=True)
    assert not thread.is_alive()
