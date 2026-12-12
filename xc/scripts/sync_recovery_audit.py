#!/usr/bin/env python3
"""Offline, read-only XCAGI #1662 delivery reconciliation; never replays rows."""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
import uuid
from collections import Counter
from contextlib import closing
from pathlib import Path


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def decode(raw):
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("duplicate JSON key")
        return result
    # Match the authoritative sync decoder: byte payloads are UTF-8 only.
    text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
    value = json.loads(text, object_pairs_hook=unique)
    if not isinstance(value, dict):
        raise ValueError("expected object")
    canonical(value)
    return value


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def snapshot(path):
    path = Path(path).resolve(strict=True)
    if not path.is_file():
        raise ValueError("not a snapshot")
    for suffix in ("-wal", "-shm", "-journal"):
        if Path(str(path) + suffix).exists():
            raise ValueError("snapshot has journal sidecars")
    return path


def read_only(path):
    db = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only=ON")
    db.execute("PRAGMA trusted_schema=OFF")
    return db


def require_table(db, name, columns):
    row = db.execute(
        "SELECT type FROM sqlite_master WHERE name=?", (name,)
    ).fetchone()
    if row is None or row[0] != "table":
        raise ValueError("unsupported snapshot schema")
    info = db.execute(f"PRAGMA table_info({name})").fetchall()
    actual = {r[1] for r in info}
    # A page cursor and the original-change join must each identify one row.
    if name in {"sync_outbox", "sync_changes"}:
        keys = [(r[1], r[2].upper()) for r in info if r[5]]
        if keys != [("id", "INTEGER")]:
            raise ValueError("unsupported source key")
    if not set(columns).issubset(actual):
        raise ValueError("unsupported snapshot schema")


def classify(row, peer, namespace, receipt_table, inbox_table):
    try:
        payload = decode(row["payload_json"])
        original = decode(row["original_payload"])
        if (
            not row["origin"]
            or not row["entity_type"]
            or not row["entity_id"]
            or row["operation"] not in {"insert", "update", "delete", "sync"}
            or canonical(payload) != canonical(original)
            or any(row[k] != row["original_" + k]
                   for k in ("entity_type", "entity_id", "operation"))
        ):
            return "source_original_mismatch"
        origin = row["origin"]
        if not isinstance(origin, str) or origin != origin.strip():
            return "source_origin_ambiguous"
        if namespace is None:
            return "legacy_identity_unknown"
        delivery = str(uuid.uuid5(namespace, str(row["id"])))
        message = {
            "entity_type": row["entity_type"],
            "entity_id": row["entity_id"],
            "operation": row["operation"],
            "payload": payload,
            "origin_node": origin,
            "delivery_id": delivery,
        }
        fingerprint = hashlib.sha256(canonical(message)).hexdigest()
        if receipt_table is None:
            return "peer_ledger_unavailable"
        receipts = peer.execute(
            f"SELECT origin_node,delivery_id,fingerprint,inbox_id FROM {receipt_table}"
            " WHERE origin_node=? AND delivery_id=? LIMIT 2",
            (origin, delivery),
        ).fetchall()
        if not receipts:
            # Missing receipt never proves an older delivery did not execute.
            return "receipt_absent_unknown"
        # Keep the indexed lookup and duplicate check, but never let the
        # snapshot's SQL collation substitute a different delivery identity.
        if (len(receipts) != 1 or receipts[0]["origin_node"] != origin
                or receipts[0]["delivery_id"] != delivery
                or receipts[0]["fingerprint"] != fingerprint):
            return "receipt_identity_conflict"
        receipt = receipts[0]
        inbox = peer.execute(
            f"SELECT entity_type,entity_id,operation,payload_json,origin_node,status "
            f"FROM {inbox_table} WHERE id=? LIMIT 2",
            (receipt["inbox_id"],),
        ).fetchall()
        if len(inbox) != 1:
            return "receipt_inbox_missing_or_duplicate"
        received = inbox[0]
        if (
            any(received[k] != message[k]
                for k in ("entity_type", "entity_id", "operation", "origin_node"))
            or canonical(decode(received["payload_json"])) != canonical(payload)
        ):
            return "receipt_inbox_mismatch"
        status = received["status"]
        if status not in {"applied", "pending", "conflict", "skipped"}:
            return "receipt_inbox_status_unknown"
        return "receipt_verified_" + status
    except (ValueError, TypeError, OverflowError, RecursionError):
        return "invalid_original_or_inbox_payload"


