"""Exercise the cron entry point against a local Git origin and separate live root."""

import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path
from zipfile import ZipFile

import pytest

SITE = "成都修茈科技有限公司"
ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = ROOT.parents[1]
SCRIPT = ROOT / "scripts" / "xcmax-site-auto-update.sh"
INDEX = "<title>XCAGI 市场 · 修茈科技</title>"
RECEIPTS = ("xcmax.sha", "modstore.sha", "site.sha")


def put(path, data, executable=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data)
    if executable:
        path.chmod(0o755)


def git(root, *args):
    return subprocess.check_output(
        [
            "git",
            "-C",
            str(root),
            "-c",
            "user.name=fixture",
            "-c",
            "user.email=fixture@example.invalid",
            *args,
        ],
        text=True,
    ).strip()


@pytest.fixture
def site(tmp_path):
    if not shutil.which("rsync"):
        pytest.skip("the site updater requires rsync")
    source = tmp_path / "origin"
    source.mkdir()
    git(source, "init", "-q", "-b", "main")
    public = source / SITE
    deploy = public / "MODstore_deploy"
    for name in (
        "index.html",
        "styles.css",
        "partials/navigation.css",
        "partials/loader.js",
        "partials/header.html",
        "partials/footer.html",
        "assets/xiu-ci-logo.png",
        "assets/brand-logo.jpg",
        "assets/screenshots/hero-workforce.png",
        "main.js",
        "release-data.js",
        "corp-butler/corp-butler.css",
        "corp-butler/corp-butler.js",
    ):
        put(public / name, "fixture")
    # Other publishers have their own contracts. Use already-built static assets.
    put(public / "partials/sync-navigation.mjs", "")
    put(public / "scripts/sync-verify-evidence.mjs", "")
    put(public / "scripts/build_public_site.py", "")
    put(source / "xc/scripts/release/public_release_notes.py", "")
    put(deploy / "market/scripts/materialize-site-brand.mjs", "")
    put(deploy / "market/scripts/install-native-bindings.mjs", "")
    put(deploy / "market/dist/index.html", INDEX)
    put(deploy / "market/dist/assets/app.js", "fixture")
    put(deploy / "pyproject.toml", "[project]\n")
    put(deploy / "scripts/fix-nginx-admin-links.py", "")
    # Exercise Git snapshot selection and activation here. The projection itself has
    # dedicated tests against real public and private manifests.
    put(
        deploy / "scripts/package_advisor_source.py",
        """import shutil, sys
shutil.copytree(sys.argv[1], sys.argv[2])
""",
    )
    put(source / "xc/mods/system/warehouse/manifest.json", '{"id":"warehouse"}')
    for filename in ("industry_baseline.json", "industry_presets.json"):
        put(source / "xc/config" / filename, "{}")
    for name in ("retort_engine/__init__.py", "LICENSE", "PROVENANCE.md", "pyproject.toml"):
        put(source / "xc/packages/retort_engine" / name, "engine")
    api = deploy / "modstore_server/api.py"
    put(api, "old-code")
    git(source, "add", ".")
    git(source, "commit", "-qm", "previous")
    previous = git(source, "rev-parse", "HEAD")
    put(api, "new-code")
    git(source, "commit", "-qam", "backend")
    candidate = git(source, "rev-parse", "HEAD")
    checkout = tmp_path / "checkout"
    git(tmp_path, "clone", "-q", source.as_uri(), str(checkout))
    live = tmp_path / "live/MODstore_deploy"
    put(live / "market/dist/index.html", INDEX)
    put(live / "modstore_server/api.py", "old-code")
    # rsync's mtime/size shortcut cannot distinguish these two payloads.
    stat = (checkout / api.relative_to(source)).stat()
    os.utime(live / "modstore_server/api.py", ns=(stat.st_atime_ns, stat.st_mtime_ns))
    put(tmp_path / "bin/npm", "#!/bin/sh\nexit 0\n", True)
    put(
        tmp_path / "bin/systemctl",
        """#!/bin/sh
echo "$*" >> "$TEST_CALLS"
case "$1:$2" in
  cat:modstore-payment.service|cat:fhd-sandbox.service) exit 1 ;;
  restart:modstore) test "$FAULT" != restart && test "$FAULT" != missing ;;
  cat:modstore.service|is-enabled:modstore) test "$FAULT" != missing ;;
  is-active:--quiet) test "$3:$FAULT" != modstore-scheduler:inactive ;;
  *) exit 0 ;;
esac
""",
        True,
    )
    put(
        live / ".venv/bin/pip",
        """#!/bin/sh
echo "pip $*" >> "$TEST_CALLS"
case "$3" in
  --no-deps) test -f "$5/retort_engine/__init__.py" && test "$FAULT" != engine ;;
  -U) test "$FAULT" != upgrade ;;
  -e) test "$FAULT" != install ;;
  *) exit 9 ;;
esac
""",
        True,
    )
    put(
        live / ".venv/bin/python",
        """#!/bin/sh
if [ "$1:$2" = "-m:scripts.package_advisor_source" ]; then
    test "$FAULT" != package || exit 4
    test "$FAULT" != empty_package || exit 0
    exec "$TEST_PYTHON" "$@"
fi
test "$1" != "-c" || exit 0
test "$1:$2" = "-m:pip" || exit 9
shift 2
exec "$(dirname "$0")/pip" "$@"
""",
        True,
    )
    state = tmp_path / "state"
    state.mkdir()
    env = {
        **os.environ,
        "PATH": str(tmp_path / "bin") + os.pathsep + os.environ["PATH"],
        "XCMAX_ROOT": str(checkout),
        "XCMAX_GIT_BRANCH": "main",
        "XCMAX_SITE_ROOT": str(live.parent),
        "XCMAX_MODSTORE_ROOT": str(live),
        "XCMAX_DEPLOY_LOG": str(tmp_path / "cron.log"),
        "XCMAX_STATE_DIR": str(state),
        "XCMAX_AUTO_UPDATE_LOCK": str(tmp_path / "cron.lock"),
        "XCMAX_PUBLICATION_LOCK": str(tmp_path / "publish.lock"),
        "MODSTORE_ENV_DIR": str(tmp_path / "env"),
        "XCMAX_SKIP_JAVA_BUILD": "1",
        "XCMAX_SKIP_DOCKER": "1",
        "XCMAX_FORCE_AUTO_UPDATE": "0",
        "XCMAX_FORCE_SITE_PUBLISH": "0",
        "NVM_DIR": str(tmp_path / "nvm"),
        "TEST_CALLS": str(tmp_path / "calls"),
        "TEST_PYTHON": sys.executable,
    }

    def run(fault="", *, skip_java=True):
        return subprocess.run(
            ["bash", SCRIPT],
            env={**env, "FAULT": fault, "XCMAX_SKIP_JAVA_BUILD": "1" if skip_java else "0"},
            text=True,
            capture_output=True,
            timeout=25,
        )

    return previous, candidate, live, state, run


