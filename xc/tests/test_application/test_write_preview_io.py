"""Unknown I/O outcomes retain the original bounded pending snapshots."""

import pytest

from app.mod_sdk.employee_tools import write_preview as preview
from app.mod_sdk.employee_tools.workspace import write_file
from tests.test_application.test_write_preview import _runtime as _runtime
from tests.test_application.test_write_preview import run


@pytest.mark.parametrize("phase", ["before", "truncate", "partial", "flush"])
@pytest.mark.parametrize("has_snapshot", [True, False])
def test_write_io_failure_keeps_unknown_receipt(tmp_path, monkeypatch, phase, has_snapshot):
    from app.mod_sdk.employee_tools import workspace

    monkeypatch.delenv("XCAGI_WRITE_SNAPSHOT_LIMITS", raising=False)
    target = tmp_path / "notes.txt"
    original = b"original" if has_snapshot else b"x" * (2 * 1024 * 1024 + 1)
    target.write_bytes(original)
    ctx = {"workspace_root": str(tmp_path), "tenant_id": "a"}

    def fail_write(target, content, **kwargs):
        if phase == "before":
            raise OSError("injected before write")
        with target.open("r+b") as stream:
            stream.truncate(0)
            if phase == "truncate":
                raise OSError("injected after truncate")
            stream.write(content[:2] if phase == "partial" else content)
            stream.flush()
            raise OSError("injected write or flush failure")

    monkeypatch.setattr(workspace, "write_snapshot_bytes", fail_write)
    result = run(
        write_file(None, {"confirm": True, "path": target.name, "content": "changed"}, ctx)
    )
    assert not result["ok"]
    assert result["retryable"] is False
    assert result["outcome_unknown"] is True
    assert result["reconciliation_required"] is True
    assert result["execution"] == {"outcome": "unknown", "committed": None}
    assert result["snapshot_status"] == "blocked"
    assert result["snapshot_reason"] == "target_write_io_failed"
    expected = {"before": original, "truncate": b"", "partial": b"ch", "flush": b"changed"}
    assert target.read_bytes() == expected[phase]
    if has_snapshot:
        snapshot_id = result["snapshot_id"]
        root = preview.snapshot_root(target, ctx)
        assert (root / f"{snapshot_id}.bak").read_bytes() == original
        assert preview.read_snapshot(snapshot_id, target=target, context=ctx)["pending"]
        other = {**ctx, "tenant_id": "b"}
        assert preview.read_snapshot(snapshot_id, target=target, context=other) is None
        undo = run(
            write_file(
                None, {"confirm": True, "path": target.name, "undo_snapshot_id": snapshot_id}, ctx
            )
        )
        assert not undo["ok"]
        assert target.read_bytes() == expected[phase]
    else:
        assert "snapshot_id" not in result
        assert result["snapshot_skipped"] == "文件过大"


