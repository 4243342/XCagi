"""Reversible snapshots and diff previews for employee file writes.

Snapshot metadata and the original bytes live under ``MODSTORE_RUNTIME_DIR``
(falling back to the system temp directory). Undo refuses to overwrite a file
that changed after the recorded write.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import logging
import os
import re
import stat
import tempfile
import uuid
from datetime import UTC, datetime
from itertools import islice
from pathlib import Path
from typing import Any

from filelock import FileLock

from app.infrastructure.llm.response_completion import strict_json_loads

__all__ = [
    "build_unified_diff",
    "read_snapshot",
    "restore_snapshot",
    "save_snapshot",
    "snapshot_root",
]

_MAX_DIFF_LINES = 200
_MAX_SNAPSHOT_BYTES = 2 * 1024 * 1024
logger = logging.getLogger(__name__)


def snapshot_root(target: Path, context: dict[str, Any]) -> Path:
    base = os.environ.get("MODSTORE_RUNTIME_DIR") or tempfile.gettempdir()
    scope = [
        str(Path(context.get("workspace_root") or os.getcwd()).resolve()),
        str(target.resolve()),
        *(str(context.get(key) or "") for key in ("user_id", "tenant_id", "mod_id")),
    ]
    namespace = hashlib.sha256(json.dumps(scope).encode()).hexdigest()
    return Path(base) / "write-snapshots" / namespace


class SnapshotBudgetBlocked(OSError):
    """The host cannot admit another reversible write in this scope."""

    def __init__(self, reason: str, **usage: Any):
        super().__init__("快照未获准保存，文件未写入：" + reason)
        self.receipt = {"snapshot_status": "blocked", "snapshot_reason": reason, **usage}


def _snapshot_scope_is_linked(root: Path) -> bool:
    return root.is_symlink() or root.parent.is_symlink()


def snapshot_write_lock(target: Path, context: dict[str, Any]) -> FileLock:
    """Serialize file writes/undo across all actor scopes sharing the same target."""
    root = snapshot_root(target, context)
    lock_root = root.parent / "locks"
    if _snapshot_scope_is_linked(root) or lock_root.is_symlink():
        raise SnapshotBudgetBlocked("unverifiable_snapshot_scope")
    lock_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    identity = hashlib.sha256(os.fsencode(target.resolve())).hexdigest()
    return FileLock(lock_root / (identity + ".lock"), timeout=0)


def _scope_limits(root: Path) -> dict[str, int]:
    # The host supplies settings, never the employee's request/context.
    raw = os.environ.get("XCAGI_WRITE_SNAPSHOT_LIMITS", "")
    if not raw:
        return {}
    try:
        config = strict_json_loads(raw)
        if not isinstance(config, dict):
            raise ValueError
        limits = config.get(root.name, {})
        if not isinstance(limits, dict) or set(limits) - {
            "max_count",
            "max_bytes",
            "max_age_seconds",
        }:
            raise ValueError
        if any(type(value) is not int or value < 0 for value in limits.values()):
            raise ValueError
    except (ValueError, TypeError, RecursionError) as exc:
        raise SnapshotBudgetBlocked("invalid_host_snapshot_budget") from exc
    return limits


def _snapshot_created_at(meta: Any, expected_id: str) -> datetime:
    if (
        not isinstance(meta, dict)
        or meta.get("snapshot_id") != expected_id
        or type(meta.get("existed")) is not bool
        or type(meta.get("pending")) is not bool
        or not isinstance(meta.get("path"), str)
        or not meta["path"]
        or not isinstance(meta.get("before_sha256"), str)
        or "after_sha256" not in meta
    ):
        raise ValueError("invalid snapshot metadata")
    before = meta["before_sha256"]
    after = meta["after_sha256"]
    if (
        meta["existed"]
        and not re.fullmatch(r"[0-9a-f]{64}", before)
        or not meta["existed"]
        and before
        or after is not None
        and (not isinstance(after, str) or not re.fullmatch(r"[0-9a-f]{64}", after))
    ):
        raise ValueError("invalid snapshot hash")
    policy = meta.get("mode_policy")
    if policy not in (None, "posix_rwx", "content_only"):
        raise ValueError("invalid snapshot permission policy")
    if policy == "posix_rwx":
        for name, exists in (("before_mode", meta["existed"]), ("after_mode", after is not None)):
            mode = meta[name]
            if (
                mode is not None
                and (type(mode) is not int or not 0 <= mode <= 0o777)
                or (mode is not None) != exists
            ):
                raise ValueError("invalid snapshot permission evidence")
    created = datetime.fromisoformat(meta["created_at"])
    if created.tzinfo is None:
        raise ValueError("snapshot timestamp has no offset")
    return created


def _verified_backup(path: Path, meta: dict[str, Any]) -> bytes:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_SNAPSHOT_BYTES:
        raise ValueError("invalid snapshot backup")
    with path.open("rb") as stream:
        if not os.path.samestat(info, os.fstat(stream.fileno())):
            raise ValueError("snapshot backup changed")
        data = stream.read(_MAX_SNAPSHOT_BYTES + 1)
    expected_hash = meta["before_sha256"] if meta["existed"] else _sha256(b"")
    if len(data) > _MAX_SNAPSHOT_BYTES or _sha256(data) != expected_hash:
        raise ValueError("snapshot backup does not match metadata")
    return data


def _snapshot_usage(root: Path, limits: dict[str, int], *, now: datetime) -> dict[str, int]:
    """Count only validated pairs. Unknown ownership or corruption blocks admission."""
    count = size = overdue = pending = 0
    candidates: dict[str, set[str]] = {}
    try:
        if _snapshot_scope_is_linked(root):
            raise ValueError
        for path in root.iterdir():
            match = re.fullmatch(r"([0-9a-f]{32})\.(json|bak)", path.name)
            if match:
                if not stat.S_ISREG(path.lstat().st_mode):
                    raise ValueError
                candidates.setdefault(match[1], set()).add(match[2])
        for snapshot_id, extensions in candidates.items():
            if extensions != {"json", "bak"}:
                raise ValueError
            path = root / (snapshot_id + ".json")
            backup = root / (snapshot_id + ".bak")
            if path.stat().st_size > 65536:
                raise ValueError
            raw = path.read_bytes()
            meta = strict_json_loads(raw)
            created = _snapshot_created_at(meta, snapshot_id)
            data = _verified_backup(backup, meta)
            if created > now:
                raise ValueError("invalid snapshot timestamp")
            count += 1
            size += len(raw) + len(data)
            pending += int(meta["pending"])
            if (
                "max_age_seconds" in limits
                and (now - created).total_seconds() > limits["max_age_seconds"]
            ):
                overdue += 1
    except (OSError, KeyError, ValueError, TypeError, OverflowError, RecursionError) as exc:
        raise SnapshotBudgetBlocked("unverifiable_snapshot_scope") from exc
    return {
        "snapshot_count": count,
        "snapshot_bytes": size,
        "pending_count": pending,
        "past_retention_window": overdue,
    }


def _sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def build_unified_diff(
    rel_path: str, before: str, after: str, *, max_lines: int = _MAX_DIFF_LINES
) -> tuple[list[str], bool]:
    """Return a unified diff and whether it was truncated."""
    lines = list(
        islice(
            difflib.unified_diff(
                before.splitlines(),
                after.splitlines(),
                fromfile=f"a/{rel_path}",
                tofile=f"b/{rel_path}",
                lineterm="",
            ),
            max_lines + 1,
        )
    )
    return lines[:max_lines], len(lines) > max_lines


class SnapshotTargetBlocked(OSError):
    """The target cannot be treated as one independently reversible file."""

    def __init__(self, reason: str):
        super().__init__("文件身份不支持可撤销操作：" + reason)
        self.receipt = {"snapshot_status": "blocked", "snapshot_reason": reason}


class SnapshotPublicationUnknown(OSError):
    """The target may have changed, but final snapshot publication failed."""

    def __init__(self, snapshot_id: str):
        super().__init__("文件写入后快照发布失败，目标状态待核对")
        self.receipt = {
            "snapshot_id": snapshot_id,
            "snapshot_status": "blocked",
            "snapshot_reason": "snapshot_publication_failed",
            "retryable": False,
            "outcome_unknown": True,
            "reconciliation_required": True,
            "execution": {"outcome": "unknown", "committed": None},
        }


def single_link_stat(target: Path) -> os.stat_result | None:
    if target.resolve() != target.absolute():
        raise SnapshotTargetBlocked("unsupported_link_target")
    try:
        info = target.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_ino:
        raise SnapshotTargetBlocked("unsupported_link_target")
    return info


def _target_identity(info: os.stat_result | None) -> str | None:
    return f"{info.st_dev:x}:{info.st_ino:x}" if info is not None else None


def require_same_target(expected: os.stat_result | None, current: os.stat_result | None) -> None:
    if expected is None and current is None:
        return
    if (
        expected is None
        or current is None
        or current.st_nlink != 1
        or not stat.S_ISREG(current.st_mode)
        or not os.path.samestat(expected, current)
        or expected.st_mtime_ns != current.st_mtime_ns
        or (expected.st_mode & stat.S_IWUSR) != (current.st_mode & stat.S_IWUSR)
        # Windows path stat and fstat can expose different meanings of ctime.
        or (
            expected.st_birthtime_ns != current.st_birthtime_ns
            if os.name == "nt"
            else expected.st_ctime_ns != current.st_ctime_ns
        )
    ):
        raise SnapshotTargetBlocked("snapshot_target_changed")


def write_snapshot_bytes(
    target: Path,
    content: bytes,
    *,
    before: bytes | None,
    expected: os.stat_result | None,
    mode: int | None = None,
) -> None:
    """Do not truncate until the opened file matches the inspected single-link target."""
    require_same_target(expected, single_link_stat(target))
    flags = os.O_RDWR | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    flags |= getattr(os, "O_NONBLOCK", 0)
    if expected is None:
        flags |= os.O_CREAT | os.O_EXCL
    fd = os.open(target, flags, 0o600 if mode is not None else 0o666)
    with os.fdopen(fd, "r+b") as stream:
        opened = os.fstat(stream.fileno())
        require_same_target(expected if expected is not None else opened, opened)
        if expected is not None and stream.read() != before:
            raise SnapshotTargetBlocked("snapshot_target_changed")
        require_same_target(opened, single_link_stat(target))
        require_same_target(opened, os.fstat(stream.fileno()))
        stream.seek(0)
        stream.truncate()
        stream.write(content)
        stream.flush()
        if mode is not None and stat.S_IMODE(os.fstat(stream.fileno()).st_mode) != mode:
            os.fchmod(stream.fileno(), mode)


def _file_mode(target: Path) -> int | None:
    info = single_link_stat(target)
    if info is None:
        return None
    value = info.st_mode
    if stat.S_IMODE(value) > 0o777:
        raise OSError("此类文件或特殊权限不支持可撤销写入")
    return stat.S_IMODE(value)


def prepare_snapshot(rel_path: str, before: bytes | None, *, target: Path, context: dict):
    single_link_stat(target)
    if before is not None and len(before) > _MAX_SNAPSHOT_BYTES:
        if _scope_limits(snapshot_root(target, context)):
            raise SnapshotBudgetBlocked("snapshot_file_too_large")
        return None
    return save_snapshot(rel_path, before, None, target=target, context=context, pending=True)


def save_snapshot(
    rel_path: str,
    before: bytes | None,
    after: bytes | None,
    *,
    target: Path,
    context: dict[str, Any],
    pending: bool = False,
) -> dict[str, Any]:
    """Persist the pre-write content; returns metadata including ``snapshot_id``."""
    single_link_stat(target)
    root = snapshot_root(target, context)
    if _snapshot_scope_is_linked(root):
        raise SnapshotBudgetBlocked("unverifiable_snapshot_scope")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    snapshot_id = uuid.uuid4().hex
    meta = {
        "snapshot_id": snapshot_id,
        "path": rel_path,
        "existed": before is not None,
        "before_sha256": _sha256(before) if before is not None else "",
        "after_sha256": _sha256(after) if after is not None else None,
        "pending": pending,
        "after_identity": (
            _target_identity(single_link_stat(target)) if after is not None and not pending else None
        ),
        "created_at": datetime.now(UTC).isoformat(),
    }
    if os.name == "posix":
        mode = _file_mode(target)
        if (mode is None) != (before is None):
            raise OSError("快照与原文件不匹配")
        meta.update(
            mode_policy="posix_rwx",
            before_mode=mode,
            after_mode=mode if after is not None and not pending else None,
        )
    else:
        meta["mode_policy"] = "content_only"
    encoded = json.dumps(meta, ensure_ascii=False).encode("utf-8")
    limits = _scope_limits(root)
    usage = {}
    if limits:
        usage = _snapshot_usage(root, limits, now=datetime.now(UTC))
        # A prepared patch replaces null with a hash and true with false at commit.
        # A finalized hash and up to two 64-bit identifiers replace null placeholders.
        reserved = 100 if pending else 0
        projected_bytes = usage["snapshot_bytes"] + len(encoded) + len(before or b"") + reserved
        if ("max_count" in limits and usage["snapshot_count"] + 1 > limits["max_count"]) or (
            "max_bytes" in limits and projected_bytes > limits["max_bytes"]
        ):
            raise SnapshotBudgetBlocked("snapshot_budget_exceeded", **usage)
    (root / f"{snapshot_id}.bak").write_bytes(before or b"")
    (root / f"{snapshot_id}.json").write_bytes(encoded)
    return {**meta, "_retention_usage": usage}


def _snapshot_pair(
    snapshot_id: str, *, target: Path, context: dict[str, Any]
) -> tuple[dict[str, Any], bytes | None] | None:
    if len(snapshot_id) != 32 or any(char not in "0123456789abcdef" for char in snapshot_id):
        return None
    root = snapshot_root(target, context)
    meta_path = root / f"{snapshot_id}.json"
    try:
        if (
            _snapshot_scope_is_linked(root)
            or not stat.S_ISREG(meta_path.lstat().st_mode)
        ):
            return None
        if meta_path.stat().st_size > 65536:
            return None
        data = strict_json_loads(meta_path.read_bytes())
        created = _snapshot_created_at(data, snapshot_id)
        now = datetime.now(UTC)
        if created > now:
            return None
    except (OSError, TypeError, ValueError, KeyError, RecursionError):
        return None
    try:
        backup = _verified_backup(root / f"{snapshot_id}.bak", data)
    except (OSError, ValueError):
        data.update(snapshot_status="blocked", snapshot_reason="unverifiable_snapshot_backup")
        return data, None
    data["snapshot_status"] = "pending" if data["pending"] else "retained"
    try:
        limits = _scope_limits(root)
    except SnapshotBudgetBlocked:
        return data, backup
    if "max_age_seconds" in limits:
        data["retention_window_elapsed"] = (now - created).total_seconds() > limits[
            "max_age_seconds"
        ]
    return data, backup


def read_snapshot(
    snapshot_id: str, *, target: Path, context: dict[str, Any]
) -> dict[str, Any] | None:
    pair = _snapshot_pair(snapshot_id, target=target, context=context)
    return pair[0] if pair is not None else None


def restore_snapshot(snapshot_id: str, target: Path, *, context: dict[str, Any]) -> dict[str, Any]:
    """Restore ``target`` to the snapshot; fail closed when the file changed since."""
    pair = _snapshot_pair(snapshot_id, target=target, context=context)
    if pair is None:
        return {"ok": False, "error": "快照不存在或已损坏"}
    meta, backup = pair
    if backup is None or meta["pending"]:
        return {"ok": False, "error": "快照原始内容未就绪或已损坏，已拒绝撤销"}
    attempted = published = False
    try:
        expected = single_link_stat(target)
        if "after_identity" in meta and meta["after_identity"] != _target_identity(expected):
            raise SnapshotTargetBlocked("snapshot_target_changed")
        current = target.read_bytes() if expected is not None else None
        digest = _sha256(current) if current is not None else None
        if digest != meta.get("after_sha256"):
            return {"ok": False, "error": "文件在写入后又被修改，已拒绝撤销"}
        policy = meta.get("mode_policy")
        if policy == "posix_rwx":
            if os.name != "posix" or _file_mode(target) != meta["after_mode"]:
                return {"ok": False, "error": "文件权限在写入后又被修改，已拒绝撤销"}
        elif meta["existed"] and current is None and os.name == "posix":
            return {"ok": False, "error": "快照缺少被删除文件的原权限，无法安全恢复"}
        if meta["existed"]:
            attempted = True
            write_snapshot_bytes(
                target,
                backup,
                before=current,
                expected=expected,
                mode=meta["before_mode"] if policy == "posix_rwx" else None,
            )
            published = True
            if target.read_bytes() != backup or (
                policy == "posix_rwx" and _file_mode(target) != meta["before_mode"]
            ):
                raise OSError("未能核验恢复后的内容与权限")
        else:
            require_same_target(expected, single_link_stat(target))
            attempted = True
            target.unlink(missing_ok=True)
            published = True
            if target.exists():
                raise OSError("未能核验恢复后的文件状态")
    except OSError as exc:
        # Recreating a missing file can publish an empty file at os.open,
        # before the helper's subsequent identity checks return.
        if (
            isinstance(exc, SnapshotTargetBlocked)
            and not published
            and (not attempted or expected is not None)
        ):
            return {"ok": False, "error": str(exc), **exc.receipt}
        logger.warning("Write snapshot restoration failed", exc_info=True)
        if attempted:
            return {
                "ok": False,
                "error": "撤销后目标状态待核对，禁止盲目重试",
                "snapshot_id": snapshot_id,
                "snapshot_status": "blocked",
                "snapshot_reason": "undo_target_io_failed",
                "retryable": False,
                "outcome_unknown": True,
                "reconciliation_required": True,
                "execution": {"outcome": "unknown", "committed": None},
            }
        return {"ok": False, "error": "撤销失败，请检查文件权限或稍后重试"}
    scope = "content_and_posix_mode" if policy == "posix_rwx" else "content_only"
    return {
        "ok": True,
        "path": str(meta.get("path") or ""),
        "restored": True,
        "restored_scope": scope,
    }


def _published_target_matches(target: Path, after: bytes | None, meta: dict[str, Any]) -> bool:
    info = single_link_stat(target)
    if _target_identity(info) != meta["after_identity"]:
        return False
    if info is None or after is None:
        return info is None and after is None
    if meta.get("mode_policy") == "posix_rwx" and stat.S_IMODE(info.st_mode) != meta["after_mode"]:
        return False
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    flags |= getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(target, flags), "rb") as stream:
        require_same_target(info, os.fstat(stream.fileno()))
        matches = stream.read(len(after) + 1) == after
        require_same_target(info, os.fstat(stream.fileno()))
        require_same_target(info, single_link_stat(target))
    return matches


def snapshot_payload(
    rel_path: str,
    before: bytes | None,
    after: bytes | None,
    *,
    target: Path,
    context: dict[str, Any],
    prepared: dict[str, Any] | None,
) -> dict[str, Any]:
    """Diff plus snapshot metadata for a single write, omitting oversized snapshots."""
    diff, truncated = build_unified_diff(
        rel_path,
        (before or b"").decode("utf-8", errors="replace"),
        (after or b"").decode("utf-8", errors="replace"),
    )
    if prepared is None:
        return {"diff": diff, "diff_truncated": truncated, "snapshot_skipped": "文件过大"}
    meta = prepared
    usage = meta.pop("_retention_usage", {})
    if meta.get("mode_policy") == "posix_rwx":
        mode = _file_mode(target)
        if (mode is None) != (after is None):
            raise OSError("文件写入结果与权限回读不一致")
        meta["after_mode"] = mode
    meta["after_identity"] = _target_identity(single_link_stat(target))
    meta.update(after_sha256=_sha256(after) if after is not None else None, pending=False)
    path = snapshot_root(target, context) / f"{meta['snapshot_id']}.json"
    # On an interrupted final write, keep the readable pending record for reconciliation.
    temporary_path = None
    try:
        try:
            with tempfile.NamedTemporaryFile(
                dir=path.parent, mode="w", encoding="utf-8", delete=False
            ) as temp:
                temporary_path = Path(temp.name)
                json.dump(meta, temp, ensure_ascii=False)
            os.replace(temporary_path, path)
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("Write snapshot publication failed", exc_info=True)
        try:
            matches = _published_target_matches(target, after, meta)
        except (OSError, RuntimeError):
            matches = False
        if not matches:
            raise SnapshotPublicationUnknown(meta["snapshot_id"]) from exc
        return {
            "diff": diff,
            "diff_truncated": truncated,
            "snapshot_id": meta["snapshot_id"],
            "snapshot_status": "blocked",
            "snapshot_reason": "snapshot_publication_failed",
            "retryable": False,
            "reconciliation_required": True,
            **({"prior_snapshot_usage": usage} if usage else {}),
        }
    # The workspace change has committed. Report its undo evidence separately.
    saved = read_snapshot(meta["snapshot_id"], target=target, context=context)
    if saved is None or any(saved.get(key) != value for key, value in meta.items()):
        status = {"snapshot_status": "blocked", "snapshot_reason": "unverifiable_snapshot_metadata"}
    elif saved["snapshot_status"] == "blocked":
        status = {"snapshot_status": "blocked", "snapshot_reason": saved["snapshot_reason"]}
    else:
        status = {"snapshot_status": saved["snapshot_status"]}
    return {
        "diff": diff,
        "diff_truncated": truncated,
        "snapshot_id": meta["snapshot_id"],
        **status,
        **({"prior_snapshot_usage": usage} if usage else {}),
    }
