from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

FHD_ROOT = Path(__file__).resolve().parents[2]
HELPER = FHD_ROOT / "scripts/deploy/lib/apply_recovery.sh"
GIT_SHA = "a" * 40
ADMIN_SHA = "b" * 64


def _source_call(*parts: str) -> subprocess.CompletedProcess[str]:
    script = f"source {shlex.quote(str(HELPER))}; " + " ".join(shlex.quote(p) for p in parts)
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)


def _old_anchor(root: Path, backup: Path) -> dict[str, bytes]:
    values = {
        ".deploy-last.tar.gz": b"previous-archive",
        ".deploy-receipt.json": b'{"previous":"deployment"}',
        ".deploy-sha256": (hashlib.sha256(b"previous-archive").hexdigest() + "\n").encode(),
        ".deploy-git-sha": ("c" * 40 + "\n").encode(),
        ".deploy-admin-console-sha256": ("d" * 64 + "\n").encode(),
    }
    root.mkdir()
    backup.mkdir()
    for name, payload in values.items():
        (root / name).write_bytes(payload)
        shutil.copy2(root / name, backup / name)
    return values


def test_identity_transaction_commits_archive_and_stamps_as_a_verified_set(tmp_path: Path) -> None:
    root, backup = tmp_path / "deploy", tmp_path / "backup"
    _old_anchor(root, backup)
    archive = tmp_path / "candidate.tar.gz"
    archive.write_bytes(b"candidate-release")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()

    result = _source_call(
        "fhd_commit_release_identity",
        str(archive),
        str(root),
        str(backup),
        digest,
        GIT_SHA,
        ADMIN_SHA,
    )
    assert result.returncode == 0, result.stderr
    assert (root / ".deploy-identity-pending").is_file()
    assert (backup / ".deploy-identity-pending").is_file()

    result = _source_call(
        "fhd_complete_release_identity", str(root), str(backup), digest, GIT_SHA, ADMIN_SHA
    )
    assert result.returncode == 0, result.stderr
    assert hashlib.sha256((root / ".deploy-last.tar.gz").read_bytes()).hexdigest() == digest
    assert (root / ".deploy-sha256").read_text().strip() == digest
    assert (root / ".deploy-git-sha").read_text().strip() == GIT_SHA
    assert (root / ".deploy-admin-console-sha256").read_text().strip() == ADMIN_SHA
    receipt = json.loads((root / ".deploy-receipt.json").read_bytes())
    assert receipt["source_sha"] == GIT_SHA
    assert receipt["release_artifact_sha256"] == digest
    assert receipt["admin_console_sha256"] == ADMIN_SHA
    assert receipt["deployment_id"]
    assert not (root / ".deploy-identity-pending").exists()
    assert not (backup / ".deploy-identity-pending").exists()


def test_failed_partial_identity_replace_retains_and_restores_old_anchor(tmp_path: Path) -> None:
    root, backup = tmp_path / "deploy", tmp_path / "backup"
    old = _old_anchor(root, backup)
    archive = tmp_path / "candidate.tar.gz"
    archive.write_bytes(b"candidate-release")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    # Simulate an OS rename failure after archive/SHA/Git replacements but before admin stamp.
    (root / ".deploy-admin-console-sha256").unlink()
    (root / ".deploy-admin-console-sha256").mkdir()

    result = _source_call(
        "fhd_commit_release_identity",
        str(archive),
        str(root),
        str(backup),
        digest,
        GIT_SHA,
        ADMIN_SHA,
    )
    assert result.returncode != 0
    assert (root / ".deploy-identity-pending").is_file()
    assert (backup / ".deploy-identity-pending").is_file()
    assert (root / ".deploy-last.tar.gz").read_bytes() == b"candidate-release"
    assert (backup / ".deploy-last.tar.gz").read_bytes() == old[".deploy-last.tar.gz"]

    # Also model interruption between receipt replacement and marker removal.
    (root / ".deploy-receipt.json").write_bytes(b"interrupted receipt")
    (root / ".deploy-admin-console-sha256").rmdir()
    result = _source_call("fhd_restore_release_identity", str(root), str(backup))
    assert result.returncode == 0, result.stderr
    for name, payload in old.items():
        assert (root / name).read_bytes() == payload
    assert not (root / ".deploy-identity-pending").exists()
    assert not (backup / ".deploy-identity-pending").exists()


