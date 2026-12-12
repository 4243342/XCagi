"""Exercise the release health gate over actual loopback HTTP, without deployment."""
import json
import os
import re
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import pytest

HELPER = Path(__file__).resolve().parents[2] / "scripts/deploy/lib/verify_release_identity.sh"
BUILD = {"git_sha": "a" * 40, "image_digest": "sha256:" + "b" * 64,
         "artifact_sha256": "c" * 64, "admin_console_sha256": "d" * 64}


def call(function, payload, image):
    return subprocess.run(
        ["bash", "-ec", 'source "$1"; shift; "$@"', "bash", str(HELPER),
         function, payload, BUILD["git_sha"], image, BUILD["artifact_sha256"],
         BUILD["admin_console_sha256"]], capture_output=True, text=True, timeout=12,
    )


@pytest.fixture
def health_server(tmp_path):
    responses = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.startswith("/admin/"):
                name = self.path.removeprefix("/admin/") or "index.html"
                if name in {
                    "login", "employee-workbench", "employee-autonomy", "duty-roster-graph",
                    "xcmax-admin", "founder-autonomy", "im", "kellai",
                }:
                    name = "index.html"
                media = {"html": "text/html", "js": "text/javascript", "json": "application/json"}
                content = (tmp_path / "served" / name).read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", media[name.rsplit(".", 1)[-1]])
                self.end_headers()
                self.wfile.write(content)
                return
            status, body = responses.pop(0)
            self.send_response(status)
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/api/health?lite=true", responses
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.parametrize("image", ["", BUILD["image_digest"]], ids=["tarball", "compose"])
@pytest.mark.parametrize("status,runtime,http_code,ok", [
    ("healthy", {"status": "healthy", "blockers": []}, 200, True),
    ("degraded", {"status": "degraded", "blockers": []}, 200, True),
    ("degraded", {"status": "healthy", "blockers": []}, 200, True),
    ("unhealthy", {"status": "unhealthy", "blockers": [{"required": True}]}, 200, False),
    ("healthy", {"status": "healthy", "blockers": [{"required": True}]}, 200, False),
    ("healthy", {"status": "unhealthy", "blockers": []}, 200, False),
    ("healthy", {"status": "healthy"}, 200, False),
    ("healthy", {"status": "healthy", "blockers": None}, 200, False),
    ("healthy", {}, 200, False),
    (None, {"status": "healthy", "blockers": []}, 200, False),
    ("healthy", {"status": "healthy", "blockers": []}, 503, False),
])
def test_health_gate(health_server, image, status, runtime, http_code, ok):
    url, responses = health_server
    responses.append((http_code, {"status": status, "runtime": runtime, "build": BUILD}))
    result = call("verify_release_health_identity", url, image)
    assert (result.returncode == 0) is ok, result.stderr
    if ok:
        assert json.loads(result.stdout) == BUILD


def test_identity_only_contract_and_retry(health_server):
    url, responses = health_server
    assert call("verify_release_identity_payload", json.dumps({"build": BUILD}), "").returncode == 0
    healthy = {"status": "healthy", "runtime": {"status": "healthy", "blockers": []}, "build": BUILD}
    responses.extend([(200, {**healthy, "status": "unhealthy"}), (200, healthy),
                      (200, {**healthy, "build": {**BUILD, "git_sha": "e" * 40}})])
    assert call("verify_release_health_identity", url, "").returncode != 0
    assert call("verify_release_health_identity", url, "").returncode == 0
    assert call("verify_release_health_identity", url, "").returncode != 0