@pytest.mark.parametrize(
    "phase",
    [
        "partial",
        "write_io",
        "readback_io",
        "readback_mismatch",
        "delete_io",
        "delete_mismatch",
        "preflight_io",
        "normal",
        "normal_delete",
        "changed",
    ],
)
def test_undo_io_receipt_preserves_snapshot(tmp_path, monkeypatch, phase):
    target = tmp_path / "undo.txt"
    created = phase.startswith("delete") or phase == "normal_delete"
    if not created:
        target.write_bytes(b"old")
    ctx = {"workspace_root": str(tmp_path), "tenant_id": "a"}
    params = {"confirm": True, "path": target.name}
    written = run(write_file(None, {**params, "content": "new"}, ctx))
    assert written["ok"]
    snapshot_id = written["snapshot_id"]
    root = preview.snapshot_root(target, ctx)
    metadata = root / f"{snapshot_id}.json"
    original_meta = metadata.read_bytes()
    path_type = type(target)
    read_bytes = path_type.read_bytes
    unlink = path_type.unlink
    write_bytes = preview.write_snapshot_bytes

    def fail_write(path, content, **kwargs):
        if phase == "partial":
            path.write_bytes(content[:1])
            raise OSError("partial undo")
        if phase == "write_io":
            raise OSError("undo write failure")
        write_bytes(path, content, **kwargs)
        if phase == "readback_mismatch":
            path.write_bytes(b"other")

    def fail_read(path):
        data = read_bytes(path)
        if path == target and (
            phase == "preflight_io" or (phase == "readback_io" and data == b"old")
        ):
            raise OSError("undo read failure")
        return data

    def fail_unlink(path, *args, **kwargs):
        if path == target and phase == "delete_mismatch":
            return
        unlink(path, *args, **kwargs)
        if path == target and phase == "delete_io":
            raise OSError("undo deletion failure")

    if phase == "changed":
        target.write_bytes(b"changed")
    monkeypatch.setattr(preview, "write_snapshot_bytes", fail_write)
    monkeypatch.setattr(path_type, "read_bytes", fail_read)
    monkeypatch.setattr(path_type, "unlink", fail_unlink)
    result = run(write_file(None, {**params, "undo_snapshot_id": snapshot_id}, ctx))
    if phase in ("normal", "normal_delete"):
        assert result["ok"]
        assert not target.exists() if created else read_bytes(target) == b"old"
    elif phase in ("preflight_io", "changed"):
        assert not result["ok"]
        assert not result.get("outcome_unknown")
        assert read_bytes(target) == (b"new" if phase == "preflight_io" else b"changed")
    else:
        assert not result["ok"]
        assert result["snapshot_id"] == snapshot_id
        assert result["snapshot_status"] == "blocked"
        assert result["snapshot_reason"] == "undo_target_io_failed"
        assert result["retryable"] is False
        assert result["outcome_unknown"] is True
        assert result["reconciliation_required"] is True
        assert result["execution"] == {"outcome": "unknown", "committed": None}
    assert read_bytes(metadata) == original_meta
    assert read_bytes(root / f"{snapshot_id}.bak") == (b"" if created else b"old")


@pytest.mark.parametrize("phase", ["normal", "identity", "link"])
def test_undo_recreate_identity_failure_keeps_unknown_receipt(tmp_path, monkeypatch, phase):
    monkeypatch.delenv("XCAGI_WRITE_SNAPSHOT_LIMITS", raising=False)
    target = tmp_path.resolve() / "deleted.txt"
    original = b"old"
    target.write_bytes(original)
    ctx = {"workspace_root": str(target.parent), "tenant_id": "a"}
    prepared = preview.prepare_snapshot(target.name, original, target=target, context=ctx)
    target.unlink()
    receipt = preview.snapshot_payload(
        target.name, original, None, target=target, context=ctx, prepared=prepared
    )
    snapshot_id = receipt["snapshot_id"]
    root = preview.snapshot_root(target, ctx)
    metadata = root / f"{snapshot_id}.json"
    original_meta = metadata.read_bytes()
    single_link_stat = preview.single_link_stat

    def fail_after_create(path):
        if phase != "normal" and path == target and path.exists():
            reason = "snapshot_target_changed" if phase == "identity" else "unsupported_link_target"
            raise preview.SnapshotTargetBlocked(reason)
        return single_link_stat(path)

    monkeypatch.setattr(preview, "single_link_stat", fail_after_create)
    result = run(
        write_file(
            None, {"confirm": True, "path": target.name, "undo_snapshot_id": snapshot_id}, ctx
        )
    )
    if phase == "normal":
        assert result["ok"]
        assert target.read_bytes() == original
    else:
        # The real O_CREAT helper has already published an empty target.
        assert target.is_file() and target.read_bytes() == b""
        assert not result["ok"]
        assert result["snapshot_id"] == snapshot_id
        assert result["snapshot_status"] == "blocked"
        assert result["snapshot_reason"] == "undo_target_io_failed"
        assert result["retryable"] is False
        assert result["outcome_unknown"] is True
        assert result["reconciliation_required"] is True
        assert result["execution"] == {"outcome": "unknown", "committed": None}
    assert metadata.read_bytes() == original_meta
    assert (root / f"{snapshot_id}.bak").read_bytes() == original

