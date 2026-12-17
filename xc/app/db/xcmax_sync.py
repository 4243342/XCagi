"""XCmax 双向同步数据库层（SQLite sidecar）。

该模块管理三张核心表：
  sync_changes  — 变更日志（本地产生或从服务器接收的所有变更）
  sync_outbox   — 待推送到远端服务器的本地变更队列
  sync_inbox    — 从服务器接收、待本地应用的变更队列

游标（cursor）为 sync_changes.id 自增序号，用于断线补拉。
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Generator, cast

from filelock import FileLock

from app.utils.operational_errors import RECOVERABLE_ERRORS

logger = logging.getLogger(__name__)

_DB_FILENAME = "xcmax_sync.db"
_lock = threading.Lock()
_db_path: Path | None = None


def decode_sync_object(raw: str | bytes) -> dict[str, Any]:
    """Reject ambiguous or lossy records before advancing any delivery state."""

    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("duplicate sync field")
        return obj

    try:
        text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
        payload = json.loads(text, object_pairs_hook=unique)
        if not isinstance(payload, dict):
            raise ValueError("sync object required")
        # json.loads can accept overflow, non-finite values and lone surrogates.
        json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (ValueError, TypeError, RecursionError) as exc:
        raise ValueError("invalid sync change payload") from exc
    return payload


def local_node_id() -> str:
    return (os.environ.get("XCMAX_NODE_ID") or "").strip() or "local"


# Old named hosts wrote their own changes without an outbox row. Mobile requests
# wrote only the reserved 'mobile' origin; received peer events went to sync_inbox.
_LOCAL_CHANGE = """(
    EXISTS (SELECT 1 FROM sync_outbox o WHERE o.change_id=c.id AND o.entity_type=c.entity_type
        AND o.entity_id=c.entity_id AND o.operation=c.operation AND o.payload_json=c.payload_json)
    OR (c.origin_node=? AND c.origin_node NOT IN ('local','mobile','remote'))
)"""

# Check both keys: an unresolved failure may already have taken effect, and a
# damaged outbox row must not let later writes overtake its original entity.
_OUTBOX_HEAD = """
    o.status='pending'
    AND NOT EXISTS (
        SELECT 1 FROM sync_outbox earlier
        WHERE earlier.status IN ('pending','failed') AND earlier.id < o.id
          AND earlier.entity_type=o.entity_type AND earlier.entity_id=o.entity_id
    )
    AND NOT EXISTS (
        SELECT 1 FROM sync_changes src
        CROSS JOIN sync_outbox prior ON prior.change_id=src.id
        WHERE src.entity_type=o.entity_type AND src.entity_id=o.entity_id
          AND prior.status IN ('pending','failed') AND prior.id < o.id
    )
