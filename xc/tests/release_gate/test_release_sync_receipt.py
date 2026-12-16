"""Exercise the component lock and receipt check without connecting to a DR host."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
SCRIPTS = [
    ROOT / "ops/dr/xcmax_release_sync.sh",
    ROOT / "xc/scripts/deploy/xcmax-release-sync.sh",
]


@pytest.mark.parametrize("script", SCRIPTS)
@pytest.mark.parametrize("component", ["fhd", "modstore"])
@pytest.mark.parametrize("outcome", ["busy", "published", "different"])
def test_concurrent_sync_waits_for_the_matching_receipt(tmp_path, script, component, outcome):
    # Use the actual lock-to-receipt block. The mock owner can publish while we wait.
    source = script.read_text(encoding="utf-8")
    block = source[source.index('exec 9>"$LOCK"') : source.index('staging="$SPOOL/')]
    shell = """
set -euo pipefail
STATE="$1"
COMPONENT="$2"
OUTCOME="$3"
SHA=target
TRANSFER_WAIT_SECONDS=17
LOCK="$STATE/lock"
LOG="$STATE/log"
fail() { exit "$1"; }
flock() {
    [[ "$*" == "-w 17 9" ]] || return 1
    [[ "$OUTCOME" != busy ]] || return 1
    if [[ "$OUTCOME" == published ]]; then
        echo "$SHA" >"$STATE/release_sync_${COMPONENT}_sha"
    else
        echo other >"$STATE/release_sync_${COMPONENT}_sha"
    fi
}
"""
    result = subprocess.run(
        ["bash", "-c", shell + block + "\nexit 42\n", "sync", str(tmp_path), component, outcome],
        text=True,
        capture_output=True,
        timeout=5,
    )
    # FHD must additionally compare actual bytes under the lock, even for the same commit.
    if component == "fhd" and outcome == "published":
        assert result.returncode == 42, result.stderr
        return
    assert result.returncode == {"busy": 75, "published": 0, "different": 42}[outcome], (
        result.stderr
    )


@pytest.mark.parametrize("script", SCRIPTS)
def test_rebuilt_fhd_same_commit_requires_new_payload_receipt(tmp_path, script):
    # Run the real publication path with local directories and a simulated DR transport.
    source = script.read_text(encoding="utf-8")
    block = source[source.index('exec 9>"$LOCK"') :]
    sha = "a" * 40
    artifact = tmp_path / "fhd-test.tar.gz"
    manifest = tmp_path / "fhd-manifest.json"
    (tmp_path / "release_sync_fhd_sha").write_text(sha + "\n", encoding="utf-8")
    shell = r"""