@pytest.mark.parametrize("shape", ["array", "object"])
def test_deep_snapshot_json_preserves_originals(tmp_path, monkeypatch, shape):
    from datetime import UTC, datetime

    monkeypatch.delenv("XCAGI_WRITE_SNAPSHOT_LIMITS", raising=False)
    target = tmp_path.resolve() / "deep.txt"
    target.write_bytes(b"original")
    ctx = {"workspace_root": str(target.parent), "tenant_id": "a"}
    root = preview.snapshot_root(target, ctx)
    depth = 10_000
    nested = "[" * depth + "0" + "]" * depth
    if shape == "object":
        nested = '{"a":' * depth + "0" + "}" * depth
    # Windows limits an individual environment variable to about 32 KiB.
    config_value = nested if shape == "array" else '{"a":' * 5000 + "0" + "}" * 5000
    config = '{"' + root.name + '":{"max_count":' + config_value + "}}"
    monkeypatch.setenv("XCAGI_WRITE_SNAPSHOT_LIMITS", config)
    with pytest.raises(preview.SnapshotBudgetBlocked) as exc:
        preview.prepare_snapshot(target.name, b"original", target=target, context=ctx)
    assert exc.value.receipt["snapshot_reason"] == "invalid_host_snapshot_budget"
    assert target.read_bytes() == b"original"
    assert not list(root.glob("*.json"))
    assert not list(root.glob("*.bak"))

    monkeypatch.delenv("XCAGI_WRITE_SNAPSHOT_LIMITS")
    prepared = preview.prepare_snapshot(target.name, b"original", target=target, context=ctx)
    target.write_bytes(b"changed")
    receipt = preview.snapshot_payload(
        target.name, b"original", b"changed", target=target, context=ctx, prepared=prepared
    )
    snapshot_id = receipt["snapshot_id"]
    saved = preview.read_snapshot(snapshot_id, target=target, context=ctx)
    assert saved is not None and saved["snapshot_status"] == "retained"

    metadata = root / f"{snapshot_id}.json"
    backup = root / f"{snapshot_id}.bak"
    metadata.write_text(nested, encoding="utf-8")
    assert metadata.stat().st_size < 65536
    assert preview.read_snapshot(snapshot_id, target=target, context=ctx) is None
    assert not preview.restore_snapshot(snapshot_id, target, context=ctx)["ok"]
    with pytest.raises(preview.SnapshotBudgetBlocked) as exc:
        preview._snapshot_usage(root, {"max_count": 10}, now=datetime.now(UTC))
    assert exc.value.receipt["snapshot_reason"] == "unverifiable_snapshot_scope"
    assert metadata.read_text(encoding="utf-8") == nested
    assert backup.read_bytes() == b"original"
    assert target.read_bytes() == b"changed"


@pytest.mark.parametrize("phase", ["normal", "identity", "link", "existing", "missing_preflight"])
def test_new_file_identity_failure_retains_pending_receipt(tmp_path, monkeypatch, phase):
    from app.mod_sdk.employee_tools import workspace

    monkeypatch.delenv("XCAGI_WRITE_SNAPSHOT_LIMITS", raising=False)
    target = tmp_path.resolve() / "new.txt"
    ctx = {"workspace_root": str(target.parent), "tenant_id": "a"}
    if phase == "existing":
        target.write_bytes(b"original")
    single_link_stat = preview.single_link_stat
    write_snapshot_bytes = workspace.write_snapshot_bytes

    def fail_after_create(path):
        if phase in ("identity", "link") and path == target and path.exists():
            reason = "snapshot_target_changed" if phase == "identity" else "unsupported_link_target"
            raise preview.SnapshotTargetBlocked(reason)
        return single_link_stat(path)

    def fail_preflight(path, content, **kwargs):
        if phase in ("existing", "missing_preflight"):
            raise preview.SnapshotTargetBlocked("snapshot_target_changed")
        return write_snapshot_bytes(path, content, **kwargs)

    monkeypatch.setattr(preview, "single_link_stat", fail_after_create)
    monkeypatch.setattr(workspace, "write_snapshot_bytes", fail_preflight)
    result = run(
        write_file(None, {"confirm": True, "path": target.name, "content": "changed"}, ctx)
    )
    if phase == "normal":
        assert result["ok"] and target.read_bytes() == b"changed"
    elif phase == "existing":
        assert not result["ok"] and not result.get("outcome_unknown")
        assert target.read_bytes() == b"original"
    else:
        if phase == "missing_preflight":
            assert not target.exists()
        else:
            # The real O_CREAT helper already published an empty target.
            assert target.read_bytes() == b""
        assert not result["ok"]
        assert result["snapshot_status"] == "blocked"
        assert result["snapshot_reason"] == "target_write_io_failed"
        assert result["retryable"] is False
        assert result["outcome_unknown"] is True
        assert result["reconciliation_required"] is True
        assert result["execution"] == {"outcome": "unknown", "committed": None}
        snapshot_id = result["snapshot_id"]
        root = preview.snapshot_root(target, ctx)
        assert (root / f"{snapshot_id}.bak").read_bytes() == b""
        saved = preview.read_snapshot(snapshot_id, target=target, context=ctx)
        assert saved["pending"] and not saved["existed"]


