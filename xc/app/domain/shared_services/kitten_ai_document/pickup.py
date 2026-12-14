"""Short-lived storage for generated documents (pickup by opaque token).

默认写入本机磁盘目录（WORKSPACE_ROOT 或系统临时目录），多 worker / 热重载下
仍可与生成文档时的进程共享，避免仅内存 dict 导致的「链接无效或已过期」。
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import shutil
import tempfile
import threading
import time
import uuid
from pathlib import Path

from filelock import FileLock, Timeout

from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)

_LOCK = threading.Lock()
_TTL_SEC = 86400
_MAX_ITEMS = 200
_CONSUME_SLOTS = 64
_CONSUME_V2 = re.compile(r"\.consume-v2\.([0-9]{1,20})\.[A-Za-z0-9_-]{1,128}\.([0-9a-f]{32})")

_CACHED_BASE: Path | None = None


def _sanitize_token(raw: str) -> str | None:
    t = (raw or "").strip()
    if not t or len(t) > 128:
        return None
    allowed = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-")
    if not all(c in allowed for c in t):
        return None
    return t


def _pickup_base_dir() -> Path:
    global _CACHED_BASE
    # Temporary storage may be cleaned while a desktop worker is still alive.
    cached = _CACHED_BASE
    if cached is not None and cached.is_dir():
        return cached

    candidates: list[Path] = []
    env_dir = (os.environ.get("KITTEN_PICKUP_DIR") or "").strip()
    if env_dir:
        candidates.append(Path(env_dir))
    wr = (os.environ.get("WORKSPACE_ROOT") or "").strip()
    if wr:
        candidates.append(Path(wr) / ".runtime" / "kitten_document_pickup")
    candidates.append(Path(tempfile.gettempdir()) / "xcagi_kitten_document_pickup")

    last_err: Exception | None = None
    for p in candidates:
        try:
            p.mkdir(parents=True, exist_ok=True)
            probe = p / ".write_probe"
            probe.write_text("1", encoding="utf-8")
            probe.unlink(missing_ok=True)
            _CACHED_BASE = p
            if p == candidates[-1] and wr and not env_dir:
                logger.info("kitten document pickup dir (fallback temp): %s", p)
            return p
        except RECOVERABLE_ERRORS as e:
            last_err = e
            continue

    raise RuntimeError(f"kitten pickup: no writable directory ({last_err!r})")


def _consume_lock(base: Path, nonce: str) -> FileLock:
    # Fixed slots bound lock-only crash residue; never unlink a lock ourselves.
    slot = int(nonce[:2], 16) % _CONSUME_SLOTS
    return FileLock(str(base / f".consume-lock.{slot:02x}"))


def _prune_consumed(base: Path, work: Path, nonce: str) -> bool:
    try:
        with _consume_lock(base, nonce).acquire(timeout=0):
            if work.is_symlink():
                return False
            shutil.rmtree(work, ignore_errors=True)
            return not work.exists()
    except (Timeout, OSError):
        return False  # Active consumer (or unavailable lock): preserve its data.


def _prune_disk(base: Path) -> None:
    now = time.time()
    try:
        entries: list[tuple[float, Path, str | None]] = []
        for child in base.iterdir():
            if not child.is_dir():
                continue
            if child.name.startswith("."):
                consumed = _CONSUME_V2.fullmatch(child.name)
                if consumed and not child.is_symlink():
                    ts = int(consumed.group(1)) / 1_000_000_000
                    nonce = consumed.group(2)
                    if now - ts > _TTL_SEC and _prune_consumed(base, child, nonce):
                        continue
                    entries.append((ts, child, nonce))
                    continue
                if re.fullmatch(r"\.writing\.[0-9a-f]{32}", child.name):
                    try:
                        if now - child.stat().st_mtime > _TTL_SEC:
                            shutil.rmtree(child, ignore_errors=True)
                    except FileNotFoundError:
                        pass  # Concurrent publication already moved it.
                continue
            meta_path = child / "meta.json"
            try:
                ts = float(json.loads(meta_path.read_text(encoding="utf-8")).get("ts", 0))
            except RECOVERABLE_ERRORS:
                ts = 0.0
            if now - ts > _TTL_SEC:
                shutil.rmtree(child, ignore_errors=True)
                continue
            entries.append((ts, child, None))

        overflow = len(entries) - _MAX_ITEMS
        if overflow > 0:
            # Prefer already-consumed abandoned data over unclaimed documents.
            entries.sort(key=lambda x: (x[2] is None, x[0]))
            for _, path, nonce in entries:
                if overflow <= 0:
                    break
                if nonce is not None:
                    if not _prune_consumed(base, path, nonce):
                        continue
                else:
                    shutil.rmtree(path, ignore_errors=True)
                    if path.exists():
                        continue
                overflow -= 1
    except RECOVERABLE_ERRORS:
        logger.debug("kitten pickup prune skipped", exc_info=True)


def store_document_pickup(content: bytes, file_name: str, mime: str) -> str:
    base = _pickup_base_dir()
    for _ in range(8):
        staging = base / f".writing.{uuid.uuid4().hex}"
        try:
            staging.mkdir(parents=False, exist_ok=False)
        except FileExistsError:
            continue
        except FileNotFoundError:
            # Cleanup raced the lookup. Retry only before any bytes are written.
            base = _pickup_base_dir()
            continue
        try:
            meta = {"ts": time.time(), "file_name": file_name, "mime": mime}
            (staging / "meta.json").write_text(
                json.dumps(meta, ensure_ascii=False), encoding="utf-8"
            )
            (staging / "data.bin").write_bytes(content)
            # Publish both files together. Other workers prune only completed entries.
            for _ in range(8):
                tok = secrets.token_urlsafe(18)
                dest = base / tok
                if dest.exists():
                    continue
                try:
                    staging.rename(dest)
                except OSError:
                    if dest.exists():
                        continue
                    raise
                with _LOCK:
                    _prune_disk(base)
                return tok
            raise RuntimeError("kitten pickup: token collision after retries")
        finally:
            shutil.rmtree(staging, ignore_errors=True)
    raise RuntimeError("kitten pickup: staging directory unavailable after retries")


def pop_document_pickup(token: str) -> tuple[bytes, str, str] | None:
    key = _sanitize_token(token)
    if not key:
        return None

    base = _pickup_base_dir()
    src = base / key
    if not src.is_dir():
        return None
    nonce = uuid.uuid4().hex
    claimed = False
    try:
        with _consume_lock(base, nonce):
            work = base / f".consume-v2.{time.time_ns()}.{key}.{nonce}"
            try:
                src.rename(work)
            except OSError:
                return None
            claimed = True
            try:
                meta = json.loads((work / "meta.json").read_text(encoding="utf-8"))
                content = (work / "data.bin").read_bytes()
                ts = float(meta.get("ts", 0))
                if time.time() - ts > _TTL_SEC:
                    return None
                fname = str(meta.get("file_name") or "download.bin")
                mime = str(meta.get("mime") or "application/octet-stream")
                return content, fname, mime
            except RECOVERABLE_ERRORS:
                logger.debug(
                    "kitten pickup read failed for token prefix=%s", key[:6], exc_info=True
                )
                return None
            finally:
                shutil.rmtree(work, ignore_errors=True)
    except OSError:
        logger.debug("kitten pickup consume lock unavailable", exc_info=True)
        return None
    finally:
        if claimed:
            # Release the slot before entering the in-process prune lock.
            with _LOCK:
                _prune_disk(base)
