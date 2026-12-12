import hashlib
import json
import os
import runpy
import subprocess
import sys
import tomllib
from pathlib import Path
from types import ModuleType

import pytest
import yaml
from packaging.requirements import Requirement

from tests.public_site_contract import contract_workflow

FHD_ROOT = Path(__file__).resolve().parents[2]
REPO_ROOT = FHD_ROOT.parent


def _run_bash(*args: str, env: dict[str, str], cwd: Path | None = None):
    return subprocess.run(
        ["bash", *args],
        cwd=cwd,
        env={**os.environ, **env},
        check=False,
        capture_output=True,
        text=True,
    )


def _tarball_release(tmp_path: Path, git_sha: str, **metadata: str):
    out_dir = tmp_path / "dist"
    out_dir.mkdir()
    artifact = out_dir / "fhd-full-1.0.0.0-test.tar.gz"
    artifact.write_bytes(b"server-release")
    artifact_sha = hashlib.sha256(artifact.read_bytes()).hexdigest()
    manifest = {
        "artifact": artifact.name,
        "sha256": artifact_sha,
        "version": "1.0.0.0",
        "git_sha": git_sha,
        "deploy_mode": "tarball",
        "admin_console_sha256": "a" * 64,
        "archive_verifier_sha256": hashlib.sha256(b"# reviewed fixture\n").hexdigest(),
        **metadata,
    }
    (out_dir / "fhd-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return out_dir, artifact, artifact_sha


def test_server_release_checkout_identity_uses_head_and_rejects_old_sha(tmp_path: Path) -> None:
    root = tmp_path / "checkout"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    for message in ("old", "current"):
        subprocess.run(
            ["git", "-C", str(root), "-c", "user.name=Test", "-c",
             "user.email=test@example.invalid", "commit", "-q", "--allow-empty", "-m", message],
            check=True,
        )

    def rev(ref: str) -> str:
        return subprocess.check_output(
            ["git", "-C", str(root), "rev-parse", ref], text=True
        ).strip()

    old, current = rev("HEAD^"), rev("HEAD")
    script = FHD_ROOT / "scripts/deploy/lib/version.sh"
    for expected in ("", "local", current):
        result = _run_bash(
            "-c", 'source "$1"; release_checkout_sha "$2" "$3"',
            "test", str(script), str(root), expected, env={},
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == current
    result = _run_bash(
        "-c", 'source "$1"; release_checkout_sha "$2" "$3"',
        "test", str(script), str(root), old, env={},
    )
    assert result.returncode != 0
    assert "differs from checked-out Git HEAD" in result.stderr


def test_server_release_bundles_and_bootstraps_vendored_langgraph() -> None:
    pack = (FHD_ROOT / "scripts/deploy/fhd-pack-release.sh").read_text(encoding="utf-8")
    apply = (FHD_ROOT / "scripts/deploy/fhd-apply-release.sh").read_text(encoding="utf-8")

    for package in (
        "xcagi_langgraph_core",
        "xcagi_langgraph_checkpoint",
        "xcagi_langgraph_checkpoint_backends/checkpoint-sqlite",
        "xcagi_langgraph_checkpoint_backends/checkpoint-postgres",
        "xcagi_langgraph_prebuilt",
        "xcagi_langgraph_sdk",
    ):
        assert package in pack
        assert package in apply

    assert "requirements-langgraph-runtime.txt" in pack
    assert "requirements-langgraph-runtime.txt" in apply
    assert "xcagi_vendored_langgraph.pth" in apply and "_xcagi_root=next" in apply
    assert "assert_vendored_sources" in apply
    assert "from app.infrastructure.xiaox.launcher import verify_installation" in apply
    assert "assert_vendored_sources()\nverify_installation()" in apply
    assert "FHD_SERVICE_PYTHON" in apply


@pytest.mark.parametrize(
    "name", ["jsonschema", "referencing", "openai-codex", "openai-codex-cli-bin"]
)
def test_tarball_forced_runtime_pins_required_dependencies(name: str) -> None:
    requirements = {
        item.name: item
        for line in (FHD_ROOT / "ops/deploy/requirements-langgraph-runtime.txt")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip() and not line.lstrip().startswith("#")
        for item in [Requirement(line)]
    }
    lock = tomllib.loads((FHD_ROOT / "uv.lock").read_text(encoding="utf-8"))
    locked_versions = {item["version"] for item in lock["package"] if item["name"] == name}
    assert len(locked_versions) == 1
    assert str(requirements[name].specifier) == f"=={locked_versions.pop()}"


@pytest.mark.parametrize("name", ["openai-codex", "openai-codex-cli-bin"])
def test_codex_executor_is_required_by_standard_installers(name: str) -> None:
    project = tomllib.loads((FHD_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    base = {item.name: item for item in map(Requirement, project["dependencies"])}
    assert str(base[name].specifier) == "==0.171.0"
    server = {
        item.name: item
        for item in map(Requirement, project["optional-dependencies"]["server-api"])
    }
    assert server[name].specifier == base[name].specifier
    for manifest in (
        "requirements.txt",
        "requirements-server-api.txt",
        "ops/deploy/requirements-server-api.lock.txt",
    ):
        pins = {
            item.name: item
            for line in (FHD_ROOT / manifest).read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.startswith(("#", "-"))
            for item in [Requirement(line)]
        }
        assert pins[name].specifier == base[name].specifier


@pytest.mark.parametrize("mode", ["installed", "sdk", "cli_package", "executable", "missing"])
def test_tarball_codex_probe_rejects_unusable_runtime(monkeypatch, tmp_path, mode: str) -> None:
    import importlib.metadata

    import codex_cli_bin
    import openai_codex

    source = (FHD_ROOT / "scripts/deploy/fhd-apply-release.sh").read_text(encoding="utf-8")
    probe = source.split('PYTHONPATH="$DEPLOY_ROOT" "$service_python" - <<\'PY\'\n', 1)[1]
    probe = probe.split("\nPY", 1)[0]
    # LangGraph provenance has its own suite; execute the exact deployment
    # Codex check against real installed metadata and the packaged executable.
    provenance = ModuleType("app.infrastructure.workflow.langgraph_assert")
    provenance.assert_vendored_sources = lambda: None
    monkeypatch.setitem(sys.modules, provenance.__name__, provenance)
    if mode == "sdk":
        monkeypatch.setattr(openai_codex, "__version__", "0.170.0")
    elif mode == "cli_package":
        monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.170.0")
    elif mode in {"executable", "missing"}:
        binary = Path(sys.executable) if mode == "executable" else tmp_path / "missing-codex"
        monkeypatch.setattr(codex_cli_bin, "bundled_codex_path", lambda: binary)

    # Run the extracted release probe as a real Python file in this process, so
    # patched SDK metadata and executable paths match the deployment check.
    probe_path = tmp_path / "fhd-apply-release-codex-probe.py"
    probe_path.write_text(probe + "\n", encoding="utf-8")
    if mode == "installed":
        runpy.run_path(str(probe_path))
    else:
        with pytest.raises(FileNotFoundError if mode == "missing" else RuntimeError):
            runpy.run_path(str(probe_path))


def test_server_release_archive_strips_macos_extended_attributes() -> None:
    pack = (FHD_ROOT / "scripts/deploy/fhd-pack-release.sh").read_text(encoding="utf-8")

    assert "tar --no-xattrs" in pack
    assert "TAR_XATTR_ARGS+=(--no-xattrs)" in pack
    assert 'COPYFILE_DISABLE=1 tar "${TAR_XATTR_ARGS[@]}"' in pack


def test_normal_cvm_release_skips_optional_image_archive() -> None:
    script = (FHD_ROOT / "scripts/deploy/fhd-push-release.sh").read_text(encoding="utf-8")

    assert 'PUSH_IMAGE_TAR="${FHD_PUSH_IMAGE_TAR:-auto}"' in script
    assert '"${DEPLOY_MODE:-tarball}" == "image"' in script
    assert '[[ -f "$IMAGE_TAR" && "$PUSH_IMAGE_TAR" == "1" ]]' in script
    assert 'deploy_emit push skipped "artifact=fhd-api-image.tar.gz reason=optional"' in script


def test_cvm_upload_prefers_resumable_rsync_and_retains_partial() -> None:
    script = (FHD_ROOT / "scripts/deploy/fhd-push-release.sh").read_text(encoding="utf-8")

    assert 'rsync_resume_flag="--append"' in script
    assert 'rsync_resume_flag="--append-verify"' in script
    assert 'rsync --archive --partial "$rsync_resume_flag" --timeout=180' in script
    assert 'transfer_mode="rsync"' in script
    assert "partial retained" in script
    assert "RSYNC_SHELL" in script


@pytest.fixture
def transport(tmp_path: Path, monkeypatch) -> Path:
    mock_bin = tmp_path / "bin"
    mock_bin.mkdir()
    calls = tmp_path / "commands"
    ssh_body = """cmd=${!#}
case "$cmd" in
  *FHD_EXPECTED_RELEASE_SHA=*) exit "${APPLY_EXIT_CODE:-0}" ;;
  *curl*)
    attempts=$(cat "$HEALTH_ATTEMPTS" 2>/dev/null || printf '0')
    attempts=$((attempts + 1))
    printf '%s' "$attempts" > "$HEALTH_ATTEMPTS"
    if [ "$attempts" -lt 2 ]; then exit 1; fi
    printf '%s\\n' "$HEALTH_PAYLOAD" ;;
  *CHECK_IMMUTABLE*) printf 'MISSING\\n' ;;
  *REMOTE_SZ*) printf 'OK_MOVED\\n' ;;
esac
"""
    for name in ("scp", "rsync", "ssh"):
        executable = mock_bin / name
        executable.write_text(
            '#!/usr/bin/env bash\nprintf "%s %s\\n" "$0" "$*" >> "$DEPLOY_COMMANDS"\n'
            + (ssh_body if name == "ssh" else "")
        )
        executable.chmod(0o755)
    # Transport tests isolate Git/source attestation; the bootstrap tests exercise real Git.
    git = mock_bin / "git"
    git.write_text("#!/bin/sh\ncase \"$*\" in *show*) printf '# reviewed fixture\\n';; esac\n")
    git.chmod(0o755)
    for key, value in {
        "PATH": f"{mock_bin}:{os.environ['PATH']}",
        "DEPLOY_COMMANDS": str(calls),
        "HEALTH_ATTEMPTS": str(tmp_path / "health-attempts"),
        "FHD_SKIP_PACK": "1",
        "FHD_PUSH_HOST": "example.invalid",
        "FHD_PUSH_IMAGE_TAR": "0",
        "FHD_PUSH_APPLY_NOW": "0",
    }.items():
        monkeypatch.setenv(key, value)
    return calls


@pytest.mark.parametrize(
    "preserve,apply,code", [("0", "0", 0), ("1", "0", 64), ("invalid", "1", 64)]
)
def test_tarball_push_does_not_scp_optional_image_archive(
    tmp_path: Path, transport: Path, preserve: str, apply: str, code: int
) -> None:
    out_dir, artifact, _ = _tarball_release(tmp_path, "a" * 40)
    (out_dir / "fhd-api-image.tar.gz").write_bytes(b"optional-image")
    result = _run_bash(
        str(FHD_ROOT / "scripts/deploy/fhd-push-release.sh"),
        cwd=FHD_ROOT,
        env={
            "FHD_RELEASE_OUT_DIR": str(out_dir),
            "XCMAX_PRESERVE_RELEASE_HISTORY": preserve,
            "FHD_PUSH_APPLY_NOW": apply,
        },
    )
    assert result.returncode == code, result.stderr
    if code:
        assert not transport.exists()
        return
    call_log = transport.read_text()
    assert artifact.name in call_log
    assert "fhd-manifest.json" in call_log
    assert "fhd-api-image.tar.gz" not in call_log
    assert "跳过可选镜像归档" in result.stdout


def test_server_release_is_retained_by_version_and_full_sha_before_pointer_switch() -> None:
    script = (FHD_ROOT / "scripts/deploy/fhd-push-release.sh").read_text(encoding="utf-8")

    assert "/var/www/update/releases/builds/${VERSION}/${GIT_SHA}/server" in script
    assert 'atomic_upload "$TARBALL" "${IMMUTABLE_REMOTE_DIR}/${ARTIFACT}"' in script
    assert 'atomic_upload "$MANIFEST" "${IMMUTABLE_REMOTE_DIR}/${IMMUTABLE_MANIFEST_NAME}"' in script
    assert (
        'names = [artifact] + (["fhd-api-image.tar.gz"] if image == "1" else []) + ["fhd-manifest.json"]'
        in script
    )
    assert script.index('atomic_upload "$MANIFEST"') < script.index("def bootstrap_promote(")


def test_server_release_names_are_content_addressed() -> None:
    pack = (FHD_ROOT / "scripts/deploy/fhd-pack-release.sh").read_text(encoding="utf-8")
    push = (FHD_ROOT / "scripts/deploy/fhd-push-release.sh").read_text(encoding="utf-8")

    # A rebuilt candidate for one source must not collide with the immutable
    # original that an earlier attempt already uploaded under the same name.
    assert 'ARTIFACT_BASE="fhd-full-${VERSION}-${GIT_SHORT}"' in pack
    assert 'ARTIFACT="${ARTIFACT_BASE}-${SHA256:0:12}.tar.gz"' in pack
    assert 'mv "$TARBALL" "$OUT_DIR/$ARTIFACT"' in pack
    assert 'IMMUTABLE_MANIFEST_NAME="fhd-manifest.${MANIFEST_SHA256:0:12}.json"' in push
    assert 'not re.fullmatch(r"fhd-manifest\\.[0-9a-f]{12}\\.json", manifest_name)' in push
    assert "manifest_path = immutable / manifest_name" in push


@pytest.mark.parametrize("preserve", ["0", "1"])
@pytest.mark.parametrize("wrong_field", ["", "git_sha", "artifact_sha256", "admin_console_sha256", "runtime_blocker", "missing_runtime"])
def test_tarball_apply_ignores_optional_image_digest_but_verifies_artifact(
    tmp_path: Path,
    preserve: str,
    transport: Path,
    wrong_field: str,
) -> None:
    out_dir, _, artifact_sha = _tarball_release(
        tmp_path,
        "b" * 40,
        image="ghcr.io/example/fhd-api",
        image_digest="sha256:" + "c" * 64,
        admin_console_sha256="d" * 64,
    )

    health_payload = json.dumps(
        {
            "status": "healthy",
            "runtime": {"status": "healthy", "blockers": []},
            "build": {
                "git_sha": "b" * 40,
                "artifact_sha256": artifact_sha,
                "admin_console_sha256": "d" * 64,
            }
        }
    )
    if wrong_field:
        payload = json.loads(health_payload)
        if wrong_field == "runtime_blocker":
            payload["runtime"]["blockers"] = [{"required": True}]
        elif wrong_field == "missing_runtime":
            del payload["runtime"]
        else:
            payload["build"][wrong_field] = "e" * len(payload["build"][wrong_field])
        health_payload = json.dumps(payload)
    health_attempts = tmp_path / "health-attempts"

    result = _run_bash(
        str(FHD_ROOT / "scripts/deploy/fhd-push-release.sh"),
        cwd=FHD_ROOT,
        env={
            "HEALTH_PAYLOAD": health_payload,
            "HEALTH_ATTEMPTS": str(health_attempts),
            "XCMAX_PRESERVE_RELEASE_HISTORY": preserve,
            "FHD_RELEASE_OUT_DIR": str(out_dir),
            "FHD_PUSH_APPLY_NOW": "1",
            "FHD_PUSH_HEALTH_RETRIES": "3",
            "FHD_PUSH_HEALTH_INTERVAL": "0",
        },
    )

    if wrong_field:
        assert result.returncode != 0
        assert "prune_release_cache.py" not in transport.read_text()
        assert "远端已应用并通过" not in result.stdout
        return
    assert result.returncode == 0, result.stderr
    assert health_attempts.read_text(encoding="utf-8") == "2"
    assert '"git_sha": "' + "b" * 40 in result.stdout
    assert "image digest mismatch" not in result.stderr
    commands = transport.read_text()
    assert f"XCMAX_PRESERVE_RELEASE_HISTORY={preserve}" in commands
    assert ("prune_release_cache.py" in commands) == (preserve == "0")


@pytest.mark.parametrize("reachable", [False, True])
def test_failed_activation_reads_current_identity_once_without_retrying_apply(
    tmp_path: Path, transport: Path, reachable: bool
) -> None:
    out, _, _ = _tarball_release(tmp_path, "b" * 40)
    attempts = tmp_path / "health-attempts"
    attempts.write_text("1" if reachable else "0")
    # Health may come from a restored release, or from a candidate whose
    # activation response was lost. Neither proves a successful deployment.
    result = _run_bash(
        str(FHD_ROOT / "scripts/deploy/fhd-push-release.sh"),
        cwd=FHD_ROOT,
        env={
            "APPLY_EXIT_CODE": "1",
            "FHD_RELEASE_OUT_DIR": str(out),
            "FHD_PUSH_APPLY_NOW": "1",
            "HEALTH_PAYLOAD": json.dumps({
                "status": "healthy", "build": {"git_sha": "a" * 40}, "details": "PRIVATE"
            }),
        },
    )
    assert result.returncode != 0
    assert "PRIVATE" not in result.stdout + result.stderr
    commands = transport.read_text()
    assert commands.count("FHD_EXPECTED_RELEASE_SHA=") == commands.count("curl --noproxy") == 1
    assert "prune_release_cache.py" not in commands
    prefix = "[production-diagnostic] "
    diagnostic, = [json.loads(line[len(prefix):]) for line in result.stdout.splitlines()
                   if line.startswith(prefix)]
    assert diagnostic["phase"] == "apply_failed"
    assert diagnostic["probe"] == ("received" if reachable else "unavailable")
    assert diagnostic["sha_match"] is (False if reachable else None)


@pytest.mark.parametrize("preserve", ["0", "1"])
def test_tarball_backup_history_retention(tmp_path: Path, preserve: str) -> None:
    for name in ("pre-20261018-000000", "pre-20261019-000000", "pre-20261020-000000"):
        (tmp_path / name).mkdir()
    source = (FHD_ROOT / "scripts/deploy/fhd-apply-release.sh").read_text()
    start = source.index('if [[ "${XCMAX_PRESERVE_RELEASE_HISTORY:-0}" != 1 ]]; then')
    block = source[start : source.index("\nrollback_from_backup()", start)]
    result = _run_bash(
        "-c",
        "log() { :; }; " + block,
        env={
            "BACKUP_ROOT": str(tmp_path),
            "SCRIPT_DIR": str(FHD_ROOT / "scripts/deploy"),
            "FHD_BACKUP_RETAIN": "2",
            "XCMAX_PRESERVE_RELEASE_HISTORY": preserve,
        },
    )
    assert result.returncode == 0, result.stderr
    assert len(list(tmp_path.iterdir())) == (3 if preserve == "1" else 2)


def test_release_identity_verifier_requires_artifact_when_supplied() -> None:
    verifier = FHD_ROOT / "scripts/deploy/lib/verify_release_identity.sh"
    payload = json.dumps(
        {
            "build": {
                "artifact_sha256": "a" * 64,
                "git_sha": "b" * 40,
                "image_digest": "sha256:" + "c" * 64,
            }
        }
    )
    command = (
        f"source {verifier!s}; "
        'verify_release_identity_payload "$PAYLOAD" '
        f"{'b' * 40} sha256:{'c' * 64} {'a' * 64}"
    )
    passed = _run_bash("-c", command, env={"PAYLOAD": payload})
    failed = _run_bash("-c", command.replace("a" * 64, "d" * 64), env={"PAYLOAD": payload})

    assert passed.returncode == 0, passed.stderr
    assert failed.returncode != 0
    assert "artifact SHA256 mismatch" in failed.stderr


def test_ci_requires_explicit_manual_opt_in_for_image_archive() -> None:
    source = (FHD_ROOT / ".github/workflows/ci-cd.yml").read_text(encoding="utf-8")
    published = contract_workflow(REPO_ROOT, ".github/workflows/fhd-ci-cd.yml").read_text(encoding="utf-8")

    for workflow in (source, published):
        assert "Stamp production environment approval into manifest" not in workflow
        assert "Could not resolve the production environment reviewer" not in workflow
        assert "autonomy_approval" not in workflow
        assert "\n    environment:" not in workflow
        assert "push_image_tar:" in workflow
        assert (
            "group: cvm-push-release-${{ github.event_name == 'workflow_dispatch' "
            "&& inputs.release_channel || (contains(github.ref, '-rc') "
            "&& 'staging' || 'stable') }}"
        ) in workflow
        assert "cancel-in-progress: false" in workflow
        assert (
            "FHD_PUSH_IMAGE_TAR: ${{ github.event_name == 'workflow_dispatch' "
            "&& inputs.push_image_tar && '1' || '0' }}"
        ) in workflow
        assert "FHD_PUSH_APPLY_NOW:" in workflow
        assert "== 'staging' && '1' || '0'" in workflow
        assert 'FHD_CVM_PUSH_TIMEOUT: "75m"' in workflow
        assert "timeout-minutes: 90" in workflow
        assert "security_scan_run_id:" in workflow
        assert "previous_security_scan_run_id:" in workflow
        assert "verify_security_scan_pair.py" in workflow
        assert "inputs.release_channel == 'stable'" in workflow
        cvm_job = str(yaml.safe_load(workflow)["jobs"]["cvm-push-release"])
        assert "startsWith(github.ref, 'refs/tags/xc/v')" not in cvm_job


@pytest.mark.parametrize(
    "overrides,valid",
    [
        ({}, True),
        ({"RELEASE_SHA": ""}, False),
        ({"RELEASE_SHA": "main"}, False),
        ({"RELEASE_SHA": "A" * 40}, False),
        ({"RELEASE_SHA": "a" * 39}, False),
        ({"CURRENT_SECURITY_SCAN_RUN_ID": ""}, False),
        ({"PREVIOUS_SECURITY_SCAN_RUN_ID": ""}, False),
        ({"CURRENT_SECURITY_SCAN_RUN_ID": "0"}, False),
        ({"PREVIOUS_SECURITY_SCAN_RUN_ID": "-1"}, False),
        ({"CURRENT_SECURITY_SCAN_RUN_ID": "123; exit 0"}, False),
        ({"RELEASE_CHANNEL": ""}, False),
        ({"RELEASE_CHANNEL": "preview"}, False),
        (
            {
                "RELEASE_CHANNEL": "staging",
                "CURRENT_SECURITY_SCAN_RUN_ID": "",
                "PREVIOUS_SECURITY_SCAN_RUN_ID": "",
            },
            True,
        ),
        ({"RELEASE_CHANNEL": "staging", "RELEASE_SHA": ""}, False),
    ],
)
def test_cvm_inputs_fail_before_checkout_and_expensive_jobs(tmp_path, overrides, valid):
    for path in (
        FHD_ROOT / ".github/workflows/ci-cd.yml",
        contract_workflow(REPO_ROOT, ".github/workflows/fhd-ci-cd.yml"),
    ):
        jobs = yaml.safe_load(path.read_text())["jobs"]
        step = jobs["guard-temp-scripts"]["steps"][0]
        assert step["name"] == "Validate explicit CVM release inputs"
        assert (
            step["if"] == "github.event_name == 'workflow_dispatch' && inputs.push_to_cvm == true"
        )
        assert step["working-directory"] == "."
        assert "guard-temp-scripts" in jobs["backend-test"]["needs"]
        result = _run_bash(
            "-c",
            step["run"],
            cwd=tmp_path,
            env={
                "RELEASE_SHA": "a" * 40,
                "RELEASE_CHANNEL": "stable",
                "CURRENT_SECURITY_SCAN_RUN_ID": "123",
                "PREVIOUS_SECURITY_SCAN_RUN_ID": "123",
                **overrides,
            },
        )
        assert (result.returncode == 0) is valid, result.stdout + result.stderr
        if not valid:
            assert "::error::" in result.stdout


def test_cvm_release_does_not_dispatch_the_retired_evolution_orchestrator() -> None:
    source = yaml.safe_load((FHD_ROOT / ".github/workflows/ci-cd.yml").read_text(encoding="utf-8"))
    published = yaml.safe_load(
        contract_workflow(REPO_ROOT, ".github/workflows/fhd-ci-cd.yml").read_text(encoding="utf-8")
    )

    for workflow in (source, published):
        events = workflow.get("on", workflow.get(True))
        assert "dispatch_evolution" not in events["workflow_dispatch"]["inputs"]
        assert "dispatch-evolution-after-cvm" not in workflow["jobs"]
        assert "evolution-orchestrator" not in str(workflow["jobs"])
    assert not (FHD_ROOT / ".github/workflows/evolution-orchestrator.yml").exists()
    assert not (contract_workflow(REPO_ROOT, ".github/workflows/fhd-evolution-orchestrator.yml")).exists()


def test_autonomous_ci_workflows_have_no_environment_approval_gate() -> None:
    workflow_paths = [
        contract_workflow(REPO_ROOT, ".github/workflows/fhd-ci-cd.yml"),
        contract_workflow(REPO_ROOT, ".github/workflows/fhd-employee-smoke-gate.yml"),
        contract_workflow(REPO_ROOT, ".github/workflows/fhd-release-gate-ci.yml"),
        contract_workflow(REPO_ROOT, ".github/workflows/modstore-prod-deploy.yml"),
        FHD_ROOT / ".github/workflows/ci-cd.yml",
        FHD_ROOT / ".github/workflows/employee-smoke-gate.yml",
        FHD_ROOT / ".github/workflows/release-gate-ci.yml",
    ]

    for path in workflow_paths:
        workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
        for job_name, job in (workflow.get("jobs") or {}).items():
            assert "environment" not in job, f"{path}:{job_name} still has an approval gate"


def test_deploy_validates_autonomy_without_rewriting_server_configuration(
    tmp_path: Path,
) -> None:
    workflow = yaml.safe_load(contract_workflow(REPO_ROOT, ".github/workflows/fhd-deploy.yml").read_text())
    events = workflow.get("on", workflow.get(True))
    preserve = events["workflow_dispatch"]["inputs"]["preserve_release_history"]
    assert (preserve["type"], preserve["default"]) == ("boolean", False)
    steps = workflow["jobs"]["cvm-rolling"]["steps"]
    apply = next(s for s in steps if s["name"] == "SSH rolling restart / apply")
    assert apply["env"]["PRESERVE_RELEASE_HISTORY"] == (
        "${{ inputs.preserve_release_history && '1' || '0' }}"
    )
    assert (
        'case "${PRESERVE_RELEASE_HISTORY}" in 0|1) export XCMAX_PRESERVE_RELEASE_HISTORY='
        in apply["run"]
    )
    assert 'export FHD_AUTO_UPDATE_LOCK_WAIT_SECONDS="360"' in apply["run"]
    updater = (FHD_ROOT / "scripts/deploy/fhd-auto-update.sh").read_text()
    assert 'case "${XCMAX_PRESERVE_RELEASE_HISTORY:-0}" in 0|1)' in updater
    assert '"XCMAX_PRESERVE_RELEASE_HISTORY=${XCMAX_PRESERVE_RELEASE_HISTORY:-0}"' in updater
    assert 'if XCMAX_PRESERVE_RELEASE_HISTORY="${XCMAX_PRESERVE_RELEASE_HISTORY:-0}"' in updater
    check = next(
        s for s in steps if s["name"] == "Validate existing autonomy runtime configuration"
    )
    assert "production" in check["if"] and "apply-latest" in check["if"]
    remote = tmp_path / "fhd-full.env"
    original = (
        "AUTONOMY_WEBHOOK_TOKEN=server-only\nXCAGI_AUTONOMY_MEDIUM_RISK_POLICY=require_human\n"
    )
    remote.write_text(original)
    for name, body in {
        "ssh": 'bash -c "${@: -1}"',
        "systemctl": 'test "$*" = "is-active --quiet fhd-full.service"',
        "curl": 'exit "${HEALTH_EXIT:-0}"',
    }.items():
        executable = tmp_path / name
        executable.write_text("#!/bin/bash\n" + body + "\n")
        executable.chmod(0o700)
    script = check["run"].replace("/root/fhd-full.env", str(remote))
    env = {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "RUNNER_TEMP": str(tmp_path),
        "FHD_PUSH_SSH_KEY_RAW": "test-only",
        "AUTONOMY_WEBHOOK_TOKEN": "callback-only",
    }
    for token, health, expected in (
        ("callback-only", "0", 0),
        ("", "0", 1),
        ("callback-only", "1", 1),
    ):
        result = _run_bash(
            "-c",
            script,
            env={**env, "AUTONOMY_WEBHOOK_TOKEN": token, "HEALTH_EXIT": health},
        )
        assert result.returncode == expected
        assert remote.read_text() == original
        assert "server-only" not in result.stdout + result.stderr
    remote.unlink()
    assert _run_bash("-c", script, env=env).returncode != 0
    assert steps.index(check) < next(
        i
        for i, s in enumerate(steps)
        if s["name"] == "Authorize exact production release in autonomy ledger"
    )


def test_production_deploy_requires_human_environment_approval() -> None:
    deploy = contract_workflow(REPO_ROOT, ".github/workflows/fhd-deploy.yml").read_text(encoding="utf-8")
    assert "release_sha:" in deploy
    assert "security_scan_run_id:" in deploy
    assert "previous_security_scan_run_id:" in deploy
    assert "ref: ${{ inputs.release_sha }}" in deploy
    assert "verify_security_scan_pair.py" in deploy
    assert 'if [ "${ACTION_ID}" != "release:${RELEASE_SHA}" ]' in deploy
    assert "report-autonomy-failure:" in deploy
    assert "needs: cvm-rolling" in deploy
    assert "needs['cvm-rolling'].result != 'success'" in deploy
    assert 'decision="execution_failed"' in deploy
    assert "Autonomy action was already terminal" in deploy
    assert "\n    environment:\n      name: ${{ inputs.environment }}" in deploy
    assert "actions/runs/${GITHUB_RUN_ID}/approvals" not in deploy
    assert "Resume approved autonomy action" not in deploy
    assert "XCAGI_AUTONOMY_MEDIUM_RISK_POLICY=auto_approve" not in deploy
    assert "Authorize exact production release in autonomy ledger" in deploy
    assert "action_id=release:<40-char git sha>" in deploy
    assert 'decision:"approved",defer_execution:true' in deploy
    assert 'approval_source": "autonomy_approval_ledger"' not in deploy
    assert "fhd-deploy-bootstrap" in deploy
    assert 'tar -xzf "\\$TARBALL"' in deploy
    assert 'AUTO="\\$BOOTSTRAP/scripts/deploy/fhd-auto-update.sh"' in deploy
    assert 'export FHD_AUTO_UPDATE_LOCK_WAIT_SECONDS="360"' in deploy
    assert 'DEPLOYED_SHA="\\$(cat "${DEPLOY_ROOT}/.deploy-git-sha"' in deploy
    assert "Health SHA not converged" in deploy


def _merged_maintenance_receipt(sha=None, **flags):
    return {"result": {
        "status": "completed_merged",
        "run_id": "original-run",
        "policy_decision": {
            "action": "auto_merged_low_risk",
            "merge_result": {"ok": True, "merge_commit_sha": sha, **flags},
        },
    }}


@pytest.mark.parametrize(
    "mode,payload,outcome,code,run_id",
    [
        ("lost", None, "unconfirmed", 3, ""),
        ("wrong_sha", None, "identity_failed", 6, ""),
        ("malformed", [], "unconfirmed", 3, ""),
        ("partial", {"status": "completed", "run_id": "saved"}, "unconfirmed", 3, "saved"),
        ("http_error", {"status": "completed", "run_id": "saved"}, "unconfirmed", 3, "saved"),
        ("control_chars", {"status": "completed", "run_id": "原\x00件\n"}, "completed", 0, "原\x00件\n"),
        ("flat", {"status": "completed", "run_id": "r"}, "completed", 0, "r"),
        ("wrapped", {"ok": True, "result": {"status": "completed", "run_id": "r"}}, "completed", 0, "r"),
        ("requested", {"status": "completed_merge_requested", "run_id": "r"}, "unconfirmed", 3, "r"),
        ("held", {"status": "completed_held_for_remediation", "run_id": "r"}, "unconfirmed", 3, "r"),
        ("denied", {"ok": False, "result": {"status": "completed", "run_id": "r"}}, "unconfirmed", 3, "r"),
        ("failed", {"status": "completed", "success": False, "run_id": "r"}, "unconfirmed", 3, "r"),
        ("numeric_id", {"status": "completed", "run_id": 7}, "unconfirmed", 3, ""),
        ("blank_id", {"status": "completed", "run_id": "   "}, "unconfirmed", 3, ""),
        ("no_policy", {"status": "completed_merged", "run_id": "r"}, "unconfirmed", 3, "r"),
        ("sha1", _merged_maintenance_receipt("a" * 40), "completed", 0, "original-run"),
        ("sha256", _merged_maintenance_receipt("a" * 64), "completed", 0, "original-run"),
        ("zero_sha", _merged_maintenance_receipt("0" * 40), "unconfirmed", 3, "original-run"),
        ("invalid_sha", _merged_maintenance_receipt("unknown"), "unconfirmed", 3, "original-run"),
        ("merge_requested", _merged_maintenance_receipt("a" * 40, merge_requested=True),
         "unconfirmed", 3, "original-run"),
    ],
)
def test_forced_self_maintenance_uses_one_verified_service(tmp_path, mode, payload, outcome, code, run_id):
    from tempfile import NamedTemporaryFile

    from app.fastapi_routes.admin_control.maintenance import _confirmed_run

    assert _confirmed_run(payload) is (outcome == "completed" or mode in {"partial", "http_error"})
    sha = "a" * 40
    manifest = tmp_path / "release.json"
    manifest.write_text(json.dumps({"git_sha": sha}))
    calls = tmp_path / "requests.jsonl"
    curl = tmp_path / "curl"
    curl.write_text(
        """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
url = next(arg for arg in args if arg.startswith("http://"))
if url.endswith("/run"):
    payload = json.loads(Path(args[args.index("--data-binary") + 1][1:]).read_text())
    assert payload == {"reason": 'operator "test"'}
with Path(os.environ["REQUESTS"]).open("a") as out:
    print(json.dumps(url), file=out)
if url.endswith("/api/health"):
    print(json.dumps({"git_sha": ("b" if os.environ["MODE"] == "wrong_sha" else "a") * 40}))
    sys.exit(0)
path = Path(args[args.index("-o") + 1])
if url.endswith("/run") and os.environ["MODE"] == "lost":
    print("000", end="")
    sys.exit(28)
if url.endswith("/run"):
    payload = json.loads(os.environ["RUN_RECEIPT"])
else:
    payload = {"ok": True, "current_gate": {"runtime_provenance": {"ok": True}}}
path.write_text(json.dumps(payload))
if "-w" in args:
    print("409" if url.endswith("/run") and os.environ["MODE"] == "http_error" else "200", end="")
if url.endswith("/run") and os.environ["MODE"] == "partial":
    sys.exit(18)  # Headers and valid JSON arrived, but the body transfer did not complete.
"""
    )
    curl.chmod(0o700)
    with (
        NamedTemporaryFile(
            dir="/tmp", prefix="xcmax-force-loop-", suffix=".reason", delete=False
        ) as reason,
        NamedTemporaryFile(
            dir="/tmp", prefix="xcmax-force-loop-", suffix=".token", delete=False
        ) as token,
    ):
        reason.write(b'operator "test"')
        token.write(b"test-token")
    try:
        proc = _run_bash(
            str(FHD_ROOT / "scripts/deploy/force_self_maintenance_remote.sh"),
            "5100",
            reason.name,
            token.name,
            env={
                "PATH": f"{tmp_path}:{os.environ['PATH']}",
                "MODE": mode,
                "RUN_RECEIPT": json.dumps(payload),
                "REQUESTS": str(calls),
                "MODSTORE_RELEASE_MANIFEST": str(manifest),
            },
        )
        assert proc.returncode == code, proc.stdout + proc.stderr
        result = json.loads(proc.stdout.split("LOOP_SUMMARY_JSON=")[-1])
        assert result["outcome"] == outcome
        paths = [json.loads(row) for row in calls.read_text().splitlines()]
        assert sum(path.endswith("/run") for path in paths) == int(mode != "wrong_sha")
        assert len({path.split("/")[2] for path in paths}) == 1
        if outcome == "unconfirmed":
            assert "/status?" in paths[-1]
        assert result["run_id"] == run_id
        assert not Path(reason.name).exists() and not Path(token.name).exists()
    finally:
        Path(reason.name).unlink(missing_ok=True)
        Path(token.name).unlink(missing_ok=True)


@pytest.mark.parametrize("case", ["new", "same", "different", "corrupt", "race", "symlink"])
def test_immutable_upload_never_replaces_an_original(tmp_path, case):
    source = tmp_path / "source.tar.gz"
    dest = tmp_path / "public.tar.gz"
    source.write_bytes(b"same original")
    if case == "same":
        dest.write_bytes(source.read_bytes())
    elif case == "different":
        dest.write_bytes(b"older original")
    elif case == "symlink":
        target = tmp_path / "target"
        target.write_bytes(source.read_bytes())
        dest.symlink_to(target)
    original = dest.lstat().st_ino if dest.exists() else None
    body = (FHD_ROOT / "scripts/deploy/fhd-push-release.sh").read_text()
    function = body[body.index("atomic_upload() {"):body.index('\natomic_upload "$TARBALL"')]
    transport = r'''
set -euo pipefail
deploy_emit() { :; }
sleep() { :; }
ssh() {
  shift
  if [[ "$1" == 'command -v rsync >/dev/null 2>&1' ]]; then return 1; fi
  bash -c "$1"
}
scp() {
  cp -- "$1" "${2#*:}"
  case "$CASE" in
    corrupt) printf 'bad' > "${2#*:}" ;;
    race) printf 'concurrent winner' > "$DEST" ;;
  esac
}
SSH=(ssh)
SCP=(scp)
REMOTE=local
RSYNC_SHELL=ssh
'''
    result = _run_bash("-c", transport + function + '\natomic_upload "$SOURCE" "$DEST"',
                       env={"SOURCE": str(source), "DEST": str(dest), "CASE": case})
    if case in {"new", "same"}:
        assert result.returncode == 0, result.stderr
        assert dest.read_bytes() == source.read_bytes()
        if original is not None:
            assert dest.stat().st_ino == original
    else:
        assert result.returncode != 0
        if case == "different":
            assert dest.read_bytes() == b"older original"
            assert dest.stat().st_ino == original
        elif case == "corrupt":
            assert not dest.exists()
        elif case == "race":
            assert dest.read_bytes() == b"concurrent winner"
        else:
            assert dest.is_symlink() and dest.lstat().st_ino == original