@pytest.mark.parametrize(
    "fault",
    [
        "rsync",
        "manifest",
        "source",
        "upgrade",
        "install",
        "engine",
        "restart",
        "missing",
        "inactive",
    ],
)
@pytest.mark.parametrize("first_sync", [False, True], ids=["previous", "first"])
def test_failed_update_retries_same_commit(tmp_path, site, fault, first_sync):
    previous, candidate, live, state, run = site
    if not first_sync:
        for name in RECEIPTS:
            put(state / name, previous + "\n")
    if fault == "rsync":
        shutil.rmtree(live / "modstore_server")
        put(live / "modstore_server", "not a directory")
    if fault == "manifest":
        (live / "pyproject.toml").mkdir()
    source = tmp_path / "checkout" / SITE / "MODstore_deploy/modstore_server"
    if fault == "source":
        source.rename(source.with_name("withdrawn"))

    failed = run(fault)
    assert failed.returncode != 0
    for name in RECEIPTS:
        if first_sync:
            assert not (state / name).exists()
        else:
            assert (state / name).read_text().strip() == previous
    log = tmp_path / "cron.log"
    failed_stage = {
        "rsync": "后端源码同步失败",
        "manifest": "后端源码同步失败",
        "source": "后端源码同步失败",
        "upgrade": "后端依赖同步失败",
        "install": "后端依赖同步失败",
        "engine": "后端依赖同步失败",
        "restart": "modstore 重启或活动状态核验失败",
        "missing": "modstore 重启或活动状态核验失败",
        "inactive": "modstore-scheduler 重启或活动状态核验失败",
    }
    assert failed_stage[fault] in log.read_text(), (failed.stderr, log.read_text())
    assert "自动更新完成" not in log.read_text()
    if fault == "rsync":
        (live / "modstore_server").unlink()
    if fault == "manifest":
        (live / "pyproject.toml").rmdir()
    if fault == "source":
        source.with_name("withdrawn").rename(source)
    (tmp_path / "calls").write_text("")
    recovered = run()
    assert recovered.returncode == 0, (recovered.stderr, log.read_text())
    assert (live / "modstore_server/api.py").read_text() == "new-code"
    assert (live / "pyproject.toml").read_text() == "[project]\n"
    assert all((state / name).read_text().strip() == candidate for name in RECEIPTS)
    calls = (tmp_path / "calls").read_text().splitlines()
    assert sum(line.startswith("pip ") for line in calls) == 3
    assert "is-active --quiet modstore" in calls and "is-active --quiet modstore-scheduler" in calls
    assert run().returncode == 0
    assert (tmp_path / "calls").read_text().splitlines() == calls