set -euo pipefail
STATE="$1"; SPOOL="$1"; FHD_ARTIFACT_DIR="$1"; COMPONENT=fhd
SHA="$2"; PRUNE_HELPER="$3"; OUTCOME="$4"
LOCK="$1/lock"; LOG="$1/log"; TRANSFER_LOCK="$1/dr-lock"; TRANSFER_WAIT_SECONDS=1
TARGET=local; KEY=unused; REMOTE_ROOT=.; REMOTE_COMPONENT_KEEP=2; preserve_history=1
fail() { echo "$*" >&2; exit "$1"; }
flock() { return 0; }
rsync() {
    if [[ "$1" == --list-only ]]; then return 0; fi
    [[ " $* " == *" --checksum "* ]] || return 9
    echo "$*" >>"$STATE/calls"
    if [[ "$OUTCOME" == failed ]]; then return 23; fi
    mkdir -p "$STATE/receiver"
    cp "$staging/"* "$STATE/receiver/"
}
"""

    def sync(outcome="success"):
        return subprocess.run(
            [
                "bash",
                "-c",
                shell + block,
                "sync",
                str(tmp_path),
                sha,
                str(ROOT / "ops/dr/xcmax_release_sync_prune.py"),
                outcome,
            ],
            text=True,
            capture_output=True,
            timeout=10,
        )

    def build(body, version, mode="tarball"):
        artifact.write_bytes(body)
        manifest.write_text(
            json.dumps(
                {
                    "artifact": artifact.name,
                    "git_sha": sha,
                    "version": version,
                    "sha256": hashlib.sha256(body).hexdigest(),
                    "deploy_mode": mode,
                }
            ),
            encoding="utf-8",
        )

    calls = tmp_path / "calls"
    build(b"first", 1)
    result = sync()
    assert result.returncode == 0, result.stderr
    assert calls.exists(), "a legacy SHA alone is insufficient"
    assert sync().returncode == 0
    assert len(calls.read_text().splitlines()) == 1
    build(b"other", 1)
    assert sync("failed").returncode != 0
    assert sync().returncode == 0
    assert (tmp_path / "receiver" / artifact.name).read_bytes() == b"other"
    assert len(calls.read_text().splitlines()) == 3
    build(b"other", 2)
    assert sync().returncode == 0
    assert (tmp_path / "receiver" / manifest.name).read_bytes() == manifest.read_bytes()
    assert len(calls.read_text().splitlines()) == 4
    artifact.write_bytes(b"wrong")
    assert sync().returncode != 0
    assert len(calls.read_text().splitlines()) == 4

    # A partially failed upload invalidates the prior success, even on rollback.
    build(b"third", 3)
    assert sync("failed").returncode != 0
    build(b"other", 2)
    assert sync().returncode == 0
    assert len(calls.read_text().splitlines()) == 6

    image = tmp_path / "fhd-api-image.tar.gz"
    image.write_bytes(b"image-one")
    build(b"other", 3, "image")
    assert sync().returncode == 0
    image.write_bytes(b"image-two")
    assert sync().returncode == 0
    assert (tmp_path / "receiver" / image.name).read_bytes() == image.read_bytes()
    assert len(calls.read_text().splitlines()) == 8
    manifest.write_text(json.dumps({"git_sha": "f" * 40, "artifact": artifact.name}))
    assert sync().returncode != 0
    assert len(calls.read_text().splitlines()) == 8

    # Duplicate members must fail before transfer or any success marker change,
    # including duplicates whose last value would otherwise pass validation.
    build(b"other", 3, "image")
    good = manifest.read_text(encoding="utf-8")
    success_paths = [
        tmp_path / "release_sync_fhd_sha",
        tmp_path / "release_sync_fhd_payload",
        tmp_path / "release_sync_fhd_last_success",
    ]
    saved = {path: path.read_bytes() for path in success_paths}
    ambiguous = [
        "{" + json.dumps(key) + ":" + json.dumps(value) + "," + good[1:]
        for key, value in [
            ("git_sha", "f" * 40),
            ("artifact", "other.tar.gz"),
            ("sha256", "0" * 64),
            ("deploy_mode", "tarball"),
            ("git_sha", sha),
        ]
    ]
    ambiguous.extend(
        [
            good[:-1] + ',"metadata":{"key":1,"key":2}}',
            good[:-1] + ',"metadata":NaN}',
        ]
    )
    for raw in ambiguous:
        manifest.write_text(raw, encoding="utf-8")
        result = sync()
        assert result.returncode != 0, raw
        assert "Invalid FHD manifest JSON" in result.stderr
        assert len(calls.read_text().splitlines()) == 8
        assert {path: path.read_bytes() for path in success_paths} == saved
        assert manifest.read_text(encoding="utf-8") == raw


def test_checkout_and_packaged_prune_locations(tmp_path):
    script = SCRIPTS[1]
    text = script.read_text(encoding="utf-8")
    block = text[text.index("SCRIPT_DIR="):text.index("\nfi", text.index("SCRIPT_DIR=")) + 3]
    probe = tmp_path / "resolve.sh"
    probe.write_text(block + '\nprintf "%s" "$PRUNE_HELPER"\n')
    assert Path(subprocess.check_output(["bash", str(probe)], text=True)) == (
        tmp_path / "xcmax_release_sync_prune.py"
    )
    assert not script.with_name("xcmax_release_sync_prune.py").exists()
    assert (script.parent / "../../../ops/dr/xcmax_release_sync_prune.py").resolve().is_file()
