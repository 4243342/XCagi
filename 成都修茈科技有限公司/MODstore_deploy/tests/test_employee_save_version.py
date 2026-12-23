from __future__ import annotations

import hashlib

import modstore_server.catalog_store as catalog_store
from modstore_server.workbench import employee_packages as ep


def test_bump_and_next_writable_version():
    assert ep._bump_patch_version("1.0.0") == "1.0.1"
    assert ep._bump_patch_version("1.0.9") == "1.1.0"
    assert ep._bump_patch_version("v2.3.9") == "2.4.0"
    assert ep._bump_patch_version("draft-x") == "1.0.0"
    assert ep._next_writable_version("1.0.0", {"1.0.0"}) == "1.0.1"
    assert ep._next_writable_version("1.0.0", {"1.0.0", "1.0.1"}) == "1.0.2"


def test_bench_optimize_version_carry():
    from modstore_server.workbench.employee_commands import _bump_patch_version

    assert _bump_patch_version("1.0.0") == "1.0.1"
    assert _bump_patch_version("1.0.9") == "1.1.0"
    assert _bump_patch_version("1.0.24") == "1.1.0"


def test_ensure_writable_version_bumps_only_on_content_change(tmp_path, monkeypatch):
    mf = {"id": "emp1", "version": "1.0.0", "identity": {"version": "1.0.0"}}
    zip_bytes = b"zip-v1"
    sha = hashlib.sha256(zip_bytes).hexdigest()
    monkeypatch.setattr(
        catalog_store,
        "get_package",
        lambda pid, ver: {"id": pid, "version": ver, "sha256": sha},
    )
    monkeypatch.setattr(catalog_store, "list_versions", lambda pid: [{"version": "1.0.0"}])

    def persist(pack_dir, data, *, brief=""):
        return data

    def build(pid, data, *, pack_dir, brief=""):
        return f"zip-{data['version']}".encode()

    same_mf, same_zip, same_ver = ep._ensure_writable_version(
        "emp1",
        mf,
        zip_bytes,
        "1.0.0",
        tmp_path,
        brief="b",
        persist_manifest=persist,
        build_zip=build,
    )
    assert (same_ver, same_zip) == ("1.0.0", zip_bytes)
    assert same_mf is mf

    changed_mf, changed_zip, changed_ver = ep._ensure_writable_version(
        "emp1",
        mf,
        b"zip-v2",
        "1.0.0",
        tmp_path,
        brief="b",
        persist_manifest=persist,
        build_zip=build,
    )
    assert changed_ver == "1.0.1"
    assert changed_mf["version"] == "1.0.1"
    assert changed_mf["identity"]["version"] == "1.0.1"
    assert changed_zip == b"zip-1.0.1"


def test_sync_history_after_save_updates_manifest_events_and_version():
    from modstore_server.workbench import employee_drafts as ed

    class FakeDb:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    sf = lambda: FakeDb()
    ed._MEM_HISTORY.clear()
    old_manifest = {
        "id": "emp1",
        "version": "1.0.0",
        "employee_config_v2": {"cognition": {"agent": {"system_prompt": "old"}}},
    }
    events = [
        {
            "event": "stage_done",
            "stage": "design_v2",
            "data": {"cognition": {"agent": {"system_prompt": "old"}}},
        },
        {"event": "pipeline_done", "stage": "pipeline", "manifest": old_manifest},
    ]
    ed._history_upsert(
        sf,
        {
            "history_id": "hist-1",
            "user_id": 7,
            "brief": "需求",
            "suggested_id": "emp1",
            "name": "员工",
            "role": "顾问",
            "manifest": old_manifest,
            "events": events,
            "created_at": 1.0,
        },
    )
    new_manifest = {
        "id": "emp1",
        "version": "1.0.6",
        "employee_config_v2": {"cognition": {"agent": {"system_prompt": "new"}}},
    }
    ed.sync_history_after_employee_save(sf, 7, "emp1", new_manifest)
    row = ed._history_load(sf, "hist-1", 7)
    assert row is not None
    assert row["version"] == "1.0.6"
    assert row["manifest"]["employee_config_v2"]["cognition"]["agent"]["system_prompt"] == "new"
    assert row["events"][0]["data"]["cognition"]["agent"]["system_prompt"] == "new"
    assert row["events"][1]["manifest"]["version"] == "1.0.6"
    assert ed._history_list(sf, 7, 10)[0]["version"] == "1.0.6"
