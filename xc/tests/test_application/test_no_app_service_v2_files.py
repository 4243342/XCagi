"""Architecture guard: application services must not reintroduce *_v2 files."""

from __future__ import annotations

from pathlib import Path


def test_application_layer_has_no_app_service_v2_modules() -> None:
    app_root = Path(__file__).resolve().parents[2] / "app" / "application"
    offenders = sorted(
        p.relative_to(app_root.parent.parent).as_posix()
        for p in app_root.glob("*_app_service_v2.py")
    )
    assert offenders == []


def test_v2_allowlist_has_no_exceptions() -> None:
    repo_root = Path(__file__).resolve().parents[3]
    # The legacy exception list was not migrated; neither repository layout
    # may bring it back. The application module guard above has no exceptions.
    legacy_paths = (
        repo_root / "scripts" / "ci" / "v2_versioned_py_allowlist.txt",
        repo_root / "xc" / "scripts" / "ci" / "v2_versioned_py_allowlist.txt",
    )
    assert [p for p in legacy_paths if p.exists() or p.is_symlink()] == []
