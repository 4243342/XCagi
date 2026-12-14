"""Cross-process document pickup crash and lifecycle regression tests."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from app.domain.shared_services.kitten_ai_document.pickup import (
    _prune_disk,
    pop_document_pickup,
    store_document_pickup,
)


def _pickup_child(tmp_path, token, mode, nonce=""):
    import subprocess
    import sys

    from app.domain.shared_services.kitten_ai_document import pickup

    script = r"""
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from app.domain.shared_services.kitten_ai_document import pickup

token, mode, nonce, ready, release = sys.argv[1:]
if nonce:
    pickup.uuid.uuid4 = lambda: SimpleNamespace(hex=nonce)
read = Path.read_bytes
rename = Path.rename

def read_bytes(path):
    if path.name == 'data.bin' and path.parent.name.startswith('.consume'):
        if mode == 'after':
            os._exit(73)
        if mode == 'active':
            Path(ready).touch()
            deadline = time.monotonic() + 15
            while not Path(release).exists():
                if time.monotonic() >= deadline:
                    raise RuntimeError('consumer release timeout')
                time.sleep(0.02)
    return read(path)

def rename_path(path, target):
    if mode == 'before' and path.name == token:
        os._exit(75)
    return rename(path, target)

Path.read_bytes = read_bytes
Path.rename = rename_path
result = pickup.pop_document_pickup(token)
if result is not None:
    assert result == (b'payload', 'f.txt', 'text/plain')
    print('claimed', flush=True)
else:
    print('missing', flush=True)
"""
    return subprocess.Popen(
        [
            sys.executable,
            "-c",
            script,
            token,
            mode,
            nonce,
            str(tmp_path / "ready"),
            str(tmp_path / "release"),
        ],
        cwd=Path(pickup.__file__).resolve().parents[4],
        env={**os.environ, "KITTEN_PICKUP_DIR": str(tmp_path / "pickup")},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


@pytest.fixture
def pickup_crash_base(tmp_path, monkeypatch):
    from app.domain.shared_services.kitten_ai_document import pickup

    base = tmp_path / "pickup"
    base.mkdir()
    monkeypatch.setattr(pickup, "_CACHED_BASE", base)
    return base


def test_consumed_hard_exit_expires_without_restoring_token(
    tmp_path, monkeypatch, pickup_crash_base
):
    from app.domain.shared_services.kitten_ai_document import pickup

    base = pickup_crash_base
    token = store_document_pickup(b"payload", "f.txt", "text/plain")
    with _pickup_child(tmp_path, token, "after") as child:
        _, err = child.communicate(timeout=20)
        assert child.returncode == 73, err
    work = next(p for p in base.iterdir() if p.is_dir() and p.name.startswith(".consume"))
    assert (work / "data.bin").read_bytes() == b"payload"
    assert pop_document_pickup(token) is None
    _prune_disk(base)
    assert work.exists()  # Fresh consumed data is below the capacity limit.
    now = time.time() + 2 * pickup._TTL_SEC
    monkeypatch.setattr(pickup.time, "time", lambda: now)
    _prune_disk(base)
    assert not work.exists()
    assert pop_document_pickup(token) is None


def test_capacity_reclaims_consumed_crash_before_unclaimed_token(
    tmp_path, monkeypatch, pickup_crash_base
):
    from app.domain.shared_services.kitten_ai_document import pickup

    base = pickup_crash_base
    token = store_document_pickup(b"payload", "f.txt", "text/plain")
    with _pickup_child(tmp_path, token, "after") as child:
        _, err = child.communicate(timeout=20)
        assert child.returncode == 73, err
    monkeypatch.setattr(pickup, "_MAX_ITEMS", 1)
    second = store_document_pickup(b"second", "second.txt", "text/plain")
    assert not any(p.is_dir() and p.name.startswith(".consume") for p in base.iterdir())
    assert pop_document_pickup(second) == (b"second", "second.txt", "text/plain")


def test_active_consumer_survives_expiry_and_capacity_prune(
    tmp_path, monkeypatch, pickup_crash_base
):
    from app.domain.shared_services.kitten_ai_document import pickup

    base = pickup_crash_base
    token = store_document_pickup(b"payload", "f.txt", "text/plain")
    with _pickup_child(tmp_path, token, "active") as child:
        try:
            deadline = time.monotonic() + 10
            while not (tmp_path / "ready").exists() and child.poll() is None:
                assert time.monotonic() < deadline
                time.sleep(0.02)
            assert (tmp_path / "ready").exists()
            work = next(p for p in base.iterdir() if p.is_dir() and p.name.startswith(".consume"))
            now = time.time() + 2 * pickup._TTL_SEC
            with monkeypatch.context() as m:
                m.setattr(pickup.time, "time", lambda: now)
                m.setattr(pickup, "_MAX_ITEMS", 0)
                _prune_disk(base)
            assert (work / "data.bin").read_bytes() == b"payload"
            assert pop_document_pickup(token) is None
        finally:
            (tmp_path / "release").touch()
        out, err = child.communicate(timeout=20)
        assert child.returncode == 0 and out.strip() == "claimed", err
    assert not work.exists()


def test_preclaim_crash_preserves_token_and_bounds_lock_slots(tmp_path, pickup_crash_base):
    from app.domain.shared_services.kitten_ai_document import pickup

    base = pickup_crash_base
    token = store_document_pickup(b"payload", "f.txt", "text/plain")
    for prefix in ("00", "40", "80", "c0"):
        with _pickup_child(tmp_path, token, "before", prefix + "a" * 30) as child:
            _, err = child.communicate(timeout=20)
            assert child.returncode == 75, err
        assert (base / token / "data.bin").read_bytes() == b"payload"
    locks = list(base.glob(".consume-lock.*"))
    assert len(locks) <= 1
    slots = {pickup._consume_lock(base, f"{i:02x}" + "a" * 30).lock_file for i in range(256)}
    assert len(slots) == 64
    assert pop_document_pickup(token) == (b"payload", "f.txt", "text/plain")


def test_prune_preserves_legacy_and_unknown_consumed_directories(pickup_crash_base):
    base = pickup_crash_base
    for name in (".consume.legacy." + "a" * 32, ".consume-v2.notes", ".consume-lock.notes"):
        work = base / name
        work.mkdir()
        (work / "data.bin").write_bytes(b"keep")
        os.utime(work, (1, 1))
    _prune_disk(base)
    assert len(list(base.iterdir())) == 3
    assert all((p / "data.bin").read_bytes() == b"keep" for p in base.iterdir())


def test_parallel_processes_claim_exactly_once(tmp_path, pickup_crash_base):
    token = store_document_pickup(b"payload", "f.txt", "text/plain")
    with (
        _pickup_child(tmp_path, token, "normal") as first,
        _pickup_child(tmp_path, token, "normal") as second,
    ):
        outputs = [p.communicate(timeout=20) for p in (first, second)]
        assert first.returncode == second.returncode == 0, outputs
    assert sorted(out.strip() for out, _ in outputs) == ["claimed", "missing"]
    assert pop_document_pickup(token) is None
