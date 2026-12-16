"""Employee snapshot publication failure and reconciliation regressions."""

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


@pytest.mark.parametrize("action", ["write", "patch", "delete"])
@pytest.mark.parametrize("failure", ["temp", "dump", "replace"])
def test_final_snapshot_publication_failure_retains_committed_write(
    tmp_path, monkeypatch, action, failure
):
    target = tmp_path / "note"
    target.write_bytes(b"old\n")
    ctx = {"workspace_root": str(tmp_path), "user_id": "owner", "tenant_id": "isolated"}
    root = preview.snapshot_root(target, ctx)
    named_temp, dump, replace = preview.tempfile.NamedTemporaryFile, json.dump, os.replace

    def fail_temp(*args, **kwargs):
        if kwargs.get("dir") == root and failure == "temp":
            raise OSError("snapshot temp failure")
        return named_temp(*args, **kwargs)

    def fail_dump(*args, **kwargs):
        if failure == "dump":
            raise OSError("snapshot dump failure")
        return dump(*args, **kwargs)

    def fail_replace(source, destination):
        if Path(destination).parent == root and failure == "replace":
            raise OSError("snapshot replace failure")
        return replace(source, destination)

    monkeypatch.setattr(preview.tempfile, "NamedTemporaryFile", fail_temp)
    monkeypatch.setattr(preview.json, "dump", fail_dump)
    monkeypatch.setattr(preview.os, "replace", fail_replace)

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

    params = {"path": target.name, "confirm": True}
    if action == "write":
        receipt = run(write_file(None, {**params, "content": "new\n"}, ctx))
    else:
        patch = (
            "--- a/note\n+++ /dev/null\n@@ -1 +0,0 @@\n-old\n"
            if action == "delete"
            else "--- a/note\n+++ b/note\n@@ -1 +1 @@\n-old\n+new\n"
        )
        receipt = run(
            patch_file(WorkspacePorts(root=tmp_path, run=git_run), {**params, "patch": patch}, ctx)
        )
    assert receipt["ok"] and receipt["snapshot_status"] == "blocked"
    assert receipt["snapshot_reason"] == "snapshot_publication_failed"
    assert receipt["retryable"] is False and receipt["reconciliation_required"] is True
    snap = receipt["snapshot_id"]
    assert json.loads((root / f"{snap}.json").read_bytes())["pending"] is True
    assert (root / f"{snap}.bak").read_bytes() == b"old\n"
    assert not run(write_file(None, {**params, "undo_snapshot_id": snap}, ctx))["ok"]
    if action == "delete":
        assert not target.exists()
    else:
        assert target.read_bytes() == b"new\n"


@pytest.mark.parametrize("mutation", ["changed", "removed", "replaced", "unreadable", "fifo_race"])
def test_publication_failure_without_target_evidence_is_unknown(tmp_path, monkeypatch, mutation):
    target = tmp_path / "note"
    target.write_bytes(b"old")
    ctx = {"workspace_root": str(tmp_path)}
    root = preview.snapshot_root(target, ctx)
    replace = os.replace
    original_open = os.open
    if mutation == "fifo_race" and not hasattr(os, "mkfifo"):
        pytest.skip("requires POSIX FIFO")

    def fail_replace(source, destination):
        if Path(destination).parent != root:
            return replace(source, destination)
        if mutation == "changed":
            target.write_bytes(b"other")
        elif mutation == "removed":
            target.unlink()
        elif mutation == "replaced":
            replacement = tmp_path / "replacement"
            replacement.write_bytes(b"new")
            replace(replacement, target)
        elif mutation == "unreadable":

            def fail_read(path, *args, **kwargs):
                if path == target:
                    raise OSError("target read failure")
                return original_open(path, *args, **kwargs)

            monkeypatch.setattr(os, "open", fail_read)
        else:

            def race_open(path, flags, *args, **kwargs):
                if path == target:
                    assert flags & os.O_NONBLOCK
                    target.unlink()
                    os.mkfifo(target)
                return original_open(path, flags, *args, **kwargs)

            monkeypatch.setattr(os, "open", race_open)
        raise OSError("snapshot publication failed")

    monkeypatch.setattr(preview.os, "replace", fail_replace)
    receipt = run(write_file(None, {"path": "note", "content": "new", "confirm": True}, ctx))
    assert not receipt["ok"] and receipt["outcome_unknown"] is True
    assert receipt["retryable"] is False and receipt["reconciliation_required"] is True
    assert receipt["execution"] == {"outcome": "unknown", "committed": None}
    snap = receipt["snapshot_id"]
    assert json.loads((root / f"{snap}.json").read_bytes())["pending"] is True
    assert (root / f"{snap}.bak").read_bytes() == b"old"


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
