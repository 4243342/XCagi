"""Replaying the same trusted build can use its own rsync partial, never a different archive."""

import json
import os
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "scripts/deploy"
BUILD_TIME = "2026-12-12T10:40:38Z"
BUILD_EPOCH = "1797072038"
pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="requires bash")


def _package(tmp_path, epoch, *, day=0, payload=b"same original"):
    # Run the actual identity, manifest and tar steps on small local input.
    body = (DEPLOY / "fhd-pack-release.sh").read_text()
    script = body[body.index('release_checkout_sha "$FHD_ROOT" "$GIT_SHA" >/dev/null') :]
    staging = tmp_path / "stage"
    staging.mkdir(parents=True)
    files = [("program", payload), ("config", b"{}")]
    for name, data in reversed(files) if day else files:
        path = staging / name
        path.write_bytes(data)
        os.utime(path, (1700000000 + day, 1700000000 + day))
    (staging / "program").chmod(0o755)
    # The verifier has its own archive suite. Only replace the external dependencies.
    verifier = tmp_path / "verify.py"
    verifier.write_text("import sys, tarfile\nassert tarfile.is_tarfile(sys.argv[2])\n")
    env = {
        "PATH": os.environ["PATH"],
        "STAGING": str(staging),
        "OUT_DIR": str(tmp_path),
        "TARBALL": str(tmp_path / "initial.tar.gz"),
        "ARTIFACT_BASE": "example",
        "FHD_ROOT": str(ROOT),
        "ARCHIVE_VERIFY": str(verifier),
        "CHANNEL": "stable",
        "VERSION": "1.0.0.1",
        "GIT_SHA": "a" * 40,
        "ADMIN_CONSOLE_SHA256": "b" * 64,
        "ARCHIVE_VERIFY_SHA256": "c" * 64,
    }
    if epoch is not None:
        env["FHD_RELEASE_BUILD_EPOCH"] = epoch
    harness = """
set -euo pipefail
release_checkout_sha() { :; }
git() { echo '2026-12-12T09:00:00+00:00'; }
deploy_emit() { :; }
"""
    return subprocess.run(
        ["bash", "-c", harness + script], env=env, capture_output=True, text=True, timeout=10
    )


def test_release_controller_binds_the_completed_build_time_to_server_packaging():
    workflow = yaml.safe_load((ROOT.parent / ".github/workflows/publish-release.yml").read_text())
    job = workflow["jobs"]["server-auto-update"]
    pack = next(
        step
        for step in job["steps"]
        if "bash scripts/deploy/fhd-pack-release.sh" in step.get("run", "")
    )
    source = next(step for step in job["steps"] if step.get("id") == "source")
    assert ".updated_at | fromdateiso8601" in source["run"]
    assert pack["env"]["FHD_RELEASE_BUILD_EPOCH"] == "${{ steps.source.outputs.build_epoch }}"
    assert "FHD_RELEASE_BUILD_EPOCH:?" in pack["run"]
    assert job["timeout-minutes"] > 180


def test_same_build_reproduces_pack_and_manifest_without_eliding_changed_content(tmp_path):
    if not shutil.which("tar") or "GNU tar" not in subprocess.check_output(
        ["tar", "--version"], text=True
    ):
        pytest.skip("stable release workflow uses GNU tar")
    outputs = []
    for n, content in enumerate((b"original", b"original", b"modified")):
        folder = tmp_path / str(n)
        result = _package(folder, BUILD_EPOCH, day=n, payload=content)
        assert result.returncode == 0, result.stderr
        manifest = json.loads((folder / "fhd-manifest.json").read_text())
        assert manifest["built_at"] == BUILD_TIME
        archive = folder / manifest["artifact"]
        with tarfile.open(archive) as tar:
            assert tar.getmember("./program").mode & 0o111
            assert tar.extractfile("./program").read() == content
            assert json.load(tar.extractfile("./.build-identity.json"))["built_at"] == BUILD_TIME
        outputs.append((manifest, archive.read_bytes()))
    assert outputs[0] == outputs[1]
    assert outputs[0][0]["sha256"] != outputs[2][0]["sha256"]
    assert outputs[0][0]["artifact"] != outputs[2][0]["artifact"]


@pytest.mark.parametrize(
    "invalid", ["not-an-epoch", "", "-1", "1797072038\n"]
)
def test_invalid_build_time_stops_before_creating_an_archive(tmp_path, invalid):
    assert _package(tmp_path, invalid).returncode != 0
    assert not (tmp_path / "fhd-manifest.json").exists()
    assert not list(tmp_path.glob("*.tar.gz"))


def test_unbound_local_pack_uses_existing_clock(tmp_path):
    result = _package(tmp_path, None)
    assert result.returncode == 0, result.stderr
    assert json.loads((tmp_path / "fhd-manifest.json").read_text())["built_at"].endswith("Z")


@pytest.mark.parametrize("case", ["resume", "exhaust", "wrong-content"])
def test_rsync_progress_never_publishes_an_incomplete_transfer(tmp_path, case):
    source, dest = tmp_path / "local.tar.gz", tmp_path / "published.tar.gz"
    source.write_bytes(b"complete")
    body = (DEPLOY / "fhd-push-release.sh").read_text()
    upload = body[body.index("atomic_upload() {") : body.index('\natomic_upload "$TARBALL"')]
    harness = r"""
set -euo pipefail
deploy_emit() { :; }
sleep() { :; }
SSH=(local_shell)
REMOTE=local
RSYNC_SHELL=unused
local_shell() {
  shift
  if [[ "$1" == 'command -v rsync >/dev/null 2>&1' ]]; then return 0; fi
  bash -c "$1"
}
rsync() {
  if [[ "$1" == "--help" ]]; then echo --append-verify; return 0; fi
  [[ "$*" == *'--progress '* && "$*" == *'--append-verify '* ]] || return 2
  path="${!#}"
  path="${path#local:}"
  printf '%s\n' "$path" >> "$ATTEMPTS"
  printf 'private-source\r  1  10%%  local\r  2  12%%  local\r'
  if [[ ! -f "$path" || "$CASE" == exhaust ]]; then
    printf comp > "$path"
    return 30
  fi
  [[ "$(cat "$path")" == comp ]] || return 3
  if [[ "$CASE" == wrong-content ]]; then printf xxxx >> "$path"; else printf lete >> "$path"; fi
  printf '  8 100%%  local\n'
}
"""
    attempts = tmp_path / "attempts"
    result = subprocess.run(
        ["bash", "-c", harness + upload + '\natomic_upload "$SOURCE" "$DEST"'],
        env={
            "PATH": os.environ["PATH"],
            "SOURCE": str(source),
            "DEST": str(dest),
            "ATTEMPTS": str(attempts),
            "GITHUB_RUN_ID": "8754",
            "CASE": case,
        },
        capture_output=True,
        text=True,
        timeout=10,
    )
    parts = attempts.read_text().splitlines()
    assert len(set(parts)) == 1 and parts[0].endswith(".8754.part")
    assert len(parts) == (2 if case == "resume" else 3)
    assert "private-source" not in result.stdout
    assert "progress=10%" in result.stdout and "progress=12%" not in result.stdout
    assert "partial retained" in result.stderr
    if case == "resume":
        assert result.returncode == 0, result.stderr
        assert dest.read_bytes() == source.read_bytes()
        assert not Path(parts[0]).exists()
        assert "attempt=2 progress=100%" in result.stdout
    else:
        assert result.returncode != 0
        assert not dest.exists()
        if case == "exhaust":
            assert Path(parts[0]).read_bytes() == b"comp"