"""


def _resolve_db_path() -> Path:
    global _db_path
    if _db_path is not None:
        return _db_path
    base_override = os.environ.get("XCAGI_DATA_DIR") or os.environ.get("DATABASE_PATH")
    if base_override:
        _db_path = Path(base_override) / "mod_dbs" / _DB_FILENAME
        _db_path.parent.mkdir(parents=True, exist_ok=True)
        return _db_path
    try:
        from app.mod_sdk.private_sqlite import resolve_mod_private_sqlite_path

        _db_path = resolve_mod_private_sqlite_path(_DB_FILENAME)
    except RECOVERABLE_ERRORS:
        base = os.environ.get("DATABASE_PATH") or os.environ.get("XCAGI_DATA_DIR") or os.getcwd()
        _db_path = Path(base) / "mod_dbs" / _DB_FILENAME
        _db_path.parent.mkdir(parents=True, exist_ok=True)
    return _db_path


@contextmanager
def _get_conn() -> Generator[sqlite3.Connection, None, None]:
    path = _resolve_db_path()
    conn = sqlite3.connect(str(path), check_same_thread=False, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS sync_changes (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            entity_type   TEXT NOT NULL,
            entity_id     TEXT NOT NULL,
            operation     TEXT NOT NULL CHECK(operation IN ('insert','update','delete','sync')),
            payload_json  TEXT NOT NULL DEFAULT '{}',
            version       INTEGER NOT NULL DEFAULT 1,
            actor         TEXT NOT NULL DEFAULT '',
            origin_node   TEXT NOT NULL DEFAULT 'local',
            conflict_flag INTEGER NOT NULL DEFAULT 0,
            created_at    TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS ix_sync_changes_entity
            ON sync_changes (entity_type, entity_id);

        CREATE INDEX IF NOT EXISTS ix_sync_changes_cursor
            ON sync_changes (id);

        CREATE TABLE IF NOT EXISTS sync_outbox (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            change_id     INTEGER NOT NULL REFERENCES sync_changes(id),
            entity_type   TEXT NOT NULL,
            entity_id     TEXT NOT NULL,
            operation     TEXT NOT NULL,
            payload_json  TEXT NOT NULL DEFAULT '{}',
            remote_host   TEXT NOT NULL DEFAULT '',
            status        TEXT NOT NULL DEFAULT 'pending'
                              CHECK(status IN ('pending','sent','failed','skipped')),
            retry_count   INTEGER NOT NULL DEFAULT 0,
            last_error    TEXT,
            created_at    TEXT NOT NULL,
            sent_at       TEXT
        );

        CREATE INDEX IF NOT EXISTS ix_sync_outbox_status
            ON sync_outbox (status);
        CREATE INDEX IF NOT EXISTS ix_sync_outbox_change ON sync_outbox (change_id);
        CREATE INDEX IF NOT EXISTS ix_sync_outbox_pending_entity
            ON sync_outbox (status, entity_type, entity_id, id);

        CREATE TABLE IF NOT EXISTS sync_inbox (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            remote_cursor   INTEGER,
            entity_type     TEXT NOT NULL,
            entity_id       TEXT NOT NULL,
            operation       TEXT NOT NULL,
            payload_json    TEXT NOT NULL DEFAULT '{}',
            origin_node     TEXT NOT NULL DEFAULT 'remote',
            status          TEXT NOT NULL DEFAULT 'pending'
                                CHECK(status IN ('pending','applied','conflict','skipped')),
            conflict_note   TEXT,
            received_at     TEXT NOT NULL,
            applied_at      TEXT
        );

        CREATE TABLE IF NOT EXISTS sync_push_receipts (
            origin_node TEXT NOT NULL, delivery_id TEXT NOT NULL,
            fingerprint TEXT NOT NULL, inbox_id INTEGER NOT NULL,
            PRIMARY KEY (origin_node, delivery_id)
        );

        CREATE INDEX IF NOT EXISTS ix_sync_inbox_status
            ON sync_inbox (status);

        CREATE TABLE IF NOT EXISTS sync_meta (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
    """
    )
    conn.commit()


def _is_rebuildable_db_error(exc: sqlite3.DatabaseError) -> bool:
    message = str(exc).strip().lower()
    return "file is not a database" in message or "database disk image is malformed" in message


def _initialize_database() -> None:
    try:
        with _get_conn() as conn:
            _ensure_schema(conn)
        return
    except sqlite3.DatabaseError as exc:
        path = _resolve_db_path()
        if not path.is_file() or not _is_rebuildable_db_error(exc):
            raise

    with _lock:
        try:
            with _get_conn() as conn:
                _ensure_schema(conn)
            return
        except sqlite3.DatabaseError as exc:
            path = _resolve_db_path()
            if not path.is_file() or not _is_rebuildable_db_error(exc):
                raise

        backup_path = path.with_name(f"{path.name}.incompatible-{time.time_ns()}.bak")
        path.replace(backup_path)
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{path}{suffix}")
            if sidecar.exists():
                sidecar.replace(Path(f"{backup_path}{suffix}"))
        logger.warning(
            "Archived incompatible XCmax sync database %s to %s; starting a fresh sidecar",
            path,
            backup_path,
        )
        with _get_conn() as conn:
            _ensure_schema(conn)


class InvalidDeliveryId(ValueError):
    pass


class InvalidDeliveryPayload(ValueError):
    pass


class DeliveryConflict(ValueError):
    """A peer reused a delivery ID for different content."""

    def __init__(self, delivery_id: str, inbox_id: int) -> None:
        super().__init__(f"投递编号 {delivery_id} 与已有收件记录 {inbox_id} 内容冲突")


def valid_delivery_id(delivery_id: Any) -> bool:
    if not isinstance(delivery_id, str) or len(delivery_id) != 36:
        return False
    try:
        return str(uuid.UUID(delivery_id)) == delivery_id
    except ValueError:
        return False


