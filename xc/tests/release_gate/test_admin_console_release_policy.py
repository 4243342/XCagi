from __future__ import annotations

import importlib.util
import json
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

FHD_ROOT = Path(__file__).resolve().parents[2]
VERIFY_PATH = FHD_ROOT / "scripts" / "deploy" / "lib" / "verify_admin_console.py"


def _verifier():
    spec = importlib.util.spec_from_file_location("verify_admin_console", VERIFY_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _fake_dist(root: Path, git_sha: str) -> None:
    (root / "assets" / "js").mkdir(parents=True)
    (root / "assets" / "js" / "app.js").write_text("console.log('ok')\n")
    (root / "index.html").write_text(
        "<html><head>"
        f'<meta name="xcmax-release-git-sha" content="{git_sha}">'
        "</head><body>"
        '<script type="module" src="/admin/assets/js/app.js"></script>'
        "</body></html>",
        encoding="utf-8",
    )


def test_admin_release_identity_detects_stale_or_mutated_assets(tmp_path: Path) -> None:
    verifier = _verifier()
    git_sha = "a" * 40
    _fake_dist(tmp_path, git_sha)

    stamped = verifier.stamp_root(tmp_path, git_sha)
    assert stamped["git_sha"] == git_sha
    assert len(stamped["sha256"]) == 64
    assert verifier.verify_root(tmp_path, git_sha, stamped["sha256"]) == stamped

    (tmp_path / "assets" / "js" / "app.js").write_text("mutated\n", encoding="utf-8")
    with pytest.raises(ValueError, match="asset tree mismatch"):
        verifier.verify_root(tmp_path, git_sha, stamped["sha256"])


def test_admin_release_identity_rejects_missing_bundle(tmp_path: Path) -> None:
    verifier = _verifier()
    git_sha = "b" * 40
    _fake_dist(tmp_path, git_sha)
    (tmp_path / "assets" / "js" / "app.js").unlink()
    with pytest.raises(ValueError, match="missing asset"):
        verifier.stamp_root(tmp_path, git_sha)


@pytest.mark.parametrize("fault", [
    "none", "stale index", "old JS", "HTML fallback", "empty JS", "wrong CSS",
    "missing JS", "wrong identity", "wrong MIME",
    "stale login", "missing login", "empty login", "wrong login MIME", "redirect login",
    "stale workbench", "missing graph", "stale autonomy", "duplicate identity",
    "missing chunk", "old chunk", "empty chunk", "chunk MIME", "old lazy CSS",
])
def test_url_reads_actual_candidate_bytes(tmp_path: Path, fault: str) -> None:
    import shutil

    verifier = _verifier()
    git_sha = "b" * 40
    candidate = tmp_path / "candidate"
    _fake_dist(candidate, git_sha)
    index = candidate / "index.html"
    index.write_text(index.read_text().replace(
        "</head>", '<link rel="stylesheet" href="/admin/main.css"></head>',
    ))
    (candidate / "main.css").write_text("body {}")
    (candidate / "assets/js/app.js").write_text("import('./ApprovalHubView-abc.js')")
    (candidate / "assets/js/ApprovalHubView-abc.js").write_text("export default 1")
    (candidate / "assets/approval-abc.css").write_text(".approval {}")
    identity = verifier.stamp_root(candidate, git_sha)
    web = tmp_path / "web"
    dist = web / "admin"
    shutil.copytree(candidate, dist)
    bundle = dist / "assets/js/app.js"
    chunk = dist / "assets/js/ApprovalHubView-abc.js"
    if fault == "stale index":
        (dist / "index.html").write_text(index.read_text() + "<!-- old -->")
    elif fault in {"old JS", "HTML fallback", "empty JS"}:
        bundle.write_bytes({"old JS": b"old()", "HTML fallback": index.read_bytes(), "empty JS": b""}[fault])
    elif fault == "wrong CSS":
        (dist / "main.css").write_text("h2 {}")
    elif fault == "missing JS":
        bundle.unlink()
    elif fault == "missing chunk":
        chunk.unlink()
    elif fault == "old chunk":
        chunk.write_text("export default 0")
    elif fault == "empty chunk":
        chunk.write_bytes(b"")
    elif fault == "old lazy CSS":
        (dist / "assets/approval-abc.css").write_text(".old {}")
    elif fault == "wrong identity":
        (dist / verifier.IDENTITY_NAME).write_text("{}")

    elif fault == "duplicate identity":
        path = dist / verifier.IDENTITY_NAME
        path.write_text('{"git_sha":"old",' + path.read_text()[1:])

    class Handler(SimpleHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path not in {
                "/admin/login", "/admin/employee-workbench", "/admin/employee-autonomy",
                "/admin/duty-roster-graph", "/admin/xcmax-admin", "/admin/founder-autonomy",
                "/admin/im", "/admin/kellai",
            }:
                super().do_GET()
                return
            if fault == "missing graph" and self.path == "/admin/duty-roster-graph":
                self.send_error(404)
                return
            if fault == "missing login":
                self.send_error(404)
                return
            if fault == "redirect login":
                self.send_response(302)
                self.send_header("Location", "/admin/")
                self.end_headers()
                return
            body = (dist / "index.html").read_bytes()
            if (fault, self.path) in {
                ("stale workbench", "/admin/employee-workbench"),
                ("stale autonomy", "/admin/employee-autonomy"),
            }:
                body = b"previous release"
            if fault == "stale login":
                body = b"old login entry"
            elif fault == "empty login":
                body = b""
            self.send_response(200)
            self.send_header(
                "Content-Type", "application/json" if fault == "wrong login MIME" else "text/html"
            )
            self.end_headers()
            self.wfile.write(body)

        def guess_type(self, path):
            if fault == "wrong MIME" and path.endswith(".js"):
                return "text/html"
            if fault == "chunk MIME" and path.endswith("ApprovalHubView-abc.js"):
                return "text/html"
            return super().guess_type(path)

    with ThreadingHTTPServer(("127.0.0.1", 0), partial(Handler, directory=web)) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            args = (f"http://127.0.0.1:{server.server_port}/admin/", git_sha, identity["sha256"], candidate)
            if fault == "none":
                assert verifier.verify_url(*args) == identity
            else:
                with pytest.raises(ValueError):
                    verifier.verify_url(*args)
        finally:
            server.shutdown()
            thread.join()


def test_url_verification_exhausted_budget_fails_closed(tmp_path: Path, monkeypatch) -> None:
    verifier = _verifier()
    git_sha = "b" * 40
    _fake_dist(tmp_path, git_sha)
    identity = verifier.stamp_root(tmp_path, git_sha)
    clock = iter((0, 121))
    monkeypatch.setattr(verifier.time, "monotonic", lambda: next(clock))
    with pytest.raises(ValueError, match="exceeded its time budget"):
        verifier.verify_url("http://127.0.0.1:1/admin/", git_sha, identity["sha256"], tmp_path)


def test_cli_terminates_outstanding_http_check_at_its_deadline(tmp_path):
    import subprocess
    import sys

    verifier = _verifier()
    git_sha = "c" * 40
    _fake_dist(tmp_path, git_sha)
    identity = verifier.stamp_root(tmp_path, git_sha)
    entered, finish = threading.Event(), threading.Event()

    class WaitingServer(SimpleHTTPRequestHandler):
        def do_GET(self):
            entered.set()
            finish.wait(12)

    with ThreadingHTTPServer(("127.0.0.1", 0), WaitingServer) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            launcher = (
                "import sys; sys.path.insert(0, sys.argv.pop(1)); import verify_admin_console as v; "
                "v._URL_VERIFY_BUDGET_SECONDS = 1.5; raise SystemExit(v.main())"
            )
            result = subprocess.run(
                [
                    sys.executable, "-c", launcher, str(VERIFY_PATH.parent),
                    "--base-url", f"http://127.0.0.1:{server.server_port}/admin/",
                    "--root", str(tmp_path), "--expected-git-sha", git_sha,
                    "--expected-sha256", identity["sha256"],
                ],
                capture_output=True, text=True, timeout=8,
            )
            assert entered.is_set() and result.returncode == 1
            assert "exceeded its time budget" in result.stderr and not result.stdout
        finally:
            finish.set()
            server.shutdown()
            thread.join(3)


def test_fhd_release_chain_carries_and_verifies_admin_identity() -> None:
    pack = (FHD_ROOT / "scripts" / "deploy" / "fhd-pack-release.sh").read_text()
    apply_tar = (FHD_ROOT / "scripts" / "deploy" / "fhd-apply-release.sh").read_text()
    apply_image = (FHD_ROOT / "scripts" / "deploy" / "fhd-apply-release-compose.sh").read_text()
    auto_update = (FHD_ROOT / "scripts" / "deploy" / "fhd-auto-update.sh").read_text()
    push = (FHD_ROOT / "scripts" / "deploy" / "fhd-push-release.sh").read_text()
    compose = (FHD_ROOT / "ops" / "docker" / "docker-compose.fhd-prod.yml").read_text()
    dockerfile = (FHD_ROOT / "ops" / "docker" / "Dockerfile.fhd-api").read_text()
    workflow = (FHD_ROOT / ".github" / "workflows" / "ci-cd.yml").read_text()

    assert 'VITE_XCAGI_GIT_SHA="$GIT_SHA" npm run build' in pack
    assert '"admin_console_sha256": admin_console_sha256' in pack
    assert 'rsync -a --delete "$ADMIN_DIST/"' in pack
    assert "verify_admin_console.py" in apply_tar
    assert "ADMIN_BACKUP_PRESENT" in apply_tar
    assert "cleanup_apply" in apply_tar
    assert "verify_release_admin_files" in apply_image
    assert "verify_admin_console.py" in (FHD_ROOT / "scripts/deploy/lib/verify_release_identity.sh").read_text()
    assert "FHD_ADMIN_CONSOLE_SHA256" in auto_update
    assert "fhd-release-bootstrap" in push
    assert "ADMIN_CONSOLE_SHA256" in push
    assert "XCAGI_ADMIN_CONSOLE_SHA256" in compose
    assert "templates/admin-vue-dist /app/templates/admin-vue-dist" in dockerfile
    assert "Set up Node.js for immutable admin console" in workflow
    assert "Restore CI-built admin console into image context" in workflow
    assert "--exclude 'routing_policies/routing_decisions.jsonl'" in pack
    assert "--exclude 'routing_policies/.online_update_state.json'" in pack
    assert "--exclude 'routing_policies/routing_decisions.jsonl'" in apply_tar
    assert "--exclude 'routing_policies/.online_update_state.json'" in apply_tar

    parsed = yaml.safe_load(workflow)
    jobs = parsed["jobs"]
    assert set(jobs["pack-verify"]["needs"]) == {"guard-temp-scripts"}
    for gate in ("backend-test", "frontend-test"):
        assert "ssot-drift-gate" in jobs[gate]["needs"]
    assert "pack-verify" in jobs["container-scan"]["needs"]
    assert set(jobs["docker-build-fhd-api"]["needs"]) == {
        "backend-test",
        "frontend-test",
        "frontend-e2e",
        "browser-agent-integration",
        "security-scan",
        "container-scan",
        "pack-verify",
        "arch-fitness",
    }
    for gate in ("docker-build-fhd-api-pr", "release-verify"):
        assert "browser-agent-integration" in jobs[gate]["needs"]
    scan_rendered = str(jobs["container-scan"])
    assert "ops/docker/Dockerfile.fhd-api" in scan_rendered
    assert "Restore CI-built admin console into scan context" in scan_rendered


def test_build_identity_exposes_admin_asset_sha(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.build_identity import build_identity

    expected = "c" * 64
    monkeypatch.setenv("XCAGI_ADMIN_CONSOLE_SHA256", expected)
    assert build_identity()["admin_console_sha256"] == expected


def test_stamped_identity_is_stable_json(tmp_path: Path) -> None:
    verifier = _verifier()
    git_sha = "d" * 40
    _fake_dist(tmp_path, git_sha)
    stamped = verifier.stamp_root(tmp_path, git_sha)
    payload = json.loads((tmp_path / verifier.IDENTITY_NAME).read_text())
    assert payload == {
        "git_sha": git_sha,
        "schema": verifier.SCHEMA,
        "sha256": stamped["sha256"],
    }