def test_digest_mismatch_fails_before_pending_marker_or_identity_mutation(tmp_path: Path) -> None:
    root, backup = tmp_path / "deploy", tmp_path / "backup"
    old = _old_anchor(root, backup)
    archive = tmp_path / "candidate.tar.gz"
    archive.write_bytes(b"candidate-release")

    result = _source_call(
        "fhd_commit_release_identity",
        str(archive),
        str(root),
        str(backup),
        "0" * 64,
        GIT_SHA,
        ADMIN_SHA,
    )
    assert result.returncode != 0
    assert not (root / ".deploy-identity-pending").exists()
    for name, payload in old.items():
        assert (root / name).read_bytes() == payload


def test_recovery_and_completion_refuse_an_unrelated_backup(tmp_path: Path) -> None:
    root, backup = tmp_path / "deploy", tmp_path / "backup"
    old = _old_anchor(root, backup)
    archive = tmp_path / "candidate.tar.gz"
    archive.write_bytes(b"candidate-release")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    result = _source_call(
        "fhd_commit_release_identity",
        str(archive),
        str(root),
        str(backup),
        digest,
        GIT_SHA,
        ADMIN_SHA,
    )
    assert result.returncode == 0, result.stderr
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    result = _source_call("fhd_restore_release_identity", str(root), str(unrelated))
    assert result.returncode != 0
    result = _source_call(
        "fhd_complete_release_identity", str(root), str(unrelated), digest, GIT_SHA, ADMIN_SHA
    )
    assert result.returncode != 0
    assert (root / ".deploy-identity-pending").is_file()
    assert (root / ".deploy-last.tar.gz").read_bytes() == b"candidate-release"
    result = _source_call("fhd_restore_release_identity", str(root), str(backup))
    assert result.returncode == 0, result.stderr
    assert all((root / name).read_bytes() == data for name, data in old.items())


@pytest.mark.parametrize("bound", ["release", "sha", "artifact", None])
@pytest.mark.parametrize(
    ("reason", "bound_exit", "poll_exit"),
    [
        ("update_lock_busy", 75, 0),
        ("timed_lock", 75, 75),
        ("manifest_frozen", 75, 0),
        ("identity_transaction_pending", 78, 78),
        ("manifest_missing", 78, 0),
        ("artifact_already_present", 0, 0),
    ],
)
def test_bound_update_reports_why_it_did_not_apply(
    tmp_path: Path, reason: str, bound_exit: int, poll_exit: int, bound: str | None
) -> None:
    fcntl = pytest.importorskip("fcntl")
    root = tmp_path / "private-host"
    root.mkdir()
    manifest = root / "private-manifest.json"
    marker = root / "private-freeze"
    lock = tmp_path / "private-lock"
    digest = "c" * 64
    env = {
        "PATH": os.environ["PATH"],
        "FHD_MANIFEST_PATH": str(manifest),
        "FHD_MANIFEST_FREEZE_MARKER": str(marker),
        "FHD_AUTO_UPDATE_LOCK": str(lock),
        "FHD_DEPLOY_ROOT": str(root),
        "FHD_DEPLOY_LOG": str(tmp_path / "private-log"),
        "FHD_DR_SYNC_SCRIPT": "/bin/true",
    }
    if bound == "release":
        env["FHD_OFFICIAL_MAIN_RELEASE"] = "1"
    if bound in {"release", "sha"}:
        env["FHD_EXPECTED_RELEASE_SHA"] = GIT_SHA
    if bound in {"release", "artifact"}:
        env["FHD_EXPECTED_ARTIFACT_SHA256"] = digest
    if reason == "timed_lock":
        env["FHD_AUTO_UPDATE_LOCK_WAIT_SECONDS"] = "1"
        reason = "update_lock_busy"
    if reason != "manifest_missing":
        manifest.write_text(
            json.dumps(
                {
                    "git_sha": GIT_SHA,
                    "artifact": "private-archive.tar.gz",
                    "sha256": digest,
                    "admin_console_sha256": ADMIN_SHA,
                }
            )
        )
    if reason == "manifest_frozen":
        marker.write_text("private-freeze-reason")
    if reason == "identity_transaction_pending":
        (root / ".deploy-identity-pending").write_text("private-recovery")
    (root / ".deploy-sha256").write_text(digest)
    before = {p.name: p.read_bytes() for p in root.iterdir()}
    with lock.open("w") as handle:
        if reason == "update_lock_busy":
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = subprocess.run(
            ["bash", str(FHD_ROOT / "scripts/deploy/fhd-auto-update.sh")],
            env=env,
            capture_output=True,
            text=True,
            timeout=5,
        )
    assert result.returncode == (bound_exit if bound else poll_exit)
    assert result.stdout == ""
    assert result.stderr == (f"[release-activation] {reason}\n" if bound else "")
    assert {p.name: p.read_bytes() for p in root.iterdir()} == before