@pytest.mark.parametrize("mode", ["compose", "systemd"])
@pytest.mark.parametrize("result", ["retry", "blocked", "wrong_sha", "missing_identity", "stale_admin"])
def test_restored_service_checks_previous_release(health_server, tmp_path, mode, result):
    from scripts.deploy.lib.verify_admin_console import stamp_root

    dist = tmp_path / "runtime" / "templates" / "admin-vue-dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text(
        f'<meta name="xcmax-release-git-sha" content="{BUILD["git_sha"]}">'
        '<script type="module" src="/admin/assets/entry.js"></script>'
    )
    (dist / "assets/entry.js").write_text("import('./lazy.js')")
    (dist / "assets/lazy.js").write_text("export default 1")
    build = {**BUILD, "admin_console_sha256": stamp_root(dist, BUILD["git_sha"])["sha256"]}
    served = tmp_path / "served"
    shutil.copytree(dist, served)
    if result == "stale_admin":
        (served / "assets/lazy.js").write_text("export default 0")
    url, replies = health_server
    healthy = {"status": "healthy", "runtime": {"status": "healthy", "blockers": []}, "build": build}
    blocked = {**healthy, "runtime": {"status": "unhealthy", "blockers": ["scheduler"]}}
    restore = {"retry": healthy, "stale_admin": healthy, "blocked": blocked, "wrong_sha": {
        **healthy, "build": {**build, "git_sha": "e" * 40}
    }}.get(result)
    if restore:
        replies.extend([(200, blocked), (200, restore)])
    source = (HELPER.parents[1] / "fhd-apply-release-compose.sh").read_text()
    copy_admin = re.search(r"^verify_served_admin\(\) \(\n.*?^\)", source, re.M | re.S).group()
    func = re.search(r"^rollback_" + mode + r"\(\) \{\n.*?^\}", source, re.M | re.S).group()
    # Exercise the deployed rollback functions. Containers/process control are
    # substitutes; the retry loop, health transport and receipt validation are real.
    script = "\n".join([
        'set -eu', 'source "$1"', 'autonomy_evaluate_action() { return 0; }',
        'docker() { if [[ "$2" == cp ]]; then cp -a "$DEPLOY_ROOT/templates/admin-vue-dist/." "${@: -1}"; fi; }', 'systemctl() { return 0; }', 'log() { :; }',
        'COMPOSE_OPTS=() FHD_API_IMAGE=fixture FHD_GIT_SHA=candidate',
        copy_admin, func,
        'if rollback_' + mode + ' "$2"; then exit 0; else exit $?; fi',
    ])
    env = {**os.environ, "DEPLOY_ROOT": str(tmp_path / "runtime"), "HEALTH_PORT": str(urlsplit(url).port),
           "FHD_HEALTH_RETRIES": "2", "FHD_HEALTH_INTERVAL": "0",
           "PREV_GIT_SHA": BUILD["git_sha"], "PREV_ARTIFACT_SHA256": BUILD["artifact_sha256"],
           "PREV_ADMIN_CONSOLE_SHA256": "" if result == "missing_identity" else build["admin_console_sha256"]}
    run = subprocess.run(["bash", "-c", script, "bash", str(HELPER), BUILD["image_digest"]],
                         env=env, capture_output=True, text=True, timeout=12)
    assert (run.returncode == 0) is (result == "retry"), run.stderr
    assert not replies


@pytest.mark.parametrize("admin_sha", ["e" * 40, "", None, "PRIVATE"])
def test_correct_archive_cannot_hide_conflicting_admin_source(health_server, admin_sha):
    url, responses = health_server
    payload = {
        "status": "healthy",
        "runtime": {"status": "healthy", "blockers": []},
        "build": {**BUILD, "admin_console_git_sha": admin_sha},
    }
    responses.append((200, payload))
    result = call("verify_release_health_identity", url, "")
    assert result.returncode != 0
    assert "PRIVATE" not in result.stdout + result.stderr


def test_matching_admin_and_backend_sources(health_server):
    url, responses = health_server
    responses.append((200, {
        "status": "healthy",
        "runtime": {"status": "healthy", "blockers": []},
        "build": {**BUILD, "admin_console_git_sha": BUILD["git_sha"]},
    }))
    assert call("verify_release_health_identity", url, "").returncode == 0


def test_identity_gate_rejects_ambiguous_build_evidence():
    payload = '{"build":{"git_sha":"PRIVATE"},"build":' + json.dumps(BUILD) + '}'
    result = call("verify_release_identity_payload", payload, "")
    assert result.returncode != 0
    assert "PRIVATE" not in result.stdout + result.stderr


@pytest.mark.parametrize("root_sha", ["e" * 40, None, 123, "PRIVATE"])
def test_root_identity_cannot_disagree_with_nested_build(root_sha):
    result = call("verify_release_identity_payload", json.dumps({"build": BUILD, "git_sha": root_sha}), "")
    assert result.returncode != 0
    assert "PRIVATE" not in result.stdout + result.stderr


@pytest.mark.parametrize("field", list(BUILD))
def test_identity_mismatch_never_logs_untrusted_payload(field):
    payload = {"build": {**BUILD, field: "PRIVATE"}}
    result = call("verify_release_identity_payload", json.dumps(payload), BUILD["image_digest"])
    assert result.returncode != 0
    assert "PRIVATE" not in result.stdout + result.stderr