def test_updater_change_repairs_previously_advanced_receipt(tmp_path, site):
    _, stale_receipt, live, state, run = site
    source = tmp_path / "origin"
    for name in RECEIPTS:
        put(state / name, stale_receipt + "\n")
    put(source / SITE / "MODstore_deploy/scripts" / SCRIPT.name, "updated updater")
    # The changed list is larger than a pipe buffer; the only backend match is early.
    for index in range(1200):
        put(source / ("轨迹" * 12) / f"工作记录-{index:04}.txt", "fixture")
    git(source, "add", ".")
    git(source, "commit", "-qm", "update the publisher")
    target = git(source, "rev-parse", "HEAD")
    result = run()
    assert result.returncode == 0, (result.stderr, (tmp_path / "cron.log").read_text())
    assert (live / "modstore_server/api.py").read_text() == "new-code"
    assert all((state / name).read_text().strip() == target for name in RECEIPTS)


def test_chat_engine_change_rebuilds_the_public_widget(tmp_path, site):
    _, previous, live, state, run = site
    source = tmp_path / "origin"
    for name in RECEIPTS:
        put(state / name, previous + "\n")
    market = source / SITE / "MODstore_deploy/market"
    put(market / "src/composables/agent/useCorpAgentEngine.ts", "updated")
    git(source, "add", ".")
    git(source, "commit", "-qm", "change the chat engine")
    put(
        tmp_path / "bin/npm",
        """#!/bin/sh
if [ "$1:$2" = run:build:corp-butler ]; then
    echo rebuilt > ../../corp-butler/corp-butler.js
fi
""",
        True,
    )
    result = run()
    assert result.returncode == 0, (result.stderr, (tmp_path / "cron.log").read_text())
    assert (live.parent / "corp-butler/corp-butler.js").read_text().strip() == "rebuilt"
    assert all(
        (state / name).read_text().strip() == git(source, "rev-parse", "HEAD") for name in RECEIPTS
    )