def test_incomplete_identity_transaction_blocks_auto_update_before_sha_short_circuit() -> None:
    auto = (FHD_ROOT / "scripts/deploy/fhd-auto-update.sh").read_text(encoding="utf-8")
    freeze = auto.index('if [[ -f "$FREEZE_MARKER" ]]')
    pending = auto.index('if [[ -e "$DEPLOY_ROOT/.deploy-identity-pending" ]]')
    already_latest = auto.index('if [[ "$REMOTE_SHA" == "$LOCAL_SHA"')
    assert freeze < pending < already_latest

    pruner = (FHD_ROOT / "scripts/deploy/prune_release_cache.py").read_text(encoding="utf-8")
    assert 'not (item / ".deploy-identity-pending").is_file()' in pruner



def test_postcommit_marker_cleanup_error_keeps_verified_release(tmp_path, monkeypatch):
    root, backup = tmp_path / "deploy", tmp_path / "backup"
    _old_anchor(root, backup)
    archive = tmp_path / "candidate.tar.gz"
    archive.write_bytes(b"candidate")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    assert _source_call(
        "fhd_commit_release_identity", str(archive), str(root), str(backup),
        digest, GIT_SHA, ADMIN_SHA,
    ).returncode == 0
    # Inject the first fsync failure after the commit marker has been unlinked.
    (tmp_path / "sitecustomize.py").write_text(
        "import os\nfrom pathlib import Path\n"
        f"pending = Path({str(root / '.deploy-identity-pending')!r})\n"
        "original = os.fsync\n"
        "def fail_after_commit(fd):\n"
        "    if not pending.exists(): raise OSError('postcommit fsync')\n"
        "    return original(fd)\nos.fsync = fail_after_commit\n"
    )
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    result = _source_call(
        "fhd_complete_release_identity", str(root), str(backup), digest, GIT_SHA, ADMIN_SHA,
    )
    assert result.returncode == 0 and "postcommit fsync" in result.stderr
    assert json.loads((root / ".deploy-receipt.json").read_bytes())["source_sha"] == GIT_SHA
    assert (backup / ".deploy-identity-pending").is_file()

