from __future__ import annotations

import io
import subprocess
import tarfile
from pathlib import Path

import pytest

FHD_ROOT = Path(__file__).resolve().parents[2]
VERIFIER = FHD_ROOT / "scripts/deploy/lib/verify_release_archive.py"
REQUIRED_RUNTIME_MEMBERS = [
    "./.build-identity.json",
    "./requirements-langgraph-runtime.txt",
    "./templates/admin-vue-dist/index.html",
    "./packages/xcagi_langgraph_core/langgraph/graph/state.py",
    "./packages/xcagi_langgraph_checkpoint/langgraph/checkpoint/base/__init__.py",
    "./packages/xcagi_langgraph_checkpoint_backends/checkpoint-sqlite/langgraph/checkpoint/sqlite/__init__.py",
    "./packages/xcagi_langgraph_checkpoint_backends/checkpoint-postgres/langgraph/checkpoint/postgres/__init__.py",
    "./packages/xcagi_langgraph_prebuilt/langgraph/prebuilt/tool_node.py",
    "./packages/xcagi_langgraph_sdk/langgraph_sdk/client.py",
    "./scripts/deploy/xcmax-release-sync.sh",
    "./scripts/deploy/xcmax_release_sync_prune.py",
    "./scripts/deploy/lib/mod_tree_guard.py",
    "./scripts/deploy/lib/verify_release_archive.py",
    "./scripts/deploy/lib/service_quiescence.sh",
    "./scripts/deploy/lib/apply_recovery.sh",
    "./scripts/deploy/lib/version.sh",
    "./scripts/deploy/fhd-load-release-image.sh",
    "./scripts/autonomy/corp_site_health_probe.py",
    "./scripts/autonomy/cvm_autonomy_watcher.py",
    "./scripts/ci/_approval_ledger_client.py",
    "./scripts/ci/_im_notify_client.py",
]


def _write_archive(path: Path, names: list[str]) -> None:
    with tarfile.open(path, mode="w:gz") as archive:
        for name in names:
            payload = name.encode()
            member = tarfile.TarInfo(name)
            member.size = len(payload)
            archive.addfile(member, io.BytesIO(payload))


def _verify(path: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["python3", str(VERIFIER), "--archive", str(path)],
        check=False,
        capture_output=True,
        text=True,
    )


def test_release_archive_accepts_clean_members(tmp_path: Path) -> None:
    archive = tmp_path / "clean.tar.gz"
    _write_archive(
        archive, ["./app/main.py", "./XCAGI/监控/bartender_mapper.py", *REQUIRED_RUNTIME_MEMBERS]
    )

    result = _verify(archive)

    assert result.returncode == 0, result.stderr
    assert '"status": "verified"' in result.stdout


def _write_member_archive(path: Path, members: list[tarfile.TarInfo]) -> None:
    with tarfile.open(path, mode="w:gz") as archive:
        for member in members:
            payload = member.name.encode()
            if member.isfile():
                member.size = len(payload)
                archive.addfile(member, io.BytesIO(payload))
            else:
                archive.addfile(member)


def test_release_archive_rejects_parent_component_alias_even_when_it_stays_in_root(
    tmp_path: Path,
) -> None:
    archive = tmp_path / "path-alias.tar.gz"
    _write_archive(archive, ["./app/file.py", "./app/../app/file.py", *REQUIRED_RUNTIME_MEMBERS])

    result = _verify(archive)

    assert result.returncode == 1
    assert "unsafe member path" in result.stderr


def test_release_archive_rejects_duplicate_normalized_targets(tmp_path: Path) -> None:
    archive = tmp_path / "duplicate-target.tar.gz"
    _write_archive(archive, ["./app/file.py", "app/file.py", *REQUIRED_RUNTIME_MEMBERS])

    result = _verify(archive)

    assert result.returncode == 1
    assert "duplicate member target: app/file.py" in result.stderr


