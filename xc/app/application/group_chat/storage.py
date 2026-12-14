"""Tenant-scoped JSONL groups and encrypted conversation persistence."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import tempfile
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from filelock import FileLock

from app.infrastructure.tenant_scope import current_tenant_id
from app.utils.path_io.json_records import encode_json_line as _safe_json_line
from app.utils.path_io.path_utils import get_app_data_dir

_UNSCOPED_DENIED_DIR = "tenants/_unscoped_denied"


def resolve_group_chat_parent(storage_root: str | Path | None) -> tuple[Path, bool]:
    """Resolve the repository parent directory and whether unscoped access is allowed.

    When ``current_tenant_id()`` is set, data lives under ``<base>/tenants/<id>``.
    Legacy ``<base>/ai_group_chat`` is not opened, migrated, or rewritten.
    An explicit ``storage_root`` without a tenant keeps the historical path so
    existing single-tenant unit tests stay on one folder.
    Production default with no tenant is fail-closed and must not use the legacy file.
    """
    explicit = Path(storage_root) if storage_root is not None else None
    base = explicit if explicit is not None else Path(get_app_data_dir())
    tid = current_tenant_id()
    if tid is not None:
        return base / "tenants" / str(int(tid)), False
    if explicit is not None:
        return base, True
    return base / _UNSCOPED_DENIED_DIR, False


def group_row_visible(row: dict[str, Any]) -> bool:
    """Rows without a matching tenant_id are invisible; do not leak existence."""
    tid = current_tenant_id()
    if tid is None:
        return True
    raw = row.get("tenant_id") if isinstance(row, dict) else None
    return type(raw) in (int, str) and str(raw) == str(tid)


def group_owner(group: dict[str, Any]) -> int | None:
    """Only intact rooms in this tenant participate in reads and catalog rewrites."""
    if not isinstance(group, dict) or not group_row_visible(group):
        return None
    owner = group.get("user_id")
    if type(owner) is str and owner.isascii() and owner.isdecimal() and len(owner) <= 19:
        owner = int(owner)
    if type(owner) is not int or owner <= 0:
        return None
    if not isinstance(group.get("id"), str) or not group["id"].strip():
        return None
    if not isinstance(group.get("members", []), list):
        return None
    return owner


def message_owned_by(row: dict[str, Any], user_id: int) -> bool:
    """Keep unidentifiable rows in storage, outside history and progress calculations."""
    owner = row.get("user_id")
    return type(owner) in (int, str) and str(owner) == str(user_id) and group_row_visible(row)


def stamp_group_chat_tenant(row: dict[str, Any]) -> dict[str, Any]:
    tid = current_tenant_id()
    if tid is None or row.get("tenant_id") is not None:
        return row
    row["tenant_id"] = int(tid)
    return row


class GroupChatRepository:
    _ENCRYPTED_MESSAGE_PREFIX = "enc:v1:"
    _SECRET_FILE_NAME = ".group-chat-secret"
    _process_secret: str | None = None

    def __init__(self, root: Path) -> None:
        self.root = root / "ai_group_chat"
        self.root.mkdir(parents=True, exist_ok=True)
        self._groups_path = self.root / "groups.jsonl"
        self.catalog_lock = FileLock(self.root / ".groups.lock", timeout=3)
        self._messages_path = self.root / "messages.jsonl"

    def user_groups(self, user_id: int) -> list[dict[str, Any]]:
        rows = [g for g in self.all_groups() if group_owner(g) == int(user_id)]
        return GroupChatRepository.dedupe_groups_by_id(rows)

    @staticmethod
    def dedupe_groups_by_id(groups: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """同一 group id 仅保留一条(合并成员去重 + 置顶/关注取或)。

        历史上 ``_append_group`` 纯追加,部门群 seed 多次会在 JSONL 里累积同 id 重复条目,
        移动端 LazyColumn 用 ``"group:{id}"`` 作 key、重复 key 会直接抛
        ``IllegalArgumentException`` 整个 App 闪退。读取路径统一去重,保证对外永不出现重复 id。
        """
        out: list[dict[str, Any]] = []
        index: dict[str, int] = {}
        for g in groups:
            if not isinstance(g, dict):
                continue
            gid = str(g.get("id") or "")
            if not gid:
                out.append(g)
                continue
            if gid not in index:
                index[gid] = len(out)
                out.append(g)
                continue
            GroupChatRepository._merge_group(out[index[gid]], g)
        return out

    @staticmethod
    def _merge_group(keep: dict[str, Any], g: dict[str, Any]) -> None:
        seen_m = {
            str(m.get("employee_id") or "") for m in keep.get("members", []) if isinstance(m, dict)
        }
        for m in g.get("members", []) or []:
            if isinstance(m, dict) and str(m.get("employee_id") or "") not in seen_m:
                keep.setdefault("members", []).append(m)
                seen_m.add(str(m.get("employee_id") or ""))
        if g.get("is_pinned"):
            keep["is_pinned"] = True
        if g.get("is_followed"):
            keep["is_followed"] = True

    def compact_groups_file_if_needed(self) -> None:
        """Merge only matching valid groups, leaving unknown records in place."""
        rows = self.all_groups()
        first: dict[tuple[int, str], dict[str, Any]] = {}
        compacted = []
        for row in rows:
            key = self.group_key(row)
            if key is not None:
                if key in first:
                    self._merge_group(first[key], row)
                    continue
                first[key] = row
            compacted.append(row)
        if len(compacted) < len(rows):
            self.rewrite_groups(compacted)

    def all_groups(self) -> list[dict[str, Any]]:
        return self.read_jsonl(self._groups_path)

    def read_messages(self) -> list[dict[str, Any]]:
        if not self._messages_path.exists():
            return []
        rows: list[dict[str, Any]] = []
        saw_plaintext = False
        saw_legacy_key = False
        cipher = self.message_cipher()
        legacy_cipher = self.legacy_derived_cipher()
        for line in self._messages_path.read_text(encoding="utf-8").splitlines():
            raw = line.strip()
            if not raw:
                continue
            try:
                if raw.startswith(self._ENCRYPTED_MESSAGE_PREFIX):
                    token = raw.removeprefix(self._ENCRYPTED_MESSAGE_PREFIX).encode("ascii")
                    try:
                        item = json.loads(cipher.decrypt(token).decode("utf-8"))
                    except InvalidToken:
                        if legacy_cipher is None:
                            raise
                        item = json.loads(legacy_cipher.decrypt(token).decode("utf-8"))
                        saw_legacy_key = True
                else:
                    item = json.loads(raw)
                    saw_plaintext = True
            except (InvalidToken, UnicodeDecodeError, json.JSONDecodeError, ValueError):
                continue
            if isinstance(item, dict):
                rows.append(item)
        if saw_plaintext or saw_legacy_key:
            self.rewrite_messages(rows)
        return rows

    @staticmethod
    def message_cipher(*, data_dir: str | None = None, require_persistent: bool = False) -> Fernet:
        secret = (
            os.environ.get("SECRET_KEY", "").strip()
            or os.environ.get("XCAGI_SECRET_KEY", "").strip()
        )
        if not secret:
            data_dir = (
                data_dir
                or (
                    os.environ.get("XCAGI_DATA_DIR")
                    or os.environ.get("XCAGI_DESKTOP_DATA_DIR")
                    or ""
                ).strip()
            )
            desktop = (os.environ.get("XCAGI_DESKTOP_MODE") or "").strip().lower() in {
                "1",
                "true",
                "yes",
                "on",
            }
            if data_dir:
                secret = (
                    GroupChatRepository.desktop_data_dir_secret(data_dir, require_persistent=True)
                    if require_persistent
                    else GroupChatRepository.desktop_data_dir_secret(data_dir)
                )
            elif desktop and not require_persistent:
                secret = GroupChatRepository.process_local_secret()
            else:
                raise RuntimeError("SECRET_KEY is required for encrypted AI group-chat storage")
        digest = hashlib.sha256(secret.encode("utf-8")).digest()
        return Fernet(base64.urlsafe_b64encode(digest))

    @staticmethod
    def desktop_data_dir_secret(data_dir: str, *, require_persistent: bool = False) -> str:
        """从数据目录读取/生成持久化随机密钥（0600）。

        2026-08-01 前使用「可预测派生密钥」（data_dir 路径字面量 sha256），任何能猜到
        路径的人都可离线解密群聊内容；现改为首次启动生成 secrets.token_urlsafe(32) 并
        持久化。旧消息由 _legacy_derived_cipher 透明迁移（见 _read_messages）。
        """
        key_path = Path(data_dir).expanduser().resolve() / GroupChatRepository._SECRET_FILE_NAME
        try:
            if key_path.is_file():
                existing = key_path.read_text(encoding="utf-8").strip()
                if existing:
                    return existing
            for path in key_path.parent.glob("*.json"):
                with path.open("rb") as stream:
                    if stream.read(7) in {b"enc:v1:", b"fernet:"}:
                        raise RuntimeError(
                            "Existing encrypted conversations require their original key"
                        )
            key_path.parent.mkdir(parents=True, exist_ok=True)
            generated = secrets.token_urlsafe(32)
            # Dialogue callers hold their shared key lock. mkstemp creates mode
            # 0600 before any secret bytes are written or published.
            fd, temporary = tempfile.mkstemp(dir=key_path.parent, prefix=key_path.name)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    stream.write(generated + "\n")
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, key_path)
            finally:
                Path(temporary).unlink(missing_ok=True)
            return generated
        except OSError:
            if require_persistent:
                raise
            return GroupChatRepository.process_local_secret()

    @classmethod
    def process_local_secret(cls) -> str:
        """进程级随机兜底密钥：本进程生命周期内稳定，重启后历史加密消息不可解密。"""
        if cls._process_secret is None:
            cls._process_secret = "process-local:" + secrets.token_urlsafe(32)
        return cls._process_secret

    @staticmethod
    def legacy_derived_cipher() -> Fernet | None:
        """旧的「可预测派生密钥」解密器，仅用于读取并迁移 2026-08-01 前加密的历史消息。

        禁止用于加密。配置了 SECRET_KEY 时返回 None（无 legacy 数据场景）。
        """
        if (
            os.environ.get("SECRET_KEY", "").strip()
            or os.environ.get("XCAGI_SECRET_KEY", "").strip()
        ):
            return None
        data_dir = (
            os.environ.get("XCAGI_DATA_DIR") or os.environ.get("XCAGI_DESKTOP_DATA_DIR") or ""
        ).strip()
        desktop = (os.environ.get("XCAGI_DESKTOP_MODE") or "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        if data_dir:
            legacy = f"xcagi-desktop-group-chat:{Path(data_dir).expanduser().resolve()}"
        elif desktop:
            legacy = "xcagi-desktop-group-chat:default"
        else:
            return None
        digest = hashlib.sha256(legacy.encode("utf-8")).digest()
        return Fernet(base64.urlsafe_b64encode(digest))

    def encrypted_message_line(self, message: dict[str, Any]) -> str:
        payload = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        token = self.message_cipher().encrypt(payload).decode("ascii")
        return f"{self._ENCRYPTED_MESSAGE_PREFIX}{token}\n"

    @staticmethod
    def _parse_record(line: bytes) -> dict[str, Any] | None:
        try:
            item = json.loads(line.decode("utf-8"))
            if not isinstance(item, dict):
                return None
            if b"\\u" in line:
                json.dumps(item, ensure_ascii=False).encode("utf-8")
            return item
        except (ValueError, RecursionError):
            return None

    def read_jsonl(self, path: Path) -> list[dict[str, Any]]:
        if not path.exists():
            return []
        with path.open("rb") as stream:
            return [
                item
                for line in stream
                if line.strip() and (item := self._parse_record(line)) is not None
            ]

    def append_group(self, group: dict[str, Any]) -> None:
        data = _safe_json_line(stamp_group_chat_tenant(group)).encode("utf-8")
        with self.catalog_lock, self._groups_path.open("a+b") as fh:
            if fh.tell():
                fh.seek(-1, os.SEEK_END)
                if fh.read(1) != b"\n":
                    data = b"\n" + data
            fh.write(data)

    def rewrite_groups(self, groups: list[dict[str, Any]]) -> None:
        # Keep unreadable lines for reconciliation. Never truncate the live catalog.
        with self.catalog_lock, tempfile.TemporaryDirectory(dir=self.root) as directory:
            staged = Path(directory) / self._groups_path.name
            with staged.open("wb") as fh:
                for group in groups:
                    fh.write(_safe_json_line(group).encode("utf-8"))
                if self._groups_path.exists():
                    with self._groups_path.open("rb") as source:
                        for line in source:
                            if line.strip() and self._parse_record(line) is None:
                                fh.write(line)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(staged, self._groups_path)

    def append_messages(self, messages: list[dict[str, Any]]) -> None:
        with self._messages_path.open("a", encoding="utf-8") as fh:
            for m in messages:
                fh.write(self.encrypted_message_line(stamp_group_chat_tenant(m)))

    def rewrite_messages(self, messages: list[dict[str, Any]]) -> None:
        with self._messages_path.open("w", encoding="utf-8") as fh:
            for m in messages:
                fh.write(self.encrypted_message_line(m))

    def resolve_group_id(self, *, user_id: int, group_id: str) -> str:
        raw = str(group_id or "").strip()
        if not raw:
            return raw
        group = GroupChatRepository.find(self.user_groups(user_id), raw)
        alias = str((group or {}).get("alias_group_id") or "").strip()
        if not alias:
            return raw
        target = GroupChatRepository.find(self.user_groups(user_id), alias)
        return alias if target is not None else raw

    @staticmethod
    def find(groups: list[dict[str, Any]], group_id: str) -> dict[str, Any] | None:
        return next((g for g in groups if str(g.get("id")) == str(group_id)), None)

    @staticmethod
    def replace(groups: list[dict[str, Any]], updated: dict[str, Any]) -> list[dict[str, Any]]:
        key = GroupChatRepository.group_key(updated)
        if key is None:
            return groups
        return [updated if GroupChatRepository.group_key(g) == key else g for g in groups]

    @staticmethod
    def group_key(group: dict[str, Any]) -> tuple[int, str] | None:
        """Department IDs are shared across users; every mutation needs the owner."""
        owner = group_owner(group)
        return (owner, group["id"]) if owner is not None else None