@pytest.mark.parametrize(
    "relative", ["xc/config/industry_presets.json", "xc/mods/system/warehouse/manifest.json"]
)
def test_catalog_only_change_publishes_exact_commit_and_retries(tmp_path, site, relative):
    previous, candidate, live, state, run = site
    for name in RECEIPTS:
        put(state / name, previous + "\n")
    assert run().returncode == 0
    pointer = live / "advisor_source.current"
    assert pointer.resolve().name == candidate
    source = tmp_path / "origin"
    put(source / relative, '{"revision":2}')
    git(source, "commit", "-qam", "only advisor metadata")
    target = git(source, "rev-parse", "HEAD")
    # A dirty / extra local manifest is outside the selected commit.
    checkout = tmp_path / "checkout"
    git(checkout, "pull", "--ff-only")
    put(checkout / relative, '{"dirty":true}')
    put(checkout / "xc/mods/stray/manifest.json", "{}")
    release_env = tmp_path / "env/modstore-release.env"
    put(release_env, "MODSTORE_GIT_SHA=" + candidate + "\n")
    assert run().returncode == 0
    assert pointer.resolve().name == candidate
    put(release_env, "MODSTORE_GIT_SHA=" + target + "\n")
    for fault in ("package", "empty_package"):
        assert run(fault).returncode != 0
        assert pointer.resolve().name == candidate
        assert all((state / name).read_text().strip() == candidate for name in RECEIPTS)
    recovered = run()
    assert recovered.returncode == 0, (recovered.stderr, (tmp_path / "cron.log").read_text())
    assert pointer.resolve().name == target
    assert (pointer / Path(relative).relative_to("xc")).read_text() == '{"revision":2}'
    assert not (pointer / "mods/stray").exists()
    assert all((state / name).read_text().strip() == target for name in RECEIPTS)


def test_moving_last_manifest_out_of_catalog_removes_published_entry(tmp_path, site):
    previous, candidate, live, state, run = site
    for name in RECEIPTS:
        put(state / name, previous + "\n")
    assert run().returncode == 0
    pointer = live / "advisor_source.current"
    assert pointer.resolve().name == candidate
    assert (pointer / "mods/system/warehouse/manifest.json").is_file()

    source = tmp_path / "origin"
    git(source, "mv", "xc/mods/system/warehouse/manifest.json", "archived-manifest.json")
    git(source, "commit", "-qm", "archive the final manifest")
    target = git(source, "rev-parse", "HEAD")
    result = run()
    assert result.returncode == 0, (result.stderr, (tmp_path / "cron.log").read_text())
    assert pointer.resolve().name == target
    assert list((pointer / "mods").iterdir()) == []
    assert (pointer / "config/industry_baseline.json").is_file()
    assert all((state / name).read_text().strip() == target for name in RECEIPTS)


@pytest.mark.parametrize("fault", ["maven", "pom", "no_jar"])
@pytest.mark.parametrize("first_sync", [False, True], ids=["previous", "first"])
def test_java_build_failure_preserves_receipts_and_retries(tmp_path, site, fault, first_sync):
    previous, _, live, state, run = site
    if not first_sync:
        for name in RECEIPTS:
            put(state / name, previous + "\n")
    source = tmp_path / "origin"
    put(source / SITE / "MODstore_deploy/java_payment_service/pom.xml", "<project/>")
    git(source, "add", ".")
    git(source, "commit", "-qm", "java payment change")
    target = git(source, "rev-parse", "HEAD")
    java = live / "java_payment_service"
    artifact = java / "target/payment-service-1.0.0.jar"
    put(artifact, "old")
    if fault != "pom":
        put(java / "pom.xml", "<stale-live-project/>")
    put(
        tmp_path / "bin/mvn",
        """#!/bin/sh
echo java-build >> "$TEST_CALLS"
test "$FAULT" != maven || exit 42
test "$FAULT" != no_jar || exit 0
mkdir -p target
exec "$TEST_PYTHON" - <<'PY'
from zipfile import ZipFile
with ZipFile("target/payment-service-1.0.0.jar", "w") as jar:
    jar.write("pom.xml", "META-INF/build-pom.xml")
PY
""",
        True,
    )

    failed = run(fault, skip_java=False)
    assert failed.returncode != 0
    assert artifact.read_text() == "old"
    for name in RECEIPTS:
        if first_sync:
            assert not (state / name).exists()
        else:
            assert (state / name).read_text().strip() == previous
    log = tmp_path / "cron.log"
    assert "Java 支付构建失败" in log.read_text()
    assert "Java payment-service 已构建" not in log.read_text()
    assert "自动更新完成" not in log.read_text()

    put(java / "pom.xml", "<stale-live-project/>")
    recovered = run(skip_java=False)
    assert recovered.returncode == 0, (recovered.stderr, log.read_text())
    with ZipFile(artifact) as jar:
        assert jar.read("META-INF/build-pom.xml") == b"<project/>"
    digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
    assert f"git={target} jar_sha256={digest}" in log.read_text()
    assert all((state / name).read_text().strip() == target for name in RECEIPTS)
    calls = (tmp_path / "calls").read_text()
    assert run(skip_java=False).returncode == 0
    assert (tmp_path / "calls").read_text() == calls