def test_release_archive_rejects_member_through_symlink_parent(tmp_path: Path) -> None:
    archive = tmp_path / "symlink-parent.tar.gz"
    symlink = tarfile.TarInfo("./link")
    symlink.type = tarfile.SYMTYPE
    symlink.linkname = "safe-dir"
    members = [symlink, *[tarfile.TarInfo(name) for name in ("./link/overwrite.py",)]]
    members[-1].size = len(members[-1].name.encode())
    members = [*members, *[tarfile.TarInfo(name) for name in REQUIRED_RUNTIME_MEMBERS]]
    for member in members:
        if member.isfile():
            member.size = len(member.name.encode())
    _write_member_archive(archive, members)

    result = _verify(archive)

    assert result.returncode == 1
    assert "member traverses symlink parent" in result.stderr


@pytest.mark.parametrize("kind", [tarfile.SYMTYPE, tarfile.LNKTYPE])
def test_release_payload_rejects_links_even_to_an_internal_file(tmp_path: Path, kind) -> None:
    archive = tmp_path / "internal-link.tar.gz"
    link = tarfile.TarInfo("./linked")
    link.type, link.linkname = kind, "app/file.py"
    _write_member_archive(archive, [link, *map(tarfile.TarInfo, REQUIRED_RUNTIME_MEMBERS)])
    result = _verify(archive)
    assert result.returncode == 1
    assert "links are forbidden" in result.stderr


@pytest.mark.parametrize("name,kind", [("/", tarfile.DIRTYPE), (".", tarfile.SYMTYPE)])
def test_root_member_cannot_bypass_absolute_path_or_link_checks(tmp_path: Path, name, kind) -> None:
    archive = tmp_path / "root-member.tar.gz"
    root = tarfile.TarInfo(name)
    root.type, root.linkname = kind, "/outside"
    _write_member_archive(archive, [root, *map(tarfile.TarInfo, REQUIRED_RUNTIME_MEMBERS)])
    assert _verify(archive).returncode == 1


def test_every_deployment_tar_extractor_verifies_before_unpacking() -> None:
    apply = (FHD_ROOT / "scripts/deploy/fhd-apply-release.sh").read_text(encoding="utf-8")
    push = (FHD_ROOT / "scripts/deploy/fhd-push-release.sh").read_text(encoding="utf-8")
    staging = (FHD_ROOT / "scripts/deploy/fhd-bootstrap-staging-cvm.sh").read_text(encoding="utf-8")
    workflows = FHD_ROOT.parent / ".github/workflows"
    publish = (workflows / "publish-release.yml").read_text(encoding="utf-8")
    handoff = publish.split("  server-auto-update:", 1)[1]
    assert handoff.index("bash scripts/deploy/fhd-pack-release.sh") < handoff.index(
        "bash scripts/deploy/fhd-push-release.sh"
    )
    assert "tar -x" not in handoff
    fhd_ci = (FHD_ROOT / ".github/workflows/ci-cd.yml").read_text(encoding="utf-8")

    assert apply.index('python3 "$ARCHIVE_VERIFY" --archive "$TARBALL"') < apply.index(
        'tar -xzf "$TARBALL"'
    )
    assert push.index('python3 "$VERIFY" --archive %q') < push.index('tar -xzf %q -C "$BOOTSTRAP"')
    assert staging.index('python3 "$TRUSTED_ARCHIVE_VERIFY" --archive "$TARBALL"') < staging.index(
        'tar -xzf "$TARBALL"'
    )
    # The standalone repo hands the package to the verified push script.
    # A distribution that also ships the legacy controllers must still verify those.
    legacy = workflows / "fhd-deploy.yml"
    if legacy.exists():
        workflow = legacy.read_text(encoding="utf-8")
        assert workflow.index(
            r'python3 "\$TRUSTED_VERIFIER" --archive "\$TARBALL"'
        ) < workflow.index(r'tar -xzf "\$TARBALL"')
    ci_workflows = [fhd_ci]
    legacy_ci = workflows / "fhd-ci-cd.yml"
    if legacy_ci.exists():
        controller = legacy_ci.read_text(encoding="utf-8")
        if "uses: ./.github/workflows/engineering-checks.yml" in controller:
            assert "tar -x" not in controller and "extractall" not in controller
        else:
            ci_workflows.append(controller)
    for ci_workflow in ci_workflows:
        assert ci_workflow.index(
            'python3 scripts/deploy/lib/verify_release_archive.py --archive "$artifact"'
        ) < ci_workflow.index('tar -xzf "$artifact"')
    assert "verifier_source = base64.b64decode(verifier_b64, validate=True)" in push
    assert 'f"{sha}:xc/scripts/deploy/lib/verify_release_archive.py"' in (
        FHD_ROOT / "scripts/deploy/fhd-pack-release.sh"
    ).read_text(encoding="utf-8")


