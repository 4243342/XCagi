"""Employee file writes expose a diff and a reversible snapshot."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from pathlib import Path

import pytest

from app.mod_sdk.employee_tools import write_preview as preview
from app.mod_sdk.employee_tools.employee_tool_ports import WorkspacePorts
from app.mod_sdk.employee_tools.workspace import patch_file, write_file


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("MODSTORE_RUNTIME_DIR", str(tmp_path / "runtime"))
    yield


def test_write_returns_diff_and_undo_restores_original(tmp_path):
    target = tmp_path / "notes.md"
    target.write_text("第一行\n旧内容\n", encoding="utf-8")
    ctx = {"workspace_root": str(tmp_path)}

    result = run(
        write_file(None, {"confirm": True, "path": "notes.md", "content": "第一行\n新内容\n"}, ctx)
    )
    assert result["ok"] is True
    assert result["snapshot_id"]
    assert any(line.startswith("-旧内容") for line in result["diff"])
    assert any(line.startswith("+新内容") for line in result["diff"])
    assert target.read_text(encoding="utf-8") == "第一行\n新内容\n"

    undo = run(
        write_file(
            None,
            {"confirm": True, "path": "notes.md", "undo_snapshot_id": result["snapshot_id"]},
            ctx,
        )
    )
    assert undo["ok"] is True
    assert target.read_text(encoding="utf-8") == "第一行\n旧内容\n"


def test_undo_after_editing_an_existing_file(tmp_path):
    target = tmp_path / "edited.txt"
    target.write_bytes(b"first")
    target.write_bytes(b"latest edit")
    os.utime(target, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
    ctx = {"workspace_root": str(tmp_path)}
    params = {"confirm": True, "path": target.name}
    written = run(write_file(None, {**params, "content": "proposed"}, ctx))
    assert written["ok"], written
    assert written["snapshot_status"] == "retained", written
    restored = run(write_file(None, {**params, "undo_snapshot_id": written["snapshot_id"]}, ctx))
    assert restored["ok"], restored
    assert target.read_bytes() == b"latest edit"


def test_undo_removes_file_created_by_write(tmp_path):
    ctx = {"workspace_root": str(tmp_path)}
    created = run(write_file(None, {"confirm": True, "path": "new.txt", "content": "内容"}, ctx))
    assert (tmp_path / "new.txt").is_file()

    undo = run(
        write_file(
            None,
            {"confirm": True, "path": "new.txt", "undo_snapshot_id": created["snapshot_id"]},
            ctx,
        )
    )
    assert undo["ok"] is True
    assert not (tmp_path / "new.txt").exists()


def test_undo_refuses_when_file_changed_after_write(tmp_path):
    target = tmp_path / "notes.md"
    target.write_text("原始", encoding="utf-8")
    ctx = {"workspace_root": str(tmp_path)}
    result = run(write_file(None, {"confirm": True, "path": "notes.md", "content": "第一次"}, ctx))
    target.write_text("外部修改", encoding="utf-8")

    undo = run(
        write_file(
            None,
            {"confirm": True, "path": "notes.md", "undo_snapshot_id": result["snapshot_id"]},
            ctx,
        )
    )
    assert undo["ok"] is False
    assert "又被修改" in undo["error"]
    assert target.read_text(encoding="utf-8") == "外部修改"


def test_diff_is_truncated_for_large_changes(tmp_path):
    before = "\n".join(f"line-{i}" for i in range(400))
    after = "\n".join(f"changed-{i}" for i in range(400))
    diff, truncated = preview.build_unified_diff("big.txt", before, after, max_lines=20)
    assert truncated is True
    assert len(diff) == 20


@pytest.mark.parametrize("scope", ["path", "workspace_root", "user_id", "tenant_id", "mod_id"])
def test_snapshot_cannot_restore_another_target_or_identity(tmp_path, scope):
    ctx = {
        "workspace_root": str(tmp_path),
        "user_id": "alice",
        "tenant_id": "acme",
        "mod_id": "writer",
    }
    (tmp_path / "secret.txt").write_text("private before", encoding="utf-8")
    written = run(
        write_file(None, {"confirm": True, "path": "secret.txt", "content": "same after"}, ctx)
    )
    other_ctx, path = dict(ctx), "secret.txt"
    if scope == "path":
        path = "other.txt"
        (tmp_path / path).write_text("same after", encoding="utf-8")
    elif scope == "workspace_root":
        other_root = tmp_path / "other-workspace"
        other_root.mkdir()
        (other_root / path).write_text("same after", encoding="utf-8")
        other_ctx[scope] = str(other_root)
    else:
        other_ctx[scope] = "different"
    restored = run(
        write_file(
            None,
            {"confirm": True, "path": path, "undo_snapshot_id": written["snapshot_id"]},
            other_ctx,
        )
    )
    assert restored["ok"] is False
    assert (Path(other_ctx["workspace_root"]) / path).read_text() == "same after"


def test_snapshot_ids_cannot_escape_the_snapshot_directory(tmp_path):
    outside = tmp_path / "outside"
    outside.with_suffix(".json").write_text('{"existed": true}', encoding="utf-8")
    assert preview.read_snapshot(str(outside), target=tmp_path / "target", context={}) is None
    assert preview.read_snapshot("../outside", target=tmp_path / "target", context={}) is None


def test_undo_preserves_original_bytes_and_rejects_corrupted_backup(tmp_path):
    target = tmp_path / "legacy.txt"
    original = b"windows\r\nbytes\xff\r\n"
    target.write_bytes(original)
    ctx = {"workspace_root": str(tmp_path)}
    written = run(
        write_file(None, {"confirm": True, "path": target.name, "content": "new\r\n"}, ctx)
    )
    undo_params = {"confirm": True, "path": target.name, "undo_snapshot_id": written["snapshot_id"]}
    backup = preview.snapshot_root(target, ctx) / f"{written['snapshot_id']}.bak"
    backup.write_bytes(b"corrupted")
    assert run(write_file(None, undo_params, ctx))["ok"] is False
    assert target.read_bytes() == b"new\r\n"
    backup.write_bytes(original)
    assert run(write_file(None, undo_params, ctx))["ok"] is True
    assert target.read_bytes() == original


@pytest.mark.parametrize("delete", [False, True])
@pytest.mark.parametrize("ending", [b"\n", b"\r\n"], ids=["lf", "crlf"])
def test_real_git_patch_is_snapshotted_before_write_and_can_be_undone(tmp_path, delete, ending):
    target = tmp_path / "notes.txt"
    original = b"old" + ending
    target.write_bytes(original)
    ctx = {"workspace_root": str(tmp_path)}

    async def git_run(args, *, cwd, timeout, env=None):
        if "--check" not in args:
            assert cwd.resolve() != tmp_path.resolve()
            assert (cwd / target.name).read_bytes() == target.read_bytes() == original
            assert Path(args[-1]).read_bytes() == patch.encode("utf-8")
            snapshots = list(preview.snapshot_root(target, ctx).glob("*.bak"))
            assert len(snapshots) == 1
            assert snapshots[0].read_bytes() == original
        result = subprocess.run(
            [args[0], "-c", "core.autocrlf=true", *args[1:]],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            env={**os.environ, **(env or {})},
        )
        return {"ok": result.returncode == 0, "stdout": result.stdout, "stderr": result.stderr}

    patch = (
        "--- a/notes.txt\n+++ /dev/null\n@@ -1 +0,0 @@\n-old\n"
        if delete
        else "--- a/notes.txt\n+++ b/notes.txt\n@@ -1 +1 @@\n-old\n+new\n"
    )
    ports = WorkspacePorts(root=tmp_path, run=git_run)
    written = run(patch_file(ports, {"confirm": True, "path": target.name, "patch": patch}, ctx))
    assert written["ok"] is True
    assert target.exists() is not delete
    if not delete:
        assert target.read_bytes() == b"new" + ending
    restored = run(
        patch_file(
            ports,
            {"confirm": True, "path": target.name, "undo_snapshot_id": written["snapshot_id"]},
            ctx,
        )
    )
    assert restored["ok"] is True
    assert target.read_bytes() == original


def test_host_budget_blocks_write_and_retains_undo_after_reopen(tmp_path, monkeypatch):
    from datetime import UTC, datetime, timedelta

    target = tmp_path / "notes.txt"
    target.write_bytes(b"original")
    ctx = {"workspace_root": str(tmp_path), "user_id": "one", "tenant_id": "t", "mod_id": "mod"}
    root = preview.snapshot_root(target, ctx)
    limits = {root.name: {"max_count": 1, "max_age_seconds": 10, "max_bytes": 2000}}
    monkeypatch.setenv("XCAGI_WRITE_SNAPSHOT_LIMITS", json.dumps(limits))
    params = {"confirm": True, "path": target.name, "content": "next"}
    first = run(write_file(None, params, ctx))
    assert first["ok"] and first["snapshot_status"] == "retained"
    meta = root / (first["snapshot_id"] + ".json")
    data = json.loads(meta.read_bytes())
    data["created_at"] = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    meta.write_text(json.dumps(data), encoding="utf-8")
    foreign = root / "customer-note.txt"
    foreign.write_text("leave intact")
    status = preview.read_snapshot(first["snapshot_id"], target=target, context=ctx)
    assert status["snapshot_status"] == "retained" and status["retention_window_elapsed"]
    expected = sum(p.stat().st_size for p in root.glob(first["snapshot_id"] + ".*"))
    fake = {"XCAGI_WRITE_SNAPSHOT_LIMITS": "{}", "max_count": 999, "delete_expired": True}
    blocked = run(write_file(None, {**params, "content": "lost", **fake}, {**ctx, **fake}))
    assert not blocked["ok"] and blocked["snapshot_status"] == "blocked"
    assert (
        blocked["snapshot_count"],
        blocked["snapshot_bytes"],
        blocked["past_retention_window"],
    ) == (1, expected, 1)
    assert target.read_bytes() == b"next" and foreign.read_text() == "leave intact"
    undo = run(write_file(None, {**params, "undo_snapshot_id": first["snapshot_id"]}, ctx))
    assert undo["ok"] and target.read_bytes() == b"original"
    assert len(list(root.glob("*.bak"))) == 1
    assert run(write_file(None, params, {**ctx, "tenant_id": "other"}))["ok"]


@pytest.mark.parametrize("damage", ["pending", "orphan", "invalid", "bytes", "busy"])
def test_budget_is_fail_closed_for_held_or_unverifiable_snapshots(tmp_path, monkeypatch, damage):
    target = tmp_path / "file.txt"
    target.write_bytes(b"original")
    ctx = {"workspace_root": str(tmp_path), "user_id": "owner"}
    root = preview.snapshot_root(target, ctx)
    monkeypatch.setenv("XCAGI_WRITE_SNAPSHOT_LIMITS", json.dumps({root.name: {"max_count": 1}}))
    params = {"confirm": True, "path": target.name, "content": "changed"}
    if damage == "pending":
        preview.save_snapshot(
            target.name, b"original", None, target=target, context=ctx, pending=True
        )
    if damage in {"orphan", "invalid"}:
        root.mkdir(parents=True)
        (root / ("0" * 32 + ".bak")).write_bytes(b"preserved")
        if damage == "invalid":
            (root / ("0" * 32 + ".json")).write_text("{}")
    if damage == "bytes":
        monkeypatch.setenv("XCAGI_WRITE_SNAPSHOT_LIMITS", json.dumps({root.name: {"max_bytes": 1}}))
    if damage == "busy":
        with preview.snapshot_write_lock(target, ctx):
            result = run(write_file(None, params, ctx))
    else:
        result = run(write_file(None, params, ctx))
    assert result["snapshot_status"] == "blocked" and target.read_bytes() == b"original"
    if damage == "pending":
        assert result["pending_count"] == 1 and len(list(root.glob("*.bak"))) == 1
    if damage in {"orphan", "invalid"}:
        assert result["snapshot_reason"] == "unverifiable_snapshot_scope"
        assert (root / ("0" * 32 + ".bak")).read_bytes() == b"preserved"


def test_prepared_real_patch_blocks_a_concurrent_undo(tmp_path, monkeypatch):
    target = tmp_path / "doc.txt"
    target.write_bytes(b"old\n")
    ctx = {"workspace_root": str(tmp_path)}
    root = preview.snapshot_root(target, ctx)
    monkeypatch.setenv("XCAGI_WRITE_SNAPSHOT_LIMITS", json.dumps({root.name: {"max_count": 3}}))
    prior = run(write_file(None, {"confirm": True, "path": target.name, "content": "old\n"}, ctx))

    async def git_run(args, *, cwd, timeout, env=None):
        if "--check" not in args:
            attempt = await write_file(
                None,
                {"confirm": True, "path": target.name, "undo_snapshot_id": prior["snapshot_id"]},
                ctx,
            )
            assert not attempt["ok"] and attempt["snapshot_reason"] == "snapshot_busy"
        result = subprocess.run(
            args,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            env={**os.environ, **(env or {})},
        )
        return {"ok": result.returncode == 0, "stdout": result.stdout, "stderr": result.stderr}

    result = run(
        patch_file(
            WorkspacePorts(root=tmp_path, run=git_run),
            {
                "confirm": True,
                "path": target.name,
                "patch": "--- a/doc.txt\n+++ b/doc.txt\n@@ -1 +1 @@\n-old\n+new\n",
            },
            ctx,
        )
    )
    assert result["ok"] and target.read_bytes() == b"new\n"
    assert result["prior_snapshot_usage"]["snapshot_count"] == 1


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX file modes")
@pytest.mark.parametrize("with_content", [False, True])
def test_git_mode_changes_are_refused_before_applying(tmp_path, with_content):
    target = tmp_path / "notes.sh"
    target.write_bytes(b"old\n")
    target.chmod(0o644)
    patch = "diff --git a/notes.sh b/notes.sh\nold mode 100644\nnew mode 100755\n"
    if with_content:
        patch += "--- a/notes.sh\n+++ b/notes.sh\n@@ -1 +1 @@\n-old\n+new\n"
    # These are supported Git patches. Employee file editing only accepts content changes.
    checked = subprocess.run(
        ["git", "apply", "--check", "-"], input=patch, text=True, cwd=tmp_path, capture_output=True
    )
    assert checked.returncode == 0, checked.stderr

    async def unexpected(*args, **kwargs):
        pytest.fail("mode patch must be rejected before git apply")

    ctx = {"workspace_root": str(tmp_path)}
    result = run(
        patch_file(
            WorkspacePorts(root=tmp_path, run=unexpected),
            {"path": target.name, "patch": patch, "confirm": True},
            ctx,
        )
    )
    assert result["ok"] is False and "权限" in result["error"]
    assert target.stat().st_mode & 0o777 == 0o644 and target.read_bytes() == b"old\n"
    assert not list(preview.snapshot_root(target, ctx).glob("*.json"))


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX file modes")
@pytest.mark.parametrize("policy", [None, "content_only"])
def test_mode_conflict_and_legacy_content_only_receipts(tmp_path, policy):
    import json

    target = tmp_path / "private"
    target.write_bytes(b"original")
    target.chmod(0o600)
    ctx = {"workspace_root": str(tmp_path)}
    params = {"path": target.name, "confirm": True}
    receipt = run(write_file(None, {**params, "content": "new"}, ctx))
    snap = receipt["snapshot_id"]
    meta_path = preview.snapshot_root(target, ctx) / f"{snap}.json"
    meta = json.loads(meta_path.read_text())
    assert (meta["before_mode"], meta["after_mode"]) == (0o600, 0o600)
    target.chmod(0o640)
    undo = {**params, "undo_snapshot_id": snap}
    assert run(write_file(None, undo, ctx))["ok"] is False
    assert target.read_bytes() == b"new" and target.stat().st_mode & 0o777 == 0o640
    for field in ("mode_policy", "before_mode", "after_mode"):
        meta.pop(field)
    if policy:
        meta["mode_policy"] = policy
    meta_path.write_text(json.dumps(meta))
    restored = run(write_file(None, undo, ctx))
    assert restored["ok"] and restored["restored_scope"] == "content_only"
    assert target.read_bytes() == b"original" and target.stat().st_mode & 0o777 == 0o640


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX file modes")
@pytest.mark.parametrize("legacy", [False, True])
def test_removed_file_mode_is_verified_before_reporting_undo(tmp_path, legacy):
    import json

    target = tmp_path / "private.sh"
    target.write_bytes(b"old\n")
    target.chmod(0o750)
    ctx = {"workspace_root": str(tmp_path)}

    async def git_run(args, *, cwd, timeout, env=None):
        result = subprocess.run(
            args,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            env={**os.environ, **(env or {})},
        )
        return {"ok": result.returncode == 0, "stdout": result.stdout, "stderr": result.stderr}

    params = {"confirm": True, "path": target.name}
    patch = "--- a/private.sh\n+++ /dev/null\n@@ -1 +0,0 @@\n-old\n"
    receipt = run(
        patch_file(WorkspacePorts(root=tmp_path, run=git_run), {**params, "patch": patch}, ctx)
    )
    assert receipt["ok"] and not target.exists()
    snap = receipt["snapshot_id"]
    if legacy:
        path = preview.snapshot_root(target, ctx) / f"{snap}.json"
        meta = json.loads(path.read_text())
        for field in ("mode_policy", "before_mode", "after_mode"):
            meta.pop(field)
        path.write_text(json.dumps(meta))
    undo = run(write_file(None, {**params, "undo_snapshot_id": snap}, ctx))
    if legacy:
        assert not undo["ok"] and not target.exists()
    else:
        assert undo["ok"] and undo["restored_scope"] == "content_and_posix_mode"
        assert target.read_bytes() == b"old\n" and target.stat().st_mode & 0o777 == 0o750


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX file modes")
@pytest.mark.parametrize("mode", [0o600, 0o640, 0o750, 0o644])
def test_content_patch_preserves_mode_through_git_and_undo(tmp_path, mode):
    root = tmp_path / "work"
    target = root / "nested" / "private.txt"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"old\n")
    target.chmod(mode)
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    path = "nested/private.txt"
    patch = f"--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n-old\n+new\n"
    ctx = {"workspace_root": str(root)}

    async def git_run(args, *, cwd, timeout, env=None):
        result = subprocess.run(
            args,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            env={**os.environ, **(env or {})},
        )
        if "--check" not in args:
            assert cwd != root and cwd.stat().st_mode & 0o777 == 0o700
            assert target.read_bytes() == b"old\n" and target.stat().st_mode & 0o777 == mode
            assert (cwd / path).read_bytes() == b"new\n"
        return {"ok": result.returncode == 0, "stdout": result.stdout, "stderr": result.stderr}

    ports = WorkspacePorts(root=root, run=git_run)
    result = run(patch_file(ports, {"confirm": True, "path": path, "patch": patch}, ctx))
    assert (
        result["ok"] and target.read_bytes() == b"new\n" and target.stat().st_mode & 0o777 == mode
    )
    restored = run(
        write_file(
            None, {"confirm": True, "path": path, "undo_snapshot_id": result["snapshot_id"]}, ctx
        )
    )
    assert (
        restored["ok"] and target.read_bytes() == b"old\n" and target.stat().st_mode & 0o777 == mode
    )
    assert not list(target.parent.glob(".xc-patch-*"))


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX file modes")
def test_private_patch_rechecks_external_mode_before_publishing(tmp_path):
    target = tmp_path / "notes"
    target.write_bytes(b"old\n")
    target.chmod(0o640)
    ctx = {"workspace_root": str(tmp_path)}

    async def git_run(args, *, cwd, timeout, env=None):
        result = subprocess.run(
            args,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            env={**os.environ, **(env or {})},
        )
        if "--check" not in args:
            target.chmod(0o600)
        return {"ok": result.returncode == 0, "stdout": result.stdout, "stderr": result.stderr}

    result = run(
        patch_file(
            WorkspacePorts(root=tmp_path, run=git_run),
            {
                "confirm": True,
                "path": "notes",
                "patch": "--- a/notes\n+++ b/notes\n@@ -1 +1 @@\n-old\n+new\n",
            },
            ctx,
        )
    )
    assert (
        not result["ok"]
        and target.read_bytes() == b"old\n"
        and target.stat().st_mode & 0o777 == 0o600
    )
    assert not list(target.parent.glob(".xc-patch-*"))


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX file modes")
@pytest.mark.parametrize("nested_workspace", [False, True])
@pytest.mark.parametrize("delete", [False, True])
def test_full_git_diff_is_applied_from_the_requested_workspace(tmp_path, nested_workspace, delete):
    from app.mod_sdk.employee_specialized_tools import _run_cmd

    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    root = tmp_path / "project" if nested_workspace else tmp_path
    target = root / "docs" / "note"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"old\n")
    target.chmod(0o660)
    subprocess.run(["git", "add", "--", "docs/note"], cwd=root, check=True)
    if delete:
        target.unlink()
    else:
        target.write_bytes(b"new\n")
    patch = subprocess.check_output(
        ["git", "diff", "--relative", "--", "docs/note"], cwd=root, text=True
    )
    assert patch.startswith("diff --git ")
    target.write_bytes(b"old\n")
    target.chmod(0o660)
    ports = WorkspacePorts(root=root, run=_run_cmd)
    ctx = {"workspace_root": str(root)}
    result = run(patch_file(ports, {"confirm": True, "path": "docs/note", "patch": patch}, ctx))
    assert result["ok"], result
    if delete:
        assert not target.exists()
    else:
        assert target.read_bytes() == b"new\n" and target.stat().st_mode & 0o777 == 0o660
    undo = run(
        patch_file(
            ports,
            {"confirm": True, "path": "docs/note", "undo_snapshot_id": result["snapshot_id"]},
            ctx,
        )
    )
    assert undo["ok"] and target.read_bytes() == b"old\n" and target.stat().st_mode & 0o777 == 0o660


@pytest.mark.parametrize("damage", ["missing", "different", "oversized", "unexpected-content"])
def test_snapshot_status_checks_original_before_reporting_it_retained(tmp_path, damage):
    target = tmp_path / "notes.txt"
    if damage != "unexpected-content":
        target.write_text("original")
    context = {"workspace_root": str(tmp_path), "user_id": "owner", "tenant_id": "isolated"}
    result = run(
        write_file(None, {"path": target.name, "content": "new", "confirm": True}, context)
    )
    snap = result["snapshot_id"]
    root = preview.snapshot_root(target, context)
    backup = root / f"{snap}.bak"
    metadata = root / f"{snap}.json"
    original_metadata = metadata.read_bytes()
    original_backup = backup.read_bytes()
    assert (
        preview.read_snapshot(snap, target=target, context=context)["snapshot_status"] == "retained"
    )
    if damage == "missing":
        backup.unlink()
    elif damage == "oversized":
        with backup.open("wb") as stream:
            stream.truncate(2 * 1024 * 1024 + 1)
    else:
        backup.write_bytes(b"changed evidence")
    status = preview.read_snapshot(snap, target=target, context=context)
    assert status["snapshot_status"] == "blocked"
    assert status["snapshot_reason"] == "unverifiable_snapshot_backup"
    assert not preview.restore_snapshot(snap, target, context=context)["ok"]
    assert target.read_text() == "new" and metadata.read_bytes() == original_metadata
    backup.write_bytes(original_backup)
    assert (
        preview.read_snapshot(snap, target=target, context=context)["snapshot_status"] == "retained"
    )
    assert preview.restore_snapshot(snap, target, context=context)["ok"]


@pytest.mark.parametrize("damage", ["missing-backup", "damaged-backup", "changed-metadata"])
def test_write_reports_committed_file_and_unavailable_undo(tmp_path, monkeypatch, damage):
    target = tmp_path / "note"
    target.write_bytes(b"original")
    context = {"workspace_root": str(tmp_path), "user_id": "owner", "tenant_id": "isolated"}
    root = preview.snapshot_root(target, context)
    replace = os.replace

    def interrupt_snapshot(source, destination):
        replace(source, destination)
        if destination.parent != root or destination.suffix != ".json":
            return
        backup = destination.with_suffix(".bak")
        if damage == "missing-backup":
            backup.unlink()
        elif damage == "damaged-backup":
            backup.write_bytes(b"incomplete")
        else:
            metadata = json.loads(destination.read_bytes())
            metadata["after_sha256"] = "0" * 64
            destination.write_text(json.dumps(metadata), encoding="utf-8")

    monkeypatch.setattr(preview.os, "replace", interrupt_snapshot)
    params = {"path": target.name, "confirm": True}
    receipt = run(write_file(None, {**params, "content": "new"}, context))
    assert receipt["ok"] and receipt["bytes_written"] == 3 and target.read_bytes() == b"new"
    assert receipt["snapshot_status"] == "blocked"
    assert receipt["snapshot_reason"] == (
        "unverifiable_snapshot_metadata"
        if damage == "changed-metadata"
        else "unverifiable_snapshot_backup"
    )
    undo = run(write_file(None, {**params, "undo_snapshot_id": receipt["snapshot_id"]}, context))
    assert not undo["ok"] and target.read_bytes() == b"new"


@pytest.mark.parametrize("action", ["write", "patch", "undo", "undo_new"])
def test_multi_link_target_is_not_modified_or_detached(tmp_path, action):
    target, alias = tmp_path / "notes.txt", tmp_path / "alias.txt"
    ctx = {"workspace_root": str(tmp_path)}
    params = {"path": target.name, "confirm": True}
    if action != "undo_new":
        target.write_bytes(b"old\n")
    if action.startswith("undo"):
        written = run(write_file(None, {**params, "content": "new\n"}, ctx))
        assert written["ok"]
        params["undo_snapshot_id"] = written["snapshot_id"]
    original = target.read_bytes()
    os.link(target, alias)
    identity = target.stat().st_ino

    async def unexpected(*args, **kwargs):
        pytest.fail("linked target must be refused before git runs")

    if action == "patch":
        result = run(
            patch_file(
                WorkspacePorts(root=tmp_path, run=unexpected),
                {**params, "patch": "--- a/notes.txt\n+++ b/notes.txt\n@@ -1 +1 @@\n-old\n+new\n"},
                ctx,
            )
        )
    else:
        result = run(write_file(None, {**params, "content": "changed"}, ctx))
    assert not result["ok"]
    assert result["snapshot_status"] == "blocked"
    assert result["snapshot_reason"] == "unsupported_link_target"
    assert target.read_bytes() == alias.read_bytes() == original
    assert target.stat().st_ino == alias.stat().st_ino == identity
    assert target.stat().st_nlink == 2


def test_link_added_while_opening_target_is_refused_before_truncation(tmp_path, monkeypatch):
    target, alias = tmp_path / "notes.txt", tmp_path / "alias.txt"
    target.write_bytes(b"old")
    original_open = os.open

    def linked_open(path, flags, mode=0o777, **kwargs):
        if Path(path) == target:
            os.link(target, alias)
        return original_open(path, flags, mode, **kwargs)

    monkeypatch.setattr(os, "open", linked_open)
    result = run(
        write_file(
            None,
            {"confirm": True, "path": target.name, "content": "new"},
            {"workspace_root": str(tmp_path)},
        )
    )
    assert not result["ok"]
    assert result["snapshot_reason"] == "snapshot_target_changed"
    assert target.read_bytes() == alias.read_bytes() == b"old"


def test_link_added_during_private_patch_is_refused(tmp_path):
    target, alias = tmp_path / "notes.txt", tmp_path / "alias.txt"
    target.write_bytes(b"old\n")

    async def git_run(args, *, cwd, timeout, env=None):
        result = subprocess.run(
            args,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            env={**os.environ, **(env or {})},
        )
        if "--check" not in args:
            os.link(target, alias)
        return {"ok": result.returncode == 0, "stdout": result.stdout, "stderr": result.stderr}

    result = run(
        patch_file(
            WorkspacePorts(root=tmp_path, run=git_run),
            {
                "confirm": True,
                "path": target.name,
                "patch": "--- a/notes.txt\n+++ b/notes.txt\n@@ -1 +1 @@\n-old\n+new\n",
            },
            {"workspace_root": str(tmp_path)},
        )
    )
    assert not result["ok"] and result["snapshot_reason"] == "unsupported_link_target"
    assert target.read_bytes() == alias.read_bytes() == b"old\n"
    assert target.stat().st_ino == alias.stat().st_ino


@pytest.mark.parametrize("new_file", [False, True])
def test_undo_refuses_a_replacement_with_identical_bytes_and_mode(tmp_path, new_file):
    target = tmp_path / "document"
    params = {"confirm": True, "path": target.name}
    ctx = {"workspace_root": str(tmp_path)}
    if not new_file:
        target.write_bytes(b"prior")
    written = run(write_file(None, {**params, "content": "recorded"}, ctx))
    assert written["ok"]
    replacement = tmp_path / "replacement"
    replacement.write_bytes(target.read_bytes())
    replacement.chmod(target.stat().st_mode & 0o777)
    os.replace(replacement, target)
    receipt = run(write_file(None, {**params, "undo_snapshot_id": written["snapshot_id"]}, ctx))
    assert not receipt["ok"] and receipt["snapshot_reason"] == "snapshot_target_changed"
    assert target.read_bytes() == b"recorded"


@pytest.mark.parametrize("action", ["write", "patch", "undo"])
def test_lexical_symbolic_link_is_refused_by_employee_entrypoint(tmp_path, action):
    target = tmp_path / "document"
    target.write_bytes(b"prior")
    ctx = {"workspace_root": str(tmp_path)}
    written = run(
        write_file(None, {"confirm": True, "path": target.name, "content": "recorded"}, ctx)
    )
    alias = tmp_path / "alias"
    try:
        alias.symlink_to(target.name)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Windows host does not grant symbolic link creation")
        raise
    params = {"confirm": True, "path": alias.name, "content": "changed"}
    if action == "undo":
        params["undo_snapshot_id"] = written["snapshot_id"]
    if action == "patch":
        params["patch"] = "--- a/alias\n+++ b/alias\n@@ -1 +1 @@\n-recorded\n+changed\n"
        receipt = run(patch_file(None, params, ctx))
    else:
        receipt = run(write_file(None, params, ctx))
    assert not receipt["ok"] and receipt["snapshot_reason"] == "unsupported_link_target"
    assert target.read_bytes() == b"recorded" and alias.is_symlink()


@pytest.mark.parametrize(
    ("body", "after"),
    [
        (" alpha\r\n-beta\n+BETA\n gamma\r\n", b"alpha\r\nBETA\ngamma\r\n"),
        ("-alpha\r\n+ALPHA\r\n beta\n gamma\r\n", b"ALPHA\r\nbeta\ngamma\r\n"),
        ("-alpha\n+ALPHA\n beta\n gamma\n", None),
    ],
    ids=["exact-lf", "exact-crlf", "normalized-rejected"],
)
def test_mixed_newline_patch_preflight_matches_private_apply(tmp_path, body, after):
    target = tmp_path / "notes.txt"
    original = b"alpha\r\nbeta\ngamma\r\n"
    target.write_bytes(original)
    ctx = {"workspace_root": str(tmp_path)}
    patch = "--- a/notes.txt\n+++ b/notes.txt\n@@ -1,3 +1,3 @@\n" + body
    calls = []

    async def git_run(args, *, cwd, timeout, env=None):
        calls.append(args)
        result = subprocess.run(
            [args[0], "-c", "core.autocrlf=true", *args[1:]],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            env={**os.environ, **(env or {})},
        )
        return {"ok": result.returncode == 0, "stdout": result.stdout, "stderr": result.stderr}

    ports = WorkspacePorts(root=tmp_path, run=git_run)
    params = {"confirm": True, "path": target.name}
    result = run(patch_file(ports, {**params, "patch": patch}, ctx))
    assert all(args[:3] == ["git", "-c", "core.autocrlf=false"] for args in calls)
    if after is None:
        assert not result["ok"]
        assert "patch 校验失败" in result["error"]
        assert len(calls) == 1
        assert target.read_bytes() == original
        assert not list(preview.snapshot_root(target, ctx).glob("*.bak"))
    else:
        assert result["ok"], result
        assert len(calls) == 2
        assert target.read_bytes() == after
        restored = run(
            patch_file(ports, {**params, "undo_snapshot_id": result["snapshot_id"]}, ctx)
        )
        assert restored["ok"], restored
        assert target.read_bytes() == original


@pytest.mark.parametrize(
    ("original", "body", "after"),
    [
        (b"old\r\n", "-old\n+new\n", None),
        (b"old\r\n", "-old\r\n+new\r\n", b"new\r\n"),
        (b"old\n", "-old\n+new\n", b"new\n"),
    ],
    ids=["root-attributes-disagree", "exact-crlf", "exact-lf"],
)
def test_patch_preflight_uses_same_private_copy_as_apply(tmp_path, original, body, after):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / ".gitattributes").write_text("*.txt text eol=crlf\n", encoding="utf-8")
    target = tmp_path / "notes.txt"
    target.write_bytes(original)
    ctx = {"workspace_root": str(tmp_path)}
    patch = "--- a/notes.txt\n+++ b/notes.txt\n@@ -1 +1 @@\n" + body
    calls = []

    async def git_run(args, *, cwd, timeout, env=None):
        calls.append(cwd)
        result = subprocess.run(
            [args[0], "-c", "core.autocrlf=false", *args[1:]],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            env={**os.environ, **(env or {})},
        )
        return {"ok": result.returncode == 0, "stdout": result.stdout, "stderr": result.stderr}

    params = {"confirm": True, "path": target.name}
    ports = WorkspacePorts(root=tmp_path, run=git_run)
    receipt = run(patch_file(ports, {**params, "patch": patch}, ctx))
    assert calls and calls[0].resolve() != tmp_path.resolve()
    assert not list(tmp_path.glob(".xc-patch-*"))
    if after is None:
        assert not receipt["ok"] and "patch 校验失败" in receipt["error"]
        assert len(calls) == 1 and target.read_bytes() == original
        assert not list(preview.snapshot_root(target, ctx).glob("*.bak"))
    else:
        assert receipt["ok"], receipt
        assert len(calls) == 2 and calls[0] == calls[1]
        assert target.read_bytes() == after
        assert run(patch_file(ports, {**params, "undo_snapshot_id": receipt["snapshot_id"]}, ctx))[
            "ok"
        ]
        assert target.read_bytes() == original


def test_patch_rejects_noncanonical_target_before_staging(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    target = root / "notes.txt"
    target.write_bytes(b"old\n")

    async def unexpected_git(*args, **kwargs):
        pytest.fail("noncanonical target must not reach Git or staging")

    receipt = run(
        patch_file(
            WorkspacePorts(root=root, run=unexpected_git),
            {
                "confirm": True,
                "path": "../repo/notes.txt",
                "patch": "--- a/notes.txt\n+++ b/notes.txt\n@@ -1 +1 @@\n-old\n+new\n",
            },
            {"workspace_root": str(root)},
        )
    )
    assert not receipt["ok"]
    assert target.read_bytes() == b"old\n"
    assert not list(root.glob(".xc-patch-*"))


@pytest.mark.parametrize("location", ["scope", "parent", "locks"])
def test_write_refuses_linked_snapshot_directory(tmp_path, monkeypatch, location):
    monkeypatch.delenv("XCAGI_WRITE_SNAPSHOT_LIMITS", raising=False)
    target = tmp_path / "original.txt"
    target.write_bytes(b"original")
    ctx = {"workspace_root": str(tmp_path)}
    root = preview.snapshot_root(target, ctx)
    external = tmp_path / "external"
    external.mkdir()
    sentinel = external / "sentinel"
    sentinel.write_bytes(b"unchanged")
    link = {"scope": root, "parent": root.parent, "locks": root.parent / "locks"}[location]
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        link.symlink_to(external, target_is_directory=True)
    except OSError:
        if os.name == "nt":
            pytest.skip("directory symlinks are unavailable")
        raise

    result = run(
        write_file(None, {"confirm": True, "path": target.name, "content": "changed"}, ctx)
    )
    assert result["ok"] is False
    assert result["snapshot_reason"] == "unverifiable_snapshot_scope"
    assert target.read_bytes() == b"original"
    assert list(external.iterdir()) == [sentinel]
    assert sentinel.read_bytes() == b"unchanged"


@pytest.mark.parametrize("location", ["scope", "parent"])
def test_direct_save_refuses_linked_snapshot_directory(tmp_path, monkeypatch, location):
    monkeypatch.delenv("XCAGI_WRITE_SNAPSHOT_LIMITS", raising=False)
    target = tmp_path / "original.txt"
    target.write_bytes(b"original")
    ctx = {"workspace_root": str(tmp_path)}
    root = preview.snapshot_root(target, ctx)
    external = tmp_path / "external"
    external.mkdir()
    link = root if location == "scope" else root.parent
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        link.symlink_to(external, target_is_directory=True)
    except OSError:
        if os.name == "nt":
            pytest.skip("directory symlinks are unavailable")
        raise

    with pytest.raises(preview.SnapshotBudgetBlocked) as exc:
        preview.save_snapshot(
            target.name, b"original", None, target=target, context=ctx, pending=True
        )
    assert exc.value.receipt["snapshot_reason"] == "unverifiable_snapshot_scope"
    assert list(external.iterdir()) == []
    assert target.read_bytes() == b"original"


@pytest.mark.parametrize("limited", [False, True])
@pytest.mark.parametrize("offset", [-7, 0, 9])
@pytest.mark.parametrize("future", [False, True])
def test_snapshot_read_and_undo_share_timestamp_validity(
    tmp_path, monkeypatch, limited, offset, future
):
    from datetime import UTC, datetime, timedelta, timezone

    monkeypatch.delenv("XCAGI_WRITE_SNAPSHOT_LIMITS", raising=False)
    target = tmp_path / "notes.txt"
    target.write_bytes(b"original")
    ctx = {"workspace_root": str(tmp_path)}
    root = preview.snapshot_root(target, ctx)
    if limited:
        monkeypatch.setenv(
            "XCAGI_WRITE_SNAPSHOT_LIMITS",
            json.dumps({root.name: {"max_count": 2, "max_age_seconds": 10}}),
        )
    params = {"confirm": True, "path": target.name}
    written = run(write_file(None, {**params, "content": "new"}, ctx))
    assert written["ok"] and written["snapshot_status"] == "retained"
    sid = written["snapshot_id"]
    meta_path = root / f"{sid}.json"
    backup_path = root / f"{sid}.bak"
    meta = json.loads(meta_path.read_bytes())
    created = datetime.now(UTC) + timedelta(days=1 if future else -1)
    meta["created_at"] = created.astimezone(timezone(timedelta(hours=offset))).isoformat()
    raw = json.dumps(meta).encode()
    meta_path.write_bytes(raw)
    receipt = preview.read_snapshot(sid, target=target, context=ctx)
    undo = run(write_file(None, {**params, "undo_snapshot_id": sid}, ctx))
    if future:
        assert receipt is None
        assert not undo["ok"] and target.read_bytes() == b"new"
    else:
        assert receipt["snapshot_status"] == "retained"
        assert receipt.get("retention_window_elapsed") is (True if limited else None)
        assert undo["ok"] and target.read_bytes() == b"original"
    assert meta_path.read_bytes() == raw
    assert backup_path.read_bytes() == b"original"