def _push_identity(item: dict[str, Any]) -> tuple[str, str, str] | None:
    from hashlib import sha256

    if "delivery_id" not in item:
        return None
    delivery_id = item["delivery_id"]
    if not valid_delivery_id(delivery_id):
        raise InvalidDeliveryId("invalid sync delivery_id")
    origin = str(item.get("origin_node") or "remote").strip() or "remote"
    try:
        if not isinstance(item.get("payload", {}), dict):
            raise ValueError("sync object required")
        serialized = json.dumps(item, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        decode_sync_object(serialized)
    except (ValueError, TypeError, RecursionError) as exc:
        raise InvalidDeliveryPayload("invalid sync change payload") from exc
    return origin, delivery_id, sha256(serialized.encode("utf-8")).hexdigest()


def _stored_payload_matches(raw: str | bytes, expected: dict[str, Any]) -> bool:
    # Python treats True == 1, but those payloads have different wire fingerprints.
    try:
        actual = decode_sync_object(raw)
    except ValueError:
        return False
    return json.dumps(actual, sort_keys=True) == json.dumps(expected, sort_keys=True)


def _inbox_identity(item: dict[str, Any]) -> tuple[str, str, str, str]:
    return (
        str(item.get("entity_type") or ""),
        str(item.get("entity_id") or ""),
        str(item.get("operation") or "sync"),
        str(item.get("origin_node") or "remote"),
    )


def _read_cursor(payload: dict[str, Any]) -> tuple[int, int, int] | None:
    """Only ignore the emission time of a standard IM read receipt."""
    fields = ("conversation_id", "user_id", "last_read_message_id")
    meta = payload.get("meta")
    if set(payload) != {*fields, "meta"} or not isinstance(meta, dict):
        return None
    if (
        set(meta) != {"updated_at_ms"}
        or type(meta["updated_at_ms"]) is not int
        or meta["updated_at_ms"] <= 0
    ):
        return None
    if any(type(payload[k]) is not int or payload[k] <= 0 for k in fields):
        return None
    return payload["conversation_id"], payload["user_id"], payload["last_read_message_id"]


def _existing_read(
    conn: sqlite3.Connection, entity_id: str, actor: str, origin: str, payload: dict[str, Any]
) -> int | None:
    cursor = _read_cursor(payload)
    if not cursor or entity_id != f"{cursor[0]}:{cursor[1]}" or actor != str(cursor[1]):
        return None
    # Serialize lookup and insert even when separate host processes share the sidecar.
    conn.execute("BEGIN IMMEDIATE")
    row = conn.execute(
        """
        SELECT c.id, c.payload_json, o.status FROM sync_changes c
        LEFT JOIN sync_outbox o ON o.change_id=c.id AND o.entity_type=c.entity_type
          AND o.entity_id=c.entity_id AND o.operation=c.operation AND o.payload_json=c.payload_json
          AND c.operation='update' AND c.version=1 AND c.conflict_flag=0
        WHERE c.entity_type='im_read_state' AND c.entity_id=? AND c.origin_node=?
          AND c.actor=?
        ORDER BY c.id DESC LIMIT 1
        """,
        (entity_id, origin, actor),
    ).fetchone()
    if not row or row["status"] not in ("pending", "sent"):
        return None
    try:
        previous = decode_sync_object(row["payload_json"])
    except ValueError:
        return None
    return int(row["id"]) if _read_cursor(previous) == cursor else None


class SyncDb:
    """XCmax 同步数据库访问对象。每次操作新建连接（SQLite NullPool 风格）。"""

    def __init__(self) -> None:
        _initialize_database()

    @staticmethod
    def read_meta(key: str) -> dict[str, Any]:
        """Read JSON metadata without invoking the constructor's corruption recovery."""
        with _get_conn() as conn:
            _ensure_schema(conn)
            row = conn.execute("SELECT value FROM sync_meta WHERE key=?", (key,)).fetchone()
        if not row:
            return {}
        try:
            return cast("dict[str, Any]", json.loads(row[0] or "{}"))
        except (json.JSONDecodeError, TypeError):
            return {}

    @staticmethod
    def write_meta(key: str, value: dict[str, Any]) -> None:
        """Commit metadata using the existing sidecar connection and writer lock."""
        with _lock, _get_conn() as conn:
            _ensure_schema(conn)
            conn.execute(
                "INSERT OR REPLACE INTO sync_meta (key, value) VALUES (?, ?)",
                (key, json.dumps(value, ensure_ascii=False, default=str)),
            )
            conn.commit()

    @staticmethod
    def delete_meta(key: str) -> None:
        """Delete a transport projection through the existing metadata writer boundary."""
        with _lock, _get_conn() as conn:
            _ensure_schema(conn)
            conn.execute("DELETE FROM sync_meta WHERE key=?", (key,))
            conn.commit()

    def get_pending_inbox(self, limit: int = 200) -> list[dict[str, Any]]:
        with _get_conn() as conn:
            rows = conn.execute(
                "SELECT id, entity_type, entity_id, operation, payload_json, origin_node "
                "FROM sync_inbox WHERE status='pending' ORDER BY id LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(row) for row in rows]

    # ------------------------------------------------------------------
    # 变更写入
    # ------------------------------------------------------------------

    def append_change(
        self,
        entity_type: str,
        entity_id: str,
        operation: str,
        payload: dict[str, Any],
        *,
        version: int = 1,
        actor: str = "system",
        origin_node: str | None = None,
        enqueue_outbox: bool = True,
    ) -> int:
        """记录变更并可选写入 outbox；返回游标，重复的本地 IM 已读可复用原游标。"""
        now = datetime.now().isoformat(timespec="seconds")
        payload_json = json.dumps(payload, ensure_ascii=False, default=str)
        origin = origin_node or local_node_id()
        with _lock, _get_conn() as conn:
            if (
                entity_type == "im_read_state"
                and operation == "update"
                and enqueue_outbox
                and origin_node is None
                and version == 1
            ):
                existing = _existing_read(conn, entity_id, actor, origin, payload)
                if existing is not None:
                    return existing
            cur = conn.execute(
                """
                INSERT INTO sync_changes
                    (entity_type, entity_id, operation, payload_json, version, actor, origin_node, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entity_type,
                    entity_id,
                    operation,
                    payload_json,
                    version,
                    actor,
                    origin,
                    now,
                ),
            )
            change_id = cur.lastrowid
            if enqueue_outbox and origin_node in (None, "local"):
                conn.execute(
                    """
                    INSERT INTO sync_outbox
                        (change_id, entity_type, entity_id, operation, payload_json, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (change_id, entity_type, entity_id, operation, payload_json, now),
                )
            conn.commit()
        return int(change_id or 0)

    @staticmethod
    def _insert_inbox_rows(
        conn: sqlite3.Connection, items: list[dict[str, Any]], remote_cursor: int | None, now: str
    ) -> int:
        rows = []
        for item in items:
            entity_type, entity_id, operation, origin = _inbox_identity(item)
            rows.append(
                (
                    remote_cursor,
                    entity_type,
                    entity_id,
                    operation,
                    json.dumps(item.get("payload", {}), ensure_ascii=False, default=str),
                    origin,
                    now,
                )
            )
        conn.executemany(
            """
            INSERT INTO sync_inbox
                (remote_cursor, entity_type, entity_id, operation, payload_json, origin_node, received_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        return len(rows)

    def enqueue_inbox(self, items: list[dict[str, Any]], remote_cursor: int | None = None) -> int:
        """Enqueue pushed changes without advancing the pull checkpoint."""
        if not items:
            return 0
        now = datetime.now().isoformat(timespec="seconds")
        with _lock, _get_conn() as conn:
            if not any("delivery_id" in item for item in items):
                count = self._insert_inbox_rows(conn, items, remote_cursor, now)
                conn.commit()
                return count
            conn.execute("BEGIN IMMEDIATE")
            for item in items:
                identity = _push_identity(item)
                if identity is not None:
                    origin, delivery_id, fingerprint = identity
                    previous = conn.execute(
                        "SELECT r.fingerprint, r.inbox_id, r.origin_node AS receipt_origin, "
                        "r.delivery_id, i.entity_type, i.entity_id, "
                        "i.operation, i.origin_node, i.payload_json FROM sync_push_receipts r "
                        "LEFT JOIN sync_inbox i ON i.id=r.inbox_id "
                        "WHERE r.origin_node=? AND r.delivery_id=?",
                        (origin, delivery_id),
                    ).fetchone()
                    if previous is not None:
                        # A dangling receipt cannot prove durable delivery. Never replay
                        # an unknown effect or acknowledge a different stored message.
                        stored = (
                            previous["entity_type"],
                            previous["entity_id"],
                            previous["operation"],
                            previous["origin_node"],
                        )
                        if (
                            previous["fingerprint"] != fingerprint
                            or previous["receipt_origin"] != origin
                            or previous["delivery_id"] != delivery_id
                            or stored != _inbox_identity(item)
                            or not _stored_payload_matches(
                                previous["payload_json"], item.get("payload", {})
                            )
                        ):
                            raise DeliveryConflict(delivery_id, previous["inbox_id"])
                        continue
                self._insert_inbox_rows(conn, [item], remote_cursor, now)
                if identity is not None:
                    conn.execute(
                        "INSERT INTO sync_push_receipts VALUES (?,?,?,last_insert_rowid())",
                        identity,
                    )
            conn.commit()
            return len(items)

    @staticmethod
    def inbox_apply_lock():
        from app.utils.process_lock import exclusive_file_lock

        return exclusive_file_lock(str(_resolve_db_path()) + ".apply.lock", reject_symlink=True)

    def store_pulled_changes(self, items: list[dict[str, Any]]) -> int:
        """Commit an ordered peer page together with its durable resume cursor."""
        if not items:
            return 0
        ids: list[int] = []
        for item in items:
            value = item.get("id") if isinstance(item, dict) else None
            if isinstance(value, bool) or not isinstance(value, (int, str)):
                raise ValueError("sync changes require an integer cursor")
            cursor = int(value)
            if not 0 < cursor < 2**63 or (ids and cursor <= ids[-1]):
                raise ValueError("sync change cursors must be positive signed-64-bit integers and increasing")
            ids.append(cursor)

        now = datetime.now().isoformat(timespec="seconds")
        with _lock, _get_conn() as conn:
            # Other processes must see the committed cursor before staging this page.
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT value FROM sync_meta WHERE key='remote_cursor'").fetchone()
            previous = int(row[0]) if row else 0
            new_items = [item for cursor, item in zip(ids, items) if cursor > previous]
            if not new_items:
                return 0
            # Older peers omit an empty payload. Explicit non-objects are invalid.
            if any(not isinstance(item.get("payload", {}), dict) for item in new_items):
                raise ValueError("invalid sync change payload")
            count = self._insert_inbox_rows(conn, new_items, ids[-1], now)
            self._write_remote_cursor(conn, ids[-1], now)
            conn.commit()
            return count

    # ------------------------------------------------------------------
    # 状态查询
    # ------------------------------------------------------------------

    def get_status(self) -> dict[str, Any]:
        with _get_conn() as conn:
            conn.execute("BEGIN")
            local_cursor_row = conn.execute("SELECT MAX(id) FROM sync_changes").fetchone()
            local_cursor = local_cursor_row[0] if local_cursor_row else None

            remote_cursor_row = conn.execute(
                "SELECT value FROM sync_meta WHERE key='remote_cursor'"
            ).fetchone()
            remote_cursor = int(remote_cursor_row[0]) if remote_cursor_row else None

            last_sync_row = conn.execute(
                "SELECT value FROM sync_meta WHERE key='last_sync_at'"
            ).fetchone()
            last_sync_at = last_sync_row[0] if last_sync_row else None

            receipt = conn.execute(
                "SELECT received_at FROM sync_inbox ORDER BY id DESC LIMIT 1"
            ).fetchone()
            outbox = dict(
                conn.execute(
                    "SELECT status, COUNT(*) FROM sync_outbox "
                    "WHERE status IN ('pending', 'failed') GROUP BY status"
                )
            )
            inbox = dict(
                conn.execute(
                    "SELECT status, COUNT(*) FROM sync_inbox "
                    "WHERE status IN ('pending', 'conflict') GROUP BY status"
                )
            )

        return {
            "healthy": not (outbox or inbox),
            "local_cursor": local_cursor,
            "remote_cursor": remote_cursor,
            "outbox_count": outbox.get("pending", 0),
            "outbox_failed_count": outbox.get("failed", 0),
            "inbox_pending_count": inbox.get("pending", 0),
            "conflict_count": inbox.get("conflict", 0),
            "last_sync_at": last_sync_at,
            "last_received_at": receipt[0] if receipt else None,
        }

    def get_changes(
        self,
        since_cursor: int = 0,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        with _get_conn() as conn:
            rows = conn.execute(
                """
                SELECT id, entity_type, entity_id, operation, payload_json,
                       version, actor, origin_node, conflict_flag, created_at
                FROM sync_changes WHERE id > ? ORDER BY id LIMIT ?
                """,
                (since_cursor, limit),
            ).fetchall()
        result = []
        for row in rows:
            d = dict(row)
            d["payload"] = decode_sync_object(d.pop("payload_json"))
            result.append(d)
        return result

    def mobile_progress(
        self,
        user_id: int,
        tenant_id: int | None,
        *,
        delivered: int | None = None,
        ack: int | None = None,
    ) -> dict[str, Any]:
        """A mobile reader advances only its own acknowledged delivery watermark."""
        if type(user_id) is not int or user_id <= 0:
            raise ValueError("A verified mobile account is required")
        if tenant_id is not None and (type(tenant_id) is not int or tenant_id <= 0):
            raise ValueError("Invalid mobile tenant")
        key = f"mobile_sync:{tenant_id or 0}:{user_id}"
        with _get_conn() as conn:
            if delivered is not None or ack is not None:
                conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT value FROM sync_meta WHERE key=?", (key,)).fetchone()
            state = (
                json.loads(row[0]) if row else {"delivered": 0, "acked": 0, "last_sync_at": None}
            )
            if ack is not None:
                if ack > state["delivered"]:
                    raise ValueError("Cursor has not been delivered to this account")
                state["acked"] = max(ack, state["acked"])
            if delivered is not None:
                state["delivered"] = max(state["delivered"], delivered)
            if delivered is not None or ack is not None:
                state["last_sync_at"] = datetime.now().isoformat(timespec="seconds")
                conn.execute(
                    "INSERT OR REPLACE INTO sync_meta(key,value) VALUES (?,?)",
                    (key, json.dumps(state)),
                )
                conn.commit()
            return state

    def mobile_im_rows(
        self, conversations: list[int], *, since: int | None, limit: int
    ) -> Generator[dict[str, Any], None, None]:
        """Read only events linked to the caller's current host conversation memberships."""
        if not conversations:
            return
        if since is None:
            source = "SELECT c.id,c.entity_type,c.entity_id,c.operation,c.payload_json,c.received_at FROM sync_inbox c WHERE c.status='conflict'"
            suffix = " ORDER BY id DESC LIMIT ?"
            args = ()
        else:
            source = (
                "SELECT c.id,c.entity_type,c.entity_id,c.operation,c.payload_json,c.version,"
                "c.created_at,c.origin_node,c.actor FROM sync_changes c WHERE c.id>? AND "
                + _LOCAL_CHANGE
            )
            suffix = " ORDER BY c.id LIMIT ?"
            args = (since, local_node_id())
        # The JSON field selects candidates; the domain rechecks the immutable receipt and current fact.
        sql = (
            source
            + """
          AND c.entity_type IN ('im_message','im_read_state')
          AND CASE WHEN json_valid(c.payload_json) THEN json_extract(c.payload_json,'$.conversation_id') END
              IN (SELECT value FROM json_each(?))
        """
            + suffix
        )
        with _get_conn() as conn:
            for row in conn.execute(sql, (*args, json.dumps(conversations), limit)):
                yield dict(row)

    @staticmethod
    def outbox_push_lock() -> FileLock:
        return FileLock(str(_resolve_db_path().resolve()) + ".push.lock", timeout=0, mode=0o600)

    def get_pending_outbox(self, limit: int = 100) -> list[dict[str, Any]]:
        with _get_conn() as conn:
            rows = conn.execute(
                f"""
                SELECT o.id, o.change_id, o.entity_type, o.entity_id, o.operation,
                       o.payload_json, o.remote_host, c.origin_node AS delivery_origin,
                       c.payload_json AS original_payload
                FROM sync_outbox o LEFT JOIN sync_changes c ON c.id=o.change_id
                  AND c.entity_type=o.entity_type COLLATE BINARY
                  AND c.entity_id=o.entity_id COLLATE BINARY
                  AND c.operation=o.operation COLLATE BINARY
                WHERE {_OUTBOX_HEAD}
                ORDER BY o.retry_count, o.id LIMIT ?
                """,
                (limit,),
            ).fetchall()
            if not rows:
                return []
            key = "outbox_delivery_namespace_v1"
            saved = conn.execute("SELECT value FROM sync_meta WHERE key=?", (key,)).fetchone()
            if saved is None:
                conn.execute(
                    "INSERT OR IGNORE INTO sync_meta(key,value) VALUES(?,?)",
                    (key, str(uuid.uuid4())),
                )
                conn.commit()
                saved = conn.execute("SELECT value FROM sync_meta WHERE key=?", (key,)).fetchone()
            namespace = uuid.UUID(saved[0])
        result = []
        for row in rows:
            d = dict(row)
            d["delivery_id"] = str(uuid.uuid5(namespace, str(d["id"])))
            raw = d.pop("payload_json")
            original = d.pop("original_payload")
            origin = d["delivery_origin"]
            try:
                payload = decode_sync_object(raw)
            except ValueError:
                payload = None
            # Reuse the existing review path; never invent an origin after restart.
            valid_origin = isinstance(origin, str) and origin and origin == origin.strip()
            if not valid_origin or (
                payload is not None
                and raw != original
                and not _stored_payload_matches(original, payload)
            ):
                payload = None
            d["payload"] = payload
            result.append(d)
        return result

    def outbox_change_was_sent(self, change_id: int) -> bool:
        with _get_conn() as conn:
            row = conn.execute(
                "SELECT 1 FROM sync_outbox WHERE change_id=? "
                "AND status='sent' AND sent_at IS NOT NULL LIMIT 1",
                (change_id,),
            ).fetchone()
        return row is not None

    def delivery_still_pending(self, expected: dict[str, Any]) -> bool:
        """Recheck the batch snapshot and close the reader before sending any bytes."""
        with _get_conn() as conn:
            return self._matches_pending_delivery(conn, expected["id"], expected, for_update=False)

    @staticmethod
    def _matches_pending_delivery(
        conn: sqlite3.Connection,
        outbox_id: int,
        expected: dict[str, Any],
        *,
        for_update: bool = True,
    ) -> bool:
        """Bind sends and late replies to the same original outbox and change records."""
        if expected["id"] != outbox_id:
            return False
        if for_update:
            conn.execute("BEGIN IMMEDIATE")
        # Ordering controls whether we may send. Once sent, preserve the reply
        # for this exact delivery even if an earlier row is reopened meanwhile.
        eligible = "o.status='pending'" if for_update else _OUTBOX_HEAD
        row = conn.execute(
            f"""
            SELECT o.payload_json, c.payload_json AS original_payload, m.value AS namespace
            FROM sync_outbox o JOIN sync_changes c ON c.id=o.change_id
            JOIN sync_meta m ON m.key COLLATE BINARY='outbox_delivery_namespace_v1'
            WHERE o.id=:id AND {eligible} AND o.change_id=:change_id
              AND o.remote_host COLLATE BINARY=:remote_host
              AND c.origin_node COLLATE BINARY=:delivery_origin
              AND o.entity_type COLLATE BINARY=:entity_type AND c.entity_type COLLATE BINARY=:entity_type
              AND o.entity_id COLLATE BINARY=:entity_id AND c.entity_id COLLATE BINARY=:entity_id
              AND o.operation COLLATE BINARY=:operation AND c.operation COLLATE BINARY=:operation
            """,
            expected,
        ).fetchone()
        if row is None or not isinstance(row["namespace"], str):
            return False
        try:
            namespace = uuid.UUID(row["namespace"])
        except ValueError:
            return False
        return (
            str(uuid.uuid5(namespace, str(outbox_id))) == expected["delivery_id"]
            and _stored_payload_matches(row["payload_json"], expected["payload"])
            and _stored_payload_matches(row["original_payload"], expected["payload"])
        )

    def mark_outbox_sent(self, outbox_id: int, *, expected: dict[str, Any] | None = None) -> bool:
        now = datetime.now().isoformat(timespec="seconds")
        with _lock, _get_conn() as conn:
            if expected is not None and not self._matches_pending_delivery(
                conn, outbox_id, expected
            ):
                return False
            changed = conn.execute(
                "UPDATE sync_outbox SET status='sent', sent_at=? WHERE id=? AND status='pending'",
                (now, outbox_id),
            )
            conn.commit()
            return changed.rowcount == 1

    def mark_outbox_failed(
        self,
        outbox_id: int,
        error: str,
        retry: bool = True,
        *,
        expected: dict[str, Any] | None = None,
    ) -> None:
        with _lock, _get_conn() as conn:
            if expected is not None and not self._matches_pending_delivery(
                conn, outbox_id, expected
            ):
                return
            conn.execute(
                """
                UPDATE sync_outbox
                SET status=?, retry_count=retry_count+1, last_error=?
                WHERE id=? AND status='pending'
                """,
                ("pending" if retry else "failed", error, outbox_id),
            )
            conn.commit()

    @staticmethod
    def _write_remote_cursor(conn: sqlite3.Connection, cursor: int, now: str) -> None:
        conn.executemany(
            "INSERT OR REPLACE INTO sync_meta (key, value) VALUES (?, ?)",
            [("remote_cursor", str(cursor)), ("last_sync_at", now)],
        )

    def update_remote_cursor(self, cursor: int) -> None:
        with _lock, _get_conn() as conn:
            self._write_remote_cursor(conn, cursor, datetime.now().isoformat(timespec="seconds"))
            conn.commit()

    @staticmethod
    def list_conflicts(limit: int) -> list[dict[str, Any]]:
        with _get_conn() as conn:
            rows = conn.execute(
                "SELECT id, entity_type, entity_id, operation, conflict_note, received_at "
                "FROM sync_inbox WHERE status='conflict' ORDER BY id DESC LIMIT ?",
                (max(1, min(limit, 500)),),
            ).fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def get_conflict(inbox_id: int) -> dict[str, Any] | None:
        with _get_conn() as conn:
            row = conn.execute(
                "SELECT id, entity_type, entity_id, operation, payload_json FROM sync_inbox "
                "WHERE id=? AND status='conflict'",
                (inbox_id,),
            ).fetchone()
        return dict(row) if row is not None else None

    @staticmethod
    def resolve_conflict(inbox_id: int, *, applied: bool) -> bool:
        # Compare-and-set prevents concurrent decisions from overwriting each other.
        with _lock, _get_conn() as conn:
            cursor = conn.execute(
                "UPDATE sync_inbox SET status=?, applied_at=? WHERE id=? AND status='conflict'",
                (
                    "applied" if applied else "skipped",
                    datetime.now().isoformat(timespec="seconds") if applied else None,
                    inbox_id,
                ),
            )
            conn.commit()
            return cursor.rowcount == 1

    @staticmethod
    def matches_local_change(row: dict[str, Any]) -> bool:
        """Compare the original server-created receipt, including its revision metadata."""
        try:
            payload = json.dumps(decode_sync_object(row["payload_json"]), sort_keys=True)
        except ValueError:
            return False
        with _get_conn() as conn:
            candidates = conn.execute(
                "SELECT c.payload_json FROM sync_changes c WHERE c.entity_type=? AND c.entity_id=? AND c.operation=? AND "
                + _LOCAL_CHANGE,
                (row["entity_type"], row["entity_id"], row["operation"], local_node_id()),
            )
            for candidate in candidates:
                try:
                    original = json.dumps(decode_sync_object(candidate[0]), sort_keys=True)
                except ValueError:
                    continue
                if original == payload:
                    return True
            return False

    def begin_inbox_effect(self, inbox_id: int) -> bool:
        """A crash after this point requires reconciliation for non-replayable effects."""
        with _lock, _get_conn() as conn:
            inserted = conn.execute(
                "INSERT OR IGNORE INTO sync_meta(key,value) VALUES (?,?)",
                (f"inbox_effect_started:{inbox_id}", "unconfirmed"),
            ).rowcount
            conn.commit()
            return inserted == 1

    def mark_inbox_applied(self, inbox_id: int) -> None:
        now = datetime.now().isoformat(timespec="seconds")
        with _lock, _get_conn() as conn:
            conn.execute(
                "UPDATE sync_inbox SET status='applied', applied_at=? WHERE id=?",
                (now, inbox_id),
            )
            conn.execute("DELETE FROM sync_meta WHERE key=?", (f"inbox_effect_started:{inbox_id}",))
            conn.commit()

    def mark_inbox_conflict(self, inbox_id: int, note: str) -> None:
        with _lock, _get_conn() as conn:
            conn.execute(
                "UPDATE sync_inbox SET status='conflict', conflict_note=? WHERE id=?",
                (note, inbox_id),
            )
            conn.execute("DELETE FROM sync_meta WHERE key=?", (f"inbox_effect_started:{inbox_id}",))
            conn.commit()