def test_release_archive_rejects_missing_vendored_runtime(tmp_path: Path) -> None:
    archive = tmp_path / "missing-runtime.tar.gz"
    _write_archive(archive, ["./app/main.py", "./templates/admin-vue-dist/index.html"])

    result = _verify(archive)

    assert result.returncode != 0
    assert "missing required runtime members" in result.stderr
    assert "xcagi_langgraph_core" in result.stderr


@pytest.mark.parametrize(
    ("names", "message"),
    [
        (["./app/main.py", "./app/main.py"], "duplicate member"),
        (["./app/._main.py"], "AppleDouble metadata"),
        (["./.env.production"], "environment files"),
        (["./mods/.install-receipts/customer/receipt.json"], "forbidden path component"),
        (["./app/__pycache__/main.pyc"], "forbidden path component"),
        (["./XCAGI/.backups/index.json"], "forbidden path component"),
        (["./XCAGI/.test_db_state.json"], "forbidden path component"),
        (["./app/resources/ai_assistant/商标导出/export.png"], "forbidden path component"),
        (["./XCAGI/监控/window_2.png"], "monitor screenshots are runtime data"),
        (["./XCAGI/监控/window_2.PNG"], "monitor screenshots are runtime data"),
        (["./tools/bartender-monitor/window_2.png"], "monitor screenshots are runtime data"),
        (["../outside.txt"], "unsafe member path"),
    ],
)
def test_release_archive_rejects_unsafe_members(
    tmp_path: Path,
    names: list[str],
    message: str,
) -> None:
    archive = tmp_path / "unsafe.tar.gz"
    _write_archive(archive, names)

    result = _verify(archive)

    assert result.returncode == 1
    assert message in result.stderr


def test_pack_release_invokes_archive_verifier() -> None:
    script = (FHD_ROOT / "scripts/deploy/fhd-pack-release.sh").read_text(encoding="utf-8")

    assert "export COPYFILE_DISABLE=1" in script
    assert 'python3 "$ARCHIVE_VERIFY" --archive "$TARBALL"' in script
    assert '"$SCRIPT_DIR/lib/verify_release_archive.py"' in script
    assert '"archive_verifier_sha256": archive_verify_sha256' in script


