from __future__ import annotations

import hashlib

import modstore_server.catalog_store as catalog_store
from modstore_server.workbench import employee_packages as ep


def test_bump_and_next_writable_version():
    assert ep._bump_patch_version("1.0.0") == "1.0.1"
    assert ep._bump_patch_version("v2.3.9") == "2.3.10"
    assert ep._bump_patch_version("draft-x") == "1.0.0"
    assert ep._next_writable_version("1.0.0", {"1.0.0"}) == "1.0.1"
    assert ep._next_writable_version("1.0.0", {"1.0.0", "1.0.1"}) == "1.0.2"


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