def test_explicit_java_skip_is_not_reported_as_build(tmp_path, site):
    previous, _, live, state, run = site
    for name in RECEIPTS:
        put(state / name, previous + "\n")
    source = tmp_path / "origin"
    put(source / SITE / "MODstore_deploy/java_payment_service/pom.xml", "<project/>")
    git(source, "add", ".")
    git(source, "commit", "-qm", "java payment change")
    put(tmp_path / "bin/mvn", "#!/bin/sh\nexit 42\n", True)
    assert run().returncode == 0
    log = (tmp_path / "cron.log").read_text()
    assert "显式跳过 Java 支付构建" in log
    assert "Java payment-service 已构建" not in log
    assert all(
        (state / name).read_text().strip() == git(source, "rev-parse", "HEAD") for name in RECEIPTS
    )


def test_corp_site_deploy_uses_canonical_vhost_and_fails_closed_on_public_smoke() -> None:
    updater = (ROOT / "scripts/xcmax-site-auto-update.sh").read_text(encoding="utf-8")
    workflow = (REPO_ROOT / ".github/workflows/corp-site-deploy.yml").read_text(encoding="utf-8")

    canonical_vhost = "/etc/nginx/conf.d/xiu-ci.com.conf"
    assert canonical_vhost in updater
    assert canonical_vhost in workflow
    assert "skip conflicting standalone corp vhost" in workflow
    for public_url in (
        "https://xiu-ci.com/",
        "https://xiu-ci.com/developer.html",
        "https://xiu-ci.com/market/download",
        "https://xiu-ci.com/market/",
    ):
        assert public_url in workflow
    assert "developer.html | head -8 | grep -i title || true" not in workflow


def test_corp_site_deploy_publishes_and_verifies_world_will_ticker() -> None:
    updater = (ROOT / "scripts/xcmax-site-auto-update.sh").read_text(encoding="utf-8")
    workflow = (REPO_ROOT / ".github/workflows/corp-site-deploy.yml").read_text(encoding="utf-8")
    homepage = (REPO_ROOT / "成都修茈科技有限公司/index.html").read_text(encoding="utf-8")
    visualization = (REPO_ROOT / "成都修茈科技有限公司/visualization.html").read_text(
        encoding="utf-8"
    )

    assert '"$git_site"/world-will-ticker.js' in updater
    assert '"$git_site"/world-will-ticker.css' in updater
    assert "'成都修茈科技有限公司/world-will-ticker.js'" in workflow
    assert "'成都修茈科技有限公司/world-will-ticker.css'" in workflow
    assert '"${GIT_SITE}/world-will-ticker.js"' in workflow
    assert '"${GIT_SITE}/world-will-ticker.css"' in workflow
    assert "https://xiu-ci.com/world-will-ticker.js" in workflow
    assert "https://xiu-ci.com/world-will-ticker.css" in workflow
    assert "grep -F -q '/api/public/action-board' /tmp/xc-world-will-ticker.js" in workflow
    for page in (homepage, visualization):
        assert 'href="/world-will-ticker.css?v=20261208customer"' in page
        assert 'src="/world-will-ticker.js?v=20261209board1176"' in page
