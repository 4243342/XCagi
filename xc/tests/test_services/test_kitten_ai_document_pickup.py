"""Tests for app.domain.shared_services.kitten_ai_document.pickup — document pickup store/pop."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from app.domain.shared_services.kitten_ai_document.pickup import (
    _pickup_base_dir,
    _prune_disk,
    _sanitize_token,
    pop_document_pickup,
    store_document_pickup,
)

# ---------------------------------------------------------------------------
# _sanitize_token
# ---------------------------------------------------------------------------


class TestSanitizeToken:
    def test_valid_token(self):
        assert _sanitize_token("abc123XYZ") == "abc123XYZ"

    def test_valid_with_underscore_hyphen(self):
        assert _sanitize_token("abc_123-XYZ") == "abc_123-XYZ"

    def test_strips_whitespace(self):
        assert _sanitize_token("  abc  ") == "abc"

    def test_rejects_path_traversal(self):
        assert _sanitize_token("../etc/passwd") is None

    def test_rejects_absolute_path(self):
        assert _sanitize_token("/etc/passwd") is None

    def test_rejects_backslash(self):
        assert _sanitize_token("dir\\file") is None

    def test_empty_string(self):
        assert _sanitize_token("") is None

    def test_none_returns_none(self):
        assert _sanitize_token(None) is None

    def test_too_long_token(self):
        assert _sanitize_token("a" * 129) is None


# ---------------------------------------------------------------------------
# _pickup_base_dir
# ---------------------------------------------------------------------------


class TestPickupBaseDir:
    @pytest.mark.parametrize("env_name", ["KITTEN_PICKUP_DIR", "WORKSPACE_ROOT"])
    def test_returns_writable_path(self, monkeypatch, env_name):
        monkeypatch.delenv("KITTEN_PICKUP_DIR", raising=False)
        monkeypatch.delenv("WORKSPACE_ROOT", raising=False)
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {env_name: tmp}):
                # Reset cached value
                import app.domain.shared_services.kitten_ai_document.pickup as mod

                monkeypatch.setattr(mod, "_CACHED_BASE", None)
                result = _pickup_base_dir()
            assert isinstance(result, Path)
            assert result.exists()
            expected = (
                Path(tmp)
                if env_name == "KITTEN_PICKUP_DIR"
                else Path(tmp) / ".runtime/kitten_document_pickup"
            )
            assert result == expected
            mod._CACHED_BASE = None

    def test_fallback_to_temp(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("KITTEN_PICKUP_DIR", None)
            os.environ.pop("WORKSPACE_ROOT", None)
            import app.domain.shared_services.kitten_ai_document.pickup as mod

            mod._CACHED_BASE = None
            result = _pickup_base_dir()
            assert isinstance(result, Path)
            mod._CACHED_BASE = None


# ---------------------------------------------------------------------------
# _prune_disk
# ---------------------------------------------------------------------------


class TestPruneDisk:
    def test_removes_expired_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            # Create an expired entry
            expired_dir = base / "expired_tok"
            expired_dir.mkdir()
            meta = {"ts": time.time() - 99999, "file_name": "old.bin", "mime": "text/plain"}
            (expired_dir / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
            (expired_dir / "data.bin").write_bytes(b"old data")

            _prune_disk(base)
            assert not expired_dir.exists()

    def test_keeps_fresh_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fresh_dir = base / "fresh_tok"
            fresh_dir.mkdir()
            meta = {"ts": time.time(), "file_name": "new.bin", "mime": "text/plain"}
            (fresh_dir / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
            (fresh_dir / "data.bin").write_bytes(b"new data")

            _prune_disk(base)
            assert fresh_dir.exists()


# ---------------------------------------------------------------------------
# store_document_pickup / pop_document_pickup
# ---------------------------------------------------------------------------


class TestStoreAndPopDocumentPickup:
    def test_store_and_pop_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"KITTEN_PICKUP_DIR": tmp}):
                import app.domain.shared_services.kitten_ai_document.pickup as mod

                mod._CACHED_BASE = None

                content = b"hello world document"
                token = store_document_pickup(content, "report.pdf", "application/pdf")
                assert isinstance(token, str)
                assert len(token) > 0

                result = pop_document_pickup(token)
                assert result is not None
                popped_content, fname, mime = result
                assert popped_content == content
                assert fname == "report.pdf"
                assert mime == "application/pdf"

                mod._CACHED_BASE = None

    def test_pop_nonexistent_token_returns_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"KITTEN_PICKUP_DIR": tmp}):
                import app.domain.shared_services.kitten_ai_document.pickup as mod

                mod._CACHED_BASE = None

                result = pop_document_pickup("nonexistent_token_12345")
                assert result is None

                mod._CACHED_BASE = None

    def test_pop_empty_token_returns_none(self):
        result = pop_document_pickup("")
        assert result is None

    def test_pop_invalid_token_returns_none(self):
        result = pop_document_pickup("../../etc/passwd")
        assert result is None

    def test_pop_twice_returns_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"KITTEN_PICKUP_DIR": tmp}):
                import app.domain.shared_services.kitten_ai_document.pickup as mod

                mod._CACHED_BASE = None

                token = store_document_pickup(b"data", "f.txt", "text/plain")
                result1 = pop_document_pickup(token)
                assert result1 is not None
                result2 = pop_document_pickup(token)
                assert result2 is None

                mod._CACHED_BASE = None

    def test_store_large_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"KITTEN_PICKUP_DIR": tmp}):
                import app.domain.shared_services.kitten_ai_document.pickup as mod

                mod._CACHED_BASE = None

                content = b"x" * 1024 * 100  # 100KB
                token = store_document_pickup(content, "big.bin", "application/octet-stream")
                result = pop_document_pickup(token)
                assert result is not None
                assert len(result[0]) == 1024 * 100

                mod._CACHED_BASE = None


@pytest.mark.parametrize("moved", [False, True])
def test_next_document_recovers_after_pickup_directory_cleanup(tmp_path, monkeypatch, moved):
    from app.domain.shared_services.kitten_ai_document import pickup

    monkeypatch.setattr(pickup, "_CACHED_BASE", None)
    monkeypatch.delenv("KITTEN_PICKUP_DIR", raising=False)
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path / "first"))
    token = store_document_pickup(b"one", "one.txt", "text/plain")
    assert pop_document_pickup(token) == (b"one", "one.txt", "text/plain")
    base = _pickup_base_dir()
    # Fixed lock-slot files may remain after a successful consume.
    shutil.rmtree(base)
    current = tmp_path / ("second" if moved else "first")
    monkeypatch.setenv("WORKSPACE_ROOT", str(current))
    second = store_document_pickup(b"two", "two.txt", "text/plain")
    assert _pickup_base_dir() == current / ".runtime" / "kitten_document_pickup"
    assert pop_document_pickup(token) is None
    assert pop_document_pickup(second) == (b"two", "two.txt", "text/plain")
    assert pop_document_pickup(second) is None


def test_cleanup_between_directory_check_and_first_write(tmp_path, monkeypatch):
    from app.domain.shared_services.kitten_ai_document import pickup

    monkeypatch.setattr(pickup, "_CACHED_BASE", None)
    monkeypatch.setenv("KITTEN_PICKUP_DIR", str(tmp_path / "pickup"))
    base = _pickup_base_dir()
    create = Path.mkdir
    attempts = []

    def cleanup_once(path, *args, **kwargs):
        if path.parent == base:
            if not attempts:
                base.rmdir()
            attempts.append(path)
        return create(path, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", cleanup_once)
    token = store_document_pickup(b"document", "report.txt", "text/plain")
    assert len(attempts) == 2
    assert list(base.iterdir()) == [base / token]
    assert pop_document_pickup(token) == (b"document", "report.txt", "text/plain")
    assert pop_document_pickup(token) is None


@pytest.mark.parametrize("pause", ["meta", "data"])
def test_parallel_pickups_never_publish_or_prune_an_incomplete_document(
    tmp_path, monkeypatch, pause
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from app.domain.shared_services.kitten_ai_document import pickup

    monkeypatch.setattr(pickup, "_CACHED_BASE", tmp_path)
    paused = Event()
    release = Event()
    method = "write_text" if pause == "meta" else "write_bytes"
    original = getattr(Path, method)

    def wait_before_first_write(path, *args, **kwargs):
        if path.name in {"meta.json", "data.bin"} and not paused.is_set():
            paused.set()
            assert release.wait(timeout=10)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, method, wait_before_first_write)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(store_document_pickup, b"one", "one.txt", "text/plain")
        try:
            assert paused.wait(timeout=10)
            second = pool.submit(store_document_pickup, b"two", "two.txt", "text/plain").result(
                timeout=5
            )
            visible = [path.name for path in tmp_path.iterdir() if not path.name.startswith(".")]
            assert pop_document_pickup(second) == (b"two", "two.txt", "text/plain")
        finally:
            release.set()
        token = first.result(timeout=5)
    assert visible == [second]
    assert pop_document_pickup(token) == (b"one", "one.txt", "text/plain")
    assert pop_document_pickup(token) is None
    assert all(p.is_file() and p.name.startswith(".consume-lock.") for p in tmp_path.iterdir())


def test_failed_data_write_cleans_only_its_unpublished_directory(tmp_path, monkeypatch):
    from app.domain.shared_services.kitten_ai_document import pickup

    monkeypatch.setattr(pickup, "_CACHED_BASE", tmp_path)
    first = store_document_pickup(b"one", "one.txt", "text/plain")

    def fail(*args, **kwargs):
        raise OSError("simulated storage failure")

    monkeypatch.setattr(Path, "write_bytes", fail)
    with pytest.raises(OSError, match="simulated storage failure"):
        store_document_pickup(b"two", "two.txt", "text/plain")
    assert list(tmp_path.iterdir()) == [tmp_path / first]
    assert pop_document_pickup(first) == (b"one", "one.txt", "text/plain")


def test_prune_recovers_only_expired_pickup_staging_directories(tmp_path):
    stale = tmp_path / (".writing." + "a" * 32)
    active = tmp_path / (".writing." + "b" * 32)
    unrelated = tmp_path / ".writing.notes"
    for path in (stale, active, unrelated):
        path.mkdir()
    for path in (stale, unrelated):
        os.utime(path, (1, 1))
    _prune_disk(tmp_path)
    assert not stale.exists()
    assert active.exists() and unrelated.exists()


def test_pickup_collision_keeps_both_original_contents(tmp_path, monkeypatch):
    from app.domain.shared_services.kitten_ai_document import pickup

    monkeypatch.setattr(pickup, "_CACHED_BASE", tmp_path)
    first = store_document_pickup(b"one", "one.txt", "text/plain")
    choices = iter([first, "second"])
    monkeypatch.setattr(pickup.secrets, "token_urlsafe", lambda _: next(choices))
    second = store_document_pickup(b"two", "two.txt", "text/plain")
    assert pop_document_pickup(first) == (b"one", "one.txt", "text/plain")
    assert pop_document_pickup(second) == (b"two", "two.txt", "text/plain")
