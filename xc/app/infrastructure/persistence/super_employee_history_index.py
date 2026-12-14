"""Disposable owner-scoped offsets into the authoritative encrypted JSONL history."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import shutil
import sqlite3
import tempfile
from contextlib import closing, contextmanager
from pathlib import Path

from cryptography.fernet import InvalidToken

from app.domain.super_employee import (
    DISPATCHER_MESSAGE_KIND,
    PARA_TERMINAL_TASK_STATUSES,
    confirmed_cancellation,
)

_RELATED_ROW_QUERIES = {
    ("request", "direct"): (
        "SELECT n,pos,width FROM rows WHERE owner=? AND request=? AND direct=1 ORDER BY n LIMIT 1"
    ),
    ("request", "result"): (
        "SELECT n,pos,width FROM rows WHERE owner=? AND request=? AND result=1 ORDER BY n LIMIT 1"
    ),
    ("task", "result"): (
        "SELECT n,pos,width FROM rows WHERE owner=? AND task=? AND result=1 ORDER BY n LIMIT 1"
    ),
}


class HistoryIndexUnavailable(Exception):
    """The derived index could not be opened before receipt recovery started."""


class RecoveryRows(list):
    """The original synchronizer may update these rows and append recovered replies."""

    def __init__(self, index, db, offsets, owner, stream):
        super().__init__()
        self.index, self.db, self.owner, self.stream = index, db, owner, stream
        self.originals = {}
        self.pending_rows = []
        self.dispatch_rows = []
        for entry in offsets:
            self.load(entry)

    def load(self, entry):
        if entry is None:
            return None
        ordinal, offset, width = entry
        if ordinal in self.originals:
            return self.originals[ordinal][0]
        self.stream.seek(offset)
        row = self.index.repository.decode_line(self.stream.read(width), self.index.cipher)
        if row is None or int(row.get("user_id") or 0) != self.owner:
            raise ValueError("history offset does not address its owner")
        self.originals[ordinal] = (row, dict(row), offset, width)
        self.append(row)
        return row

    def original_result(self, task_id, subtask_id):
        entry = self.db.execute(
            "SELECT n, pos, width FROM rows WHERE owner=? AND task=? AND subtask=? AND result=1 ORDER BY n LIMIT 1",
            (self.index.tag(self.owner), self.index.tag(task_id), self.index.tag(subtask_id)),
        ).fetchone()
        return self.load(entry)


class HistoryIndex:
    def __init__(self, repository, profile, sync, policy):
        self.repository, self.profile, self.sync, self.policy = repository, profile, sync, policy
        self.path = repository.messages_path.with_suffix(".offsets-v1.sqlite")
        self.cipher = None
        self.salt = b""

    def tag(self, value):
        if value is None or value == "":
            return b""
        return hmac.digest(self.salt, str(value).encode(), hashlib.sha256)[:16]

    def row_fields(self, row):
        request = str(row.get("dispatch_request_id") or "")
        task = str(row.get("task_id") or "")
        kind = row.get("kind")
        legacy = dict(row)
        upgrade = self.sync.upgrade_legacy_dispatcher_row(legacy)
        dispatcher = legacy.get("kind") == DISPATCHER_MESSAGE_KIND
        pending = (
            dispatcher
            and row.get("dispatcher") == "para_api"
            and row.get("status")
            in {
                "dispatching",
                "dispatch_unknown",
                "dispatch_pending",
            }
        )
        direct = kind == self.profile.direct_kind
        result = kind == self.profile.result_kind
        blocks_reply = (
            direct or result or (row.get("role") == "assistant" and kind != DISPATCHER_MESSAGE_KIND)
        )
        blocks_reply = (
            blocks_reply
            or row.get("reconciliation_required")
            or row.get("status")
            in {
                "dispatching",
                "dispatch_unknown",
            }
            or row.get("dispatcher") in {"para_api", "webhook"}
        )
        static = (
            row.get("role") == "user"
            and request
            and bool(self.policy.direct_reply_body(str(row.get("body") or "")))
        )
        return (
            self.tag(int(row.get("user_id") or 0)),
            self.tag(request),
            self.tag(task or legacy.get("task_id")),
            self.tag(row.get("subtask_id")),
            int(bool(static)),
            int(bool(blocks_reply)),
            int(bool(dispatcher)),
            int(bool(pending)),
            int(bool(upgrade)),
            int(bool(direct)),
            int(bool(result)),
            # 2 excludes confirmed cancellations even without a child result.
            # Older rows keep their eligibility until a matching observation.
            2
            if confirmed_cancellation(row)
            else int((row.get("task_status") or row.get("status")) in PARA_TERMINAL_TASK_STATUSES),
        )

    @contextmanager
    def open(self, before, *, rebuild):
        self.cipher = self.repository._message_cipher()
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS state(receipt BLOB)")
            db.execute(
                "CREATE TABLE IF NOT EXISTS pending_cursor (owner BLOB PRIMARY KEY, before_n INTEGER NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS rows (n INTEGER PRIMARY KEY, pos INTEGER, width INTEGER, "
                "owner BLOB, request BLOB, task BLOB, subtask BLOB, static INTEGER, blocks INTEGER, "
                "dispatcher INTEGER, pending INTEGER, legacy INTEGER, direct INTEGER, result INTEGER, terminal INTEGER, "
                "needs_static INTEGER, needs_dispatch INTEGER)"
            )
            for name, fields in (
                ("pages", "owner,n"),
                ("requests", "owner,request,blocks"),
                ("direct_support", "owner,request,direct,n"),
                ("result_support", "owner,request,result,n"),
                ("task_support", "owner,task,result,n"),
                ("task_dispatch", "owner,task,dispatcher,n"),
                ("tasks", "owner,task,result,subtask"),
                ("pending", "owner,pending,n"),
                ("dispatch", "owner,needs_dispatch,n"),
                ("legacy", "owner,legacy,n"),
                ("static", "owner,needs_static,n"),
            ):
                db.execute(f"CREATE INDEX IF NOT EXISTS {name} ON rows({fields})")
            current = db.execute("SELECT receipt FROM state").fetchone()
            valid = False
            if current:
                try:
                    version, salt = json.loads(self.cipher.decrypt(current[0]))
                    self.salt = bytes.fromhex(salt)
                    valid = tuple(version) == before
                except (ValueError, InvalidToken, TypeError):
                    pass
            if not valid:
                if not rebuild and before is not None:
                    yield None
                    return
                db.execute("DELETE FROM rows")
                db.execute("DELETE FROM pending_cursor")
                self.salt = os.urandom(32)
                if before is not None:
                    with self.repository.messages_path.open("rb") as stream:
                        offset = 0
                        for line in stream:
                            row = self.repository.decode_line(line, self.cipher)
                            if row:
                                self.add(db, offset, len(line), row)
                            offset += len(line)
                    self.mark(db, before)
            yield db

    def mark(self, db, version):
        token = self.cipher.encrypt(json.dumps([version, self.salt.hex()]).encode())
        db.execute("DELETE FROM state")
        db.execute("INSERT INTO state VALUES (?)", (token,))

    def add(self, db, pos, width, row, *, ordinal=None):
        fields = self.row_fields(row)
        db.execute(
            "INSERT INTO rows VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,0)",
            (ordinal, pos, width, *fields),
        )
        self.update_candidates(db, *fields[:3])

    @staticmethod
    def update_candidates(db, owner, request, task):
        # Maintain recovery eligibility on writes. The next GET only performs
        # bounded seeks, including when every prior dispatch has already settled.
        for field, value in (("request", request), ("task", task)):
            if value:
                db.execute(
                    """UPDATE rows AS r SET
                    needs_static=(static=1 AND NOT EXISTS (
                        SELECT 1 FROM rows x WHERE x.owner=r.owner AND x.request=r.request AND x.blocks=1)),
                    needs_dispatch=(dispatcher=1 AND r.terminal<>2 AND length(r.task)>0 AND NOT EXISTS (
                        SELECT 1 FROM rows x WHERE x.owner=r.owner AND length(r.request)>0
                        AND x.request=r.request AND x.direct=1) AND NOT (r.terminal=1 AND (
                            EXISTS (SELECT 1 FROM rows x WHERE x.owner=r.owner AND x.task=r.task AND x.result=1)
                            OR EXISTS (SELECT 1 FROM rows x WHERE x.owner=r.owner AND length(r.request)>0
                                       AND x.request=r.request AND x.result=1))))
                    WHERE r.owner=? AND r."""
                    + field
                    + "=? AND (static=1 OR dispatcher=1)",
                    (owner, value),
                )

    def appended(self, before, entries):
        with self.open(before, rebuild=False) as db:
            if db is not None:
                for pos, width, row in entries:
                    self.add(db, pos, width, row)
                self.mark(db, self.repository._history_version())

    @staticmethod
    def select_pending(db, owner):
        return HistoryIndex._observations(db, owner, tasks=False)

    @staticmethod
    def _observations(db, owner, *, tasks):
        """ACKs and task progress rotate independently in the disposable index."""
        # Owner tags are fixed-width. Prefixing the task cursor keeps existing ACK
        # positions intact and allows both to reset with the index on rebuild.
        key = b"task:" + owner if tasks else owner
        query = "SELECT n,pos,width,request,task FROM rows WHERE owner=? AND "
        query += "needs_dispatch=1" if tasks else "pending=1"
        tail = " ORDER BY n DESC LIMIT ?"
        cursor = db.execute("SELECT before_n FROM pending_cursor WHERE owner=?", (key,)).fetchone()
        latest = db.execute(query + tail, (owner, 8)).fetchall()
        selected = latest
        if cursor and latest:
            # Keep the newest active task responsive even during a long backlog.
            head = latest[:1] if tasks else []
            before = min(cursor[0], head[0][0]) if head else cursor[0]
            earlier = db.execute(
                query + " AND n<?" + tail, (owner, before, 8 - len(head))
            ).fetchall()
            if earlier:
                selected = head + earlier
        if selected:
            db.execute(
                "INSERT INTO pending_cursor(owner,before_n) VALUES (?,?) "
                "ON CONFLICT(owner) DO UPDATE SET before_n=excluded.before_n",
                (key, selected[-1][0]),
            )
        elif cursor:
            db.execute("DELETE FROM pending_cursor WHERE owner=?", (key,))
        return selected

    def select(self, db, uid, stream):
        owner = self.tag(uid)
        predicates = ("r.legacy=1", "r.needs_static=1")
        pending = self.select_pending(db, owner)
        dispatch = self._observations(db, owner, tasks=True)
        entries = {}
        related = set()

        def include(candidates):
            for n, pos, width, request, task in candidates:
                entries[n] = (n, pos, width)
                if request:
                    related.update((("request", request, "direct"), ("request", request, "result")))
                if task:
                    related.add(("task", task, "result"))

        include(pending)
        include(dispatch)
        for predicate in predicates:
            include(
                db.execute(
                    "SELECT n,pos,width,request,task FROM rows r WHERE r.owner=? AND "
                    + predicate
                    + " ORDER BY n DESC LIMIT 8",
                    (owner,),
                )
            )
        for field, value, kind in related:
            support = db.execute(_RELATED_ROW_QUERIES[field, kind], (owner, value)).fetchone()
            if support:
                entries[support[0]] = support
        work = RecoveryRows(self, db, sorted(entries.values()), uid, stream)
        # Other candidate classes may include newer pending rows. They must not
        # displace this round's explicitly selected ACK observations.
        work.pending_rows = [work.originals[entry[0]][0] for entry in pending]
        work.dispatch_rows = [work.originals[entry[0]][0] for entry in dispatch]
        return work

    def store_recovery(self, db, rows):
        originals = {id(row) for row, _, _, _ in rows.originals.values()}
        added = [row for row in rows if id(row) not in originals]
        changed = [
            (n, row, pos, width)
            for n, (row, prior, pos, width) in rows.originals.items()
            if row != prior
        ]
        if not changed and not added:
            return
        path = self.repository.messages_path
        if changed:
            fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
            try:
                with os.fdopen(fd, "wb") as target, path.open("rb") as source:
                    for n, row, pos, width in sorted(changed):
                        remaining = pos - source.tell()
                        while remaining:
                            chunk = source.read(min(remaining, 1024 * 1024))
                            if not chunk:
                                raise ValueError("history shortened")
                            target.write(chunk)
                            remaining -= len(chunk)
                        source.seek(width, 1)
                        data = self.repository._encrypted_json_line(row, self.cipher).encode()
                        current = target.tell()
                        target.write(data)
                        delta = len(data) - width
                        if delta:
                            db.execute("UPDATE rows SET pos=pos+? WHERE n>?", (delta, n))
                        old = db.execute(
                            "SELECT owner,request,task FROM rows WHERE n=?", (n,)
                        ).fetchone()
                        db.execute("DELETE FROM rows WHERE n=?", (n,))
                        self.add(db, current, len(data), row, ordinal=n)
                        self.update_candidates(db, *old)
                    shutil.copyfileobj(source, target, length=1024 * 1024)
                    self.write_new(db, target, added)
                    target.flush()
                    os.fsync(target.fileno())
                os.replace(tmp, path)
            finally:
                Path(tmp).unlink(missing_ok=True)
        else:
            with path.open("ab") as target:
                self.write_new(db, target, added)
                target.flush()
                os.fsync(target.fileno())
        self.mark(db, self.repository._history_version())

    def write_new(self, db, target, rows):
        for row in rows:
            data = self.repository._encrypted_json_line(row, self.cipher).encode()
            self.add(db, target.tell(), len(data), row)
            target.write(data)

    def _task_messages(self, db, uid, stream, task_ids):
        # A page boundary can separate an unresolved dispatch from its result.
        # Read both sides from the same snapshot after a single recovery round.
        offsets = []
        owner = self.tag(uid)
        for task_id in task_ids:
            params = (owner, self.tag(task_id))
            dispatch = db.execute(
                "SELECT n,pos,width FROM rows WHERE owner=? AND task=? AND dispatcher=1 "
                "ORDER BY n DESC LIMIT 1",
                params,
            ).fetchone()
            if dispatch:
                offsets.append(dispatch)
            # Only the latest version of each child belongs to this report.
            results = db.execute(
                "SELECT n,pos,width FROM rows WHERE n IN ("
                "SELECT MAX(n) FROM rows WHERE owner=? AND task=? AND result=1 GROUP BY subtask)",
                params,
            ).fetchall()
            if not results:
                results = db.execute(
                    "SELECT n,pos,width FROM rows WHERE owner=? AND task=? AND dispatcher=0 "
                    "ORDER BY n DESC LIMIT 1",
                    params,
                ).fetchall()
            offsets.extend(results)
        rows = RecoveryRows(self, db, sorted(offsets), uid, stream)
        if any(row.get("task_id") not in task_ids for row in rows):
            raise ValueError("history offset does not address its task")
        return list(rows)

    def read(self, uid, size, synchronize, task_ids=None):
        version = self.repository._history_version()
        recovery_started = False
        try:
            with self.open(version, rebuild=True) as db:
                with self.repository.messages_path.open("rb") as stream:
                    work = self.select(db, uid, stream)
                    recovery_started = True
                    if work:
                        synchronize(work)
                self.store_recovery(db, work)
                with self.repository.messages_path.open("rb") as stream:
                    if task_ids is not None:
                        return self._task_messages(db, uid, stream, task_ids)
                    entries = db.execute(
                        "SELECT n,pos,width FROM rows WHERE owner=? ORDER BY n DESC LIMIT ?",
                        (self.tag(uid), size),
                    ).fetchall()
                    return list(RecoveryRows(self, db, reversed(entries), uid, stream))
        except (sqlite3.DatabaseError, OSError) as error:
            if recovery_started:
                raise
            raise HistoryIndexUnavailable from error