def reconcile(source, peer, peer_kind, host, after_id=0, limit=200,
              expected_source=None, expected_peer=None, expected_scope=None):
    if not isinstance(host, str):
        raise ValueError("invalid destination")
    if not 1 <= limit <= 1000 or after_id < 0:
        raise ValueError("invalid page bounds")
    if after_id and (not expected_source or not expected_peer or not expected_scope):
        raise ValueError("resume requires both snapshot digests and scope")
    source, peer = snapshot(source), snapshot(peer)
    if source.samefile(peer):
        raise ValueError("source and peer must differ")
    source_sha, peer_sha = digest(source), digest(peer)
    if ((expected_source and source_sha != expected_source)
            or (expected_peer and peer_sha != expected_peer)):
        raise ValueError("snapshot digest mismatch")
    if peer_kind not in {"host", "modstore"}:
        raise ValueError("unsupported peer kind")
    scope = hashlib.sha256(canonical([source_sha, peer_sha, peer_kind, host])).hexdigest()
    if expected_scope and expected_scope != scope:
        raise ValueError("resume scope mismatch")
    prefix = "sync" if peer_kind == "host" else "xcmax"
    inbox_table = prefix + "_inbox"
    receipt_table = prefix + "_push_receipts"
    with closing(read_only(source)) as src, closing(read_only(peer)) as dst:
        require_table(src, "sync_outbox", (
            "id", "change_id", "entity_type", "entity_id", "operation",
            "payload_json", "remote_host", "status"))
        require_table(src, "sync_changes", (
            "id", "entity_type", "entity_id", "operation", "payload_json", "origin_node"))
        require_table(src, "sync_meta", ("key", "value"))
        require_table(src, "sync_inbox", ("status",))
        require_table(dst, inbox_table, (
            "id", "entity_type", "entity_id", "operation", "payload_json", "origin_node", "status"))
        if dst.execute("SELECT 1 FROM sqlite_master WHERE name=?", (receipt_table,)).fetchone():
            require_table(dst, receipt_table, ("origin_node", "delivery_id", "fingerprint", "inbox_id"))
        else:
            receipt_table = None
        namespaces = src.execute(
            "SELECT value FROM sync_meta WHERE key COLLATE BINARY='outbox_delivery_namespace_v1' LIMIT 2"
        ).fetchall()
        namespace = uuid.UUID(namespaces[0][0]) if len(namespaces) == 1 else None
        if len(namespaces) > 1:
            raise ValueError("ambiguous namespace")
        # NULL destinations match neither = nor <>, and the first cursor is 0.
        if src.execute(
            "SELECT 1 FROM sync_outbox WHERE typeof(remote_host) != 'text' "
            "OR typeof(id) != 'integer' OR id <= 0 LIMIT 1"
        ).fetchone():
            raise ValueError("unpageable outbox row")
        totals = dict(src.execute(
            "SELECT status,COUNT(*) FROM sync_outbox WHERE remote_host COLLATE BINARY=? GROUP BY status COLLATE BINARY", (host,)
        ).fetchall())
        other_destinations = src.execute(
            "SELECT COUNT(*) FROM sync_outbox WHERE remote_host COLLATE BINARY<>?", (host,)
        ).fetchone()[0]
        inbox_totals = dict(src.execute(
            "SELECT status,COUNT(*) FROM sync_inbox GROUP BY status COLLATE BINARY"
        ).fetchall())
        if not set(totals).issubset({"pending", "sent", "failed", "skipped"}):
            raise ValueError("unknown source outbox status")
        if not set(inbox_totals).issubset({"pending", "applied", "conflict", "skipped"}):
            raise ValueError("unknown source inbox status")
        rows = src.execute(
            "SELECT o.id,o.status,o.entity_type,o.entity_id,o.operation,o.payload_json,"
            "c.origin_node AS origin,c.entity_type AS original_entity_type,"
            "c.entity_id AS original_entity_id,c.operation AS original_operation,"
            "c.payload_json AS original_payload FROM sync_outbox o "
            "LEFT JOIN sync_changes c ON c.id=o.change_id "
            "WHERE o.remote_host COLLATE BINARY=? AND o.id>? ORDER BY o.id LIMIT ?",
            (host, after_id, limit + 1),
        ).fetchall()
        counts = Counter()
        items = []
        for row in rows[:limit]:
            category = classify(row, dst, namespace, receipt_table, inbox_table)
            counts[category] += 1
            items.append({"outbox_id": row["id"], "source_status": row["status"],
                          "evidence": category})
    if digest(snapshot(source)) != source_sha or digest(snapshot(peer)) != peer_sha:
        raise ValueError("snapshot changed during reconciliation")
    return {
        "mode": "offline_read_only", "source_sha256": source_sha,
        "peer_sha256": peer_sha, "peer_kind": peer_kind, "scope_sha256": scope,
        "source_status_totals": totals,
        "other_destination_rows": other_destinations, "source_inbox_status_totals": inbox_totals,
        "page_counts": dict(counts), "rows": items,
        "has_more": len(rows) > limit, "next_after_id": items[-1]["outbox_id"] if items else after_id,
        "production_mutations": 0, "business_verified": False,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True)
    parser.add_argument("--peer", required=True)
    parser.add_argument("--peer-kind", required=True, choices=["host", "modstore"])
    parser.add_argument("--peer-host", required=True, help="exact source outbox remote_host; empty allowed")
    parser.add_argument("--paired-snapshots-verified", action="store_true",
                        help="operator verified same authorized tenant and original peer, consistent offline copies")
    parser.add_argument("--after-id", type=int, default=0)
    parser.add_argument("--limit", type=int, default=200)
    parser.add_argument("--expected-source-sha256")
    parser.add_argument("--expected-peer-sha256")
    parser.add_argument("--expected-scope-sha256")
    args = parser.parse_args()
    if not args.paired_snapshots_verified:
        parser.error("verify original authorized snapshot pair before proceeding")
    try:
        report = reconcile(args.source, args.peer, args.peer_kind, args.peer_host,
                           args.after_id, args.limit, args.expected_source_sha256,
                           args.expected_peer_sha256, args.expected_scope_sha256)
    except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError):
        print("Reconciliation refused: invalid, changed or unsupported snapshot/page.", file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=True, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