@pytest.mark.parametrize(
    "config",
    [
        '{"SCOPE":{"max_count":0},"SCOPE":{"max_count":10}}',
        '{"SCOPE":{"max_count":0,"max_count":10}}',
        r'{"SCOPE":{"max_count":0,"max_\u0063ount":10}}',
        '{"SCOPE":{"max_count":10},"other":{"max_count":NaN}}',
    ],
)
def test_ambiguous_snapshot_budget_is_rejected(tmp_path, monkeypatch, config):
    target = tmp_path.resolve() / "budget.txt"
    target.write_bytes(b"original")
    ctx = {"workspace_root": str(target.parent), "tenant_id": "a"}
    root = preview.snapshot_root(target, ctx)
    monkeypatch.setenv("XCAGI_WRITE_SNAPSHOT_LIMITS", config.replace("SCOPE", root.name))

    with pytest.raises(preview.SnapshotBudgetBlocked) as exc:
        preview.prepare_snapshot(target.name, b"original", target=target, context=ctx)

    assert exc.value.receipt["snapshot_reason"] == "invalid_host_snapshot_budget"
    assert not list(root.glob("*.json"))
    assert not list(root.glob("*.bak"))
    assert target.read_bytes() == b"original"


@pytest.mark.parametrize(
    "prefix",
    [
        '"pending":true,',
        '"pending":false,',
        r'"pend\u0069ng":true,',
        '"extra":NaN,',
        '"extra":1e999,',
    ],
)
def test_ambiguous_snapshot_metadata_is_rejected(tmp_path, monkeypatch, prefix):
    from datetime import UTC, datetime

    monkeypatch.delenv("XCAGI_WRITE_SNAPSHOT_LIMITS", raising=False)
    target = tmp_path.resolve() / "record.txt"
    target.write_bytes(b"original")
    ctx = {"workspace_root": str(target.parent), "tenant_id": "a"}
    root = preview.snapshot_root(target, ctx)
    prepared = preview.prepare_snapshot(target.name, b"original", target=target, context=ctx)
    target.write_bytes(b"changed")
    receipt = preview.snapshot_payload(
        target.name, b"original", b"changed", target=target, context=ctx, prepared=prepared
    )
    snapshot_id = receipt["snapshot_id"]
    assert preview.read_snapshot(snapshot_id, target=target, context=ctx)["pending"] is False

    metadata = root / f"{snapshot_id}.json"
    original = metadata.read_text(encoding="utf-8")
    assert original.startswith("{")
    damaged = "{" + prefix + original[1:]
    metadata.write_text(damaged, encoding="utf-8")

    assert preview.read_snapshot(snapshot_id, target=target, context=ctx) is None
    assert not preview.restore_snapshot(snapshot_id, target, context=ctx)["ok"]
    with pytest.raises(preview.SnapshotBudgetBlocked) as exc:
        preview._snapshot_usage(root, {"max_count": 10}, now=datetime.now(UTC))
    assert exc.value.receipt["snapshot_reason"] == "unverifiable_snapshot_scope"
    assert metadata.read_text(encoding="utf-8") == damaged
    assert (root / f"{snapshot_id}.bak").read_bytes() == b"original"
    assert target.read_bytes() == b"changed"