def test_failed_release_restores_only_its_systemd_dropins(tmp_path):
    source, live, backup = (tmp_path / name for name in ("release", "live", "backup"))
    source.mkdir()
    live.mkdir()
    (source / "trust.conf").write_text("new")
    (source / "new.conf").write_text("added")
    (live / "trust.conf").write_text("old")
    (live / "operator.conf").write_text("local")
    helper = FHD_ROOT / "scripts/deploy/lib/service_quiescence.sh"
    result = subprocess.run(
        ["bash", "-ec", 'source "$1"; systemctl() { test "$1" = daemon-reload; }; '
         'fhd_apply_dropins "$2" "$3" "$4"; test "$(cat "$3/trust.conf")" = new; '
         'fhd_restore_dropins "$3" "$4"', "bash", helper, source, live, backup],
        capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    assert {p.name: p.read_text() for p in live.iterdir()} == {
        "trust.conf": "old", "operator.conf": "local"
    }


@pytest.mark.parametrize(
    "case",
    ["known", "shallow", "stale_tracking", "foreign", "authorized_migration",
     "current", "absent", "conflicting", "unreadable"],
)
def test_site_cron_checks_live_release_against_fetched_tip(tmp_path, case):
    source = tmp_path / "origin"
    checkout = tmp_path / "checkout"
    source.mkdir()

    def git(cwd, *args):
        return subprocess.check_output(
            ["git", "-C", str(cwd), "-c", "user.name=fixture",
             "-c", "user.email=fixture@example.invalid", *args], text=True,
        ).strip()

    git(source, "init", "-q", "--initial-branch=main")
    git(source, "commit", "-qm", "previous", "--allow-empty")
    old = git(source, "rev-parse", "HEAD")

    def clone():
        depth = ["--depth=1"] if case == "shallow" else []
        git(tmp_path, "clone", "-q", *depth, source.as_uri(), str(checkout))

    if case == "stale_tracking":
        clone()
    git(source, "commit", "-qm", "candidate", "--allow-empty")
    tip = git(source, "rev-parse", "HEAD")
    if case != "stale_tracking":
        clone()
    if case == "shallow":
        assert subprocess.run(["git", "-C", checkout, "cat-file", "-e", old]).returncode != 0

    env_dir = tmp_path / "env"
    env_dir.mkdir()
    release = env_dir / "modstore-release.env"
    pinned = {"current": tip, "foreign": "f" * 40, "authorized_migration": "f" * 40}.get(case, old)
    if case == "unreadable":
        release.symlink_to(tmp_path / "missing")
    elif case != "absent":
        second = tip if case == "conflicting" else pinned
        release.write_text(f"MODSTORE_GIT_SHA={pinned}\nMODSTORE_EXPECTED_GIT_SHA={second}\n")
    live = tmp_path / "live"
    live.mkdir()
    page = live / "index.html"
    page.write_text("preserved")
    log = tmp_path / "cron.log"
    state = tmp_path / "state"
    script = FHD_ROOT.parent / "成都修茈科技有限公司/MODstore_deploy/scripts/xcmax-site-auto-update.sh"
    result = subprocess.run(
        ["bash", script], capture_output=True, text=True, timeout=20,
        env={**os.environ, "XCMAX_ROOT": str(checkout), "XCMAX_SITE_ROOT": str(live),
             "MODSTORE_ENV_DIR": str(env_dir), "XCMAX_GIT_BRANCH": "main",
             "XCMAX_STATE_DIR": str(state), "XCMAX_DEPLOY_LOG": str(log),
             "XCMAX_AUTO_UPDATE_LOCK": str(tmp_path / "cron.lock"),
             "XCMAX_PUBLICATION_LOCK": str(tmp_path / "publish.lock"),
             "XCMAX_FORCE_AUTO_UPDATE": "1" if case == "authorized_migration" else "0"},
    )
    message = log.read_text()
    assert git(checkout, "rev-parse", "HEAD") == tip
    assert page.read_text() == "preserved" and not (state / "xcmax.sha").exists()
    if case in {"known", "shallow", "stale_tracking", "foreign"}:
        assert result.returncode == 0 and "hotfix hold" in message
        assert "git site tree missing" not in message
    elif case in {"conflicting", "unreadable"}:
        assert result.returncode != 0 and "cannot verify the active release pin" in message
    else:
        # The synthetic Git tree has no site. Reaching the actual publisher's
        # missing-source check proves admission while preventing any live writes.
        assert result.returncode != 0 and "git site tree missing" in message
        assert ("explicit update override" in message) == (case == "authorized_migration")