def test_pack_excludes_runtime_outputs_and_keeps_monitor_code_and_tutorial(tmp_path: Path) -> None:
    pack = (FHD_ROOT / "scripts/deploy/fhd-pack-release.sh").read_text(encoding="utf-8")
    excludes = pack.split("RSYNC_EXCLUDES=(", 1)[1].split("\n)", 1)[0]
    source, target = tmp_path / "source", tmp_path / "target"
    blocked = [
        "alembic/versions/_archive_pre_baseline_2026_06_22/seed.py",
        "XCAGI/.backups/index.json",
        "XCAGI/.test_db_state.json",
        "XCAGI/监控/window_2.png",
        "app/resources/ai_assistant/商标导出/export.png",
    ]
    allowed = [
        "XCAGI/监控/bartender_mapper.py",
        "templates/admin-vue-dist/tutorial/sample.xlsx",
        "alembic/versions/current.py",
        "config/surface_audit_demo_account.json",
    ]
    for name in blocked + allowed:
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"synthetic test only")
    target.mkdir()
    result = subprocess.run(
        [
            "bash",
            "-c",
            "set -eu\nRSYNC_EXCLUDES=("
            + excludes
            + '\n)\nrsync -a "${RSYNC_EXCLUDES[@]}" "$1/" "$2/"',
            "_",
            str(source),
            str(target),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert {p.relative_to(target).as_posix() for p in target.rglob("*") if p.is_file()} == set(
        allowed
    )


def test_server_release_materializes_admin_employee_packs_in_apply_and_staging(
    tmp_path: Path,
) -> None:
    deploy = FHD_ROOT / "scripts/deploy"
    pack = (deploy / "fhd-pack-release.sh").read_text()
    excludes = pack.split("RSYNC_EXCLUDES=(", 1)[1].split("\n)", 1)[0]
    package_loop = pack.split("\nfor item in app XCAGI", 1)[1].split("\ndone", 1)[0]
    source, stage = (tmp_path / name for name in ("checkout", "artifact"))
    member = Path("mods_admin/_employees/daily-orchestrator/manifest.json")
    (source / member).parent.mkdir(parents=True)
    (source / member).write_text("{}")
    stage.mkdir()
    subprocess.run(
        [
            "bash",
            "-c",
            'set -eu; FHD_ROOT="$1"; STAGING="$2"\nRSYNC_EXCLUDES=('
            + excludes
            + "\n)\n"
            + "for item in app XCAGI"
            + package_loop
            + "\ndone",
            "_",
            str(source),
            str(stage),
        ],
        check=True,
    )
    assert (stage / member).is_file()
    for name in ("fhd-apply-release.sh", "fhd-bootstrap-staging-cvm.sh"):
        destination = tmp_path / name
        destination.mkdir()
        script = (deploy / name).read_text()
        loop = script.split("for item in .build-identity.json")[1:]
        copy_loop = next(
            section.split("\ndone", 1)[0]
            for section in loop
            if 'rsync -a --delete "$TMP/$item" "$DEPLOY_ROOT/"' in section.split("\ndone", 1)[0]
        )
        subprocess.run(
            [
                "bash",
                "-c",
                'set -eu; TMP="$1"; DEPLOY_ROOT="$2"\n'
                + "for item in .build-identity.json"
                + copy_loop
                + "\ndone",
                "_",
                str(stage),
                str(destination),
            ],
            check=True,
        )
        assert (destination / member).read_text() == "{}"
    docker = (FHD_ROOT / "ops/docker/Dockerfile.fhd-api").read_text()
    assert "COPY --chown=appuser:appuser mods_admin /app/mods_admin" in docker
    assert "ENV XCAGI_ADMIN_MODS_ROOT=/app/mods_admin" in docker


def test_pack_release_bundles_immutable_dr_sync_helper() -> None:
    pack = (FHD_ROOT / "scripts/deploy/fhd-pack-release.sh").read_text(encoding="utf-8")
    auto_update = (FHD_ROOT / "scripts/deploy/fhd-auto-update.sh").read_text(encoding="utf-8")

    assert 'DR_RELEASE_SYNC="$REPO_ROOT/ops/dr/xcmax_release_sync.sh"' in pack
    assert 'DR_RELEASE_SYNC_PRUNE="$REPO_ROOT/ops/dr/xcmax_release_sync_prune.py"' in pack
    assert 'cp "$DR_RELEASE_SYNC" "$STAGING/scripts/deploy/xcmax-release-sync.sh"' in pack
    assert (
        'cp "$DR_RELEASE_SYNC_PRUNE" "$STAGING/scripts/deploy/xcmax_release_sync_prune.py"' in pack
    )
    assert 'bundled_sync="$DEPLOY_ROOT/scripts/deploy/xcmax-release-sync.sh"' in auto_update


def test_pack_release_bundles_exact_autonomy_runtime() -> None:
    pack = (FHD_ROOT / "scripts/deploy/fhd-pack-release.sh").read_text(encoding="utf-8")
    apply_release = (FHD_ROOT / "scripts/deploy/fhd-apply-release.sh").read_text(encoding="utf-8")

    assert '"$FHD_ROOT/scripts/autonomy/" "$STAGING/scripts/autonomy/"' in pack
    assert '"$FHD_ROOT/scripts/ci/_approval_ledger_client.py"' in pack
    assert '"$FHD_ROOT/scripts/ci/_im_notify_client.py"' in pack
    assert '"$TMP/scripts/autonomy/" "$DEPLOY_ROOT/scripts/autonomy/"' in apply_release
    assert '"$TMP/scripts/ci/" "$DEPLOY_ROOT/scripts/ci/"' in apply_release
    assert '"$BACKUP/scripts/autonomy/" "$DEPLOY_ROOT/scripts/autonomy/"' in apply_release
    assert '"$BACKUP/scripts/ci/" "$DEPLOY_ROOT/scripts/ci/"' in apply_release


def test_cvm_watcher_uses_only_the_selected_deployment_for_probes() -> None:
    watcher = (FHD_ROOT / ".github/workflows/cvm-autonomy-watcher.yml").read_text(encoding="utf-8")

    assert 'PROBE_ROOT="${PROBE_DEPLOY_ROOT}"' in watcher
    assert watcher.count("PROBE_ROOT=") == 1
    assert (
        'PROBE_SCRIPT="${PROBE_DEPLOY_ROOT}/scripts/autonomy/corp_site_health_probe.py"' in watcher
    )
    assert 'PYTHONPATH="\\$PROBE_ROOT\\${PYTHONPATH:+:\\$PYTHONPATH}"' in watcher
    assert 'WATCHER_ROOT="${DEPLOY_ROOT}"' in watcher
    assert watcher.count("WATCHER_ROOT=") == 1
    assert 'WATCHER_SCRIPT="${DEPLOY_ROOT}/scripts/autonomy/cvm_autonomy_watcher.py"' in watcher
    assert 'PYTHONPATH="\\$WATCHER_ROOT\\${PYTHONPATH:+:\\$PYTHONPATH}"' in watcher


def test_release_archive_rejects_inactive_migration_sources(tmp_path: Path) -> None:
    archive = tmp_path / "inactive-migrations.tar.gz"
    _write_archive(
        archive,
        [*REQUIRED_RUNTIME_MEMBERS, "./alembic/versions/_archive_pre_baseline_2026_06_22/seed.py"],
    )
    result = _verify(archive)
    assert result.returncode == 1
    assert "forbidden path component: _archive_pre_baseline_2026_06_22" in result.stderr


def test_server_repack_time_comes_from_bound_original() -> None:
    import yaml

    workflow = yaml.safe_load(
        (FHD_ROOT.parent / ".github/workflows/publish-release.yml").read_text()
    )
    server = workflow["jobs"]["server-auto-update"]
    assert 240 <= server["timeout-minutes"] <= 360
    source = next(s for s in server["steps"] if s.get("id") == "source")
    assert ".updated_at | fromdateiso8601" in source["run"]
    pack = next(s for s in server["steps"] if "fhd-pack-release.sh" in s.get("run", ""))
    assert pack["env"]["FHD_RELEASE_BUILD_EPOCH"] == "${{ steps.source.outputs.build_epoch }}"
    for step in server["steps"]:
        if "run" in step:
            subprocess.run(["bash", "-n"], input=step["run"], text=True, check=True)


def test_server_repack_reuses_only_the_same_build_and_payload(tmp_path: Path) -> None:
    """Exercise the actual archive, identity, verifier and manifest section with local inputs."""
    import json
    import os
    import sys

    if not sys.platform.startswith("linux"):
        pytest.skip("the production server relay runs on Ubuntu with GNU tar and date")
    pack = (FHD_ROOT / "scripts/deploy/fhd-pack-release.sh").read_text()
    section = pack[pack.index('release_checkout_sha "$FHD_ROOT" "$GIT_SHA" >/dev/null') :]
    section = section[: section.index("deploy_emit pack ok")]
    script = (
        'set -euo pipefail\n. "$FHD_ROOT/scripts/deploy/lib/version.sh"\n'
        'GIT_SHA=$(release_checkout_sha "$FHD_ROOT")\n'
        'ARTIFACT_BASE="example"\nTARBALL="$OUT_DIR/example.tar.gz"\n' + section
    )

    def build(target, epoch, timestamp, changed=False):
        stage = target / "stage"
        stage.mkdir(parents=True)
        names = REQUIRED_RUNTIME_MEMBERS
        for name in names if target.name == "a" else reversed(names):
            path = stage / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"payload")
        if changed:
            (stage / "requirements-langgraph-runtime.txt").write_bytes(b"different")
        for path in [stage, *stage.rglob("*")]:
            os.utime(path, (timestamp, timestamp))
        result = subprocess.run(
            ["bash", "-c", script],
            env={
                "PATH": os.environ["PATH"],
                "FHD_ROOT": str(FHD_ROOT),
                "FHD_RELEASE_BUILD_EPOCH": epoch,
                "OUT_DIR": str(target),
                "STAGING": str(stage),
                "ARCHIVE_VERIFY": str(VERIFIER),
                "ARCHIVE_VERIFY_SHA256": "b" * 64,
                "ADMIN_CONSOLE_SHA256": "c" * 64,
                "CHANNEL": "stable",
                "VERSION": "1.0.0.0",
            },
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode:
            return result
        manifest = json.loads((target / "fhd-manifest.json").read_text())
        archive = target / manifest["artifact"]
        with tarfile.open(archive, "r:gz") as bundle:
            identity = json.load(bundle.extractfile("./.build-identity.json"))
        assert manifest["built_at"] == identity["built_at"]
        return manifest, archive.read_bytes()

    first = build(tmp_path / "a", "1780000000", 1780000000)
    retry = build(tmp_path / "b", "1780000000", 1780086400)
    assert isinstance(first, tuple) and isinstance(retry, tuple)
    assert first[0] == retry[0]
    assert first[1] == retry[1]
    assert first[0]["built_at"] == "2026-05-28T20:26:40Z"
    # Resume the actual partial byte stream, then check the whole archive.
    partial = tmp_path / "payload.part"
    offset = len(first[1]) // 2
    partial.write_bytes(first[1][:offset])
    transferred = subprocess.run(
        [
            "rsync",
            "--archive",
            "--partial",
            "--append-verify",
            "--stats",
            "--no-human-readable",
            str(tmp_path / "b" / retry[0]["artifact"]),
            str(partial),
        ],
        env={**os.environ, "LC_ALL": "C"},
        capture_output=True,
        text=True,
        check=True,
    )
    assert partial.read_bytes() == first[1]
    assert f"Literal data: {len(first[1]) - offset} bytes" in transferred.stdout
    for alternative in (
        build(tmp_path / "c", "1780000001", 1780086400),
        build(tmp_path / "d", "1780000000", 1780086400, changed=True),
    ):
        assert alternative[0]["sha256"] != first[0]["sha256"]
        assert alternative[0]["artifact"] != first[0]["artifact"]
    assert build(tmp_path / "invalid", "not-a-timestamp", 1780000000).returncode != 0
