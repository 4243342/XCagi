"""Synthetic SQLite regression tests for #1662; never use production data."""

import hashlib
import json
import sqlite3
import tempfile
import unittest
import uuid
from pathlib import Path

from sync_recovery_audit import canonical, digest, reconcile


class SyncRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.source = root / "source.db"
        self.peer = root / "peer.db"
        self.namespace = uuid.uuid4()
        with sqlite3.connect(self.source) as db:
            db.executescript("""
                CREATE TABLE sync_meta(key TEXT PRIMARY KEY, value TEXT);
                CREATE TABLE sync_changes(id INTEGER PRIMARY KEY, entity_type TEXT,
                    entity_id TEXT, operation TEXT, payload_json TEXT, origin_node TEXT);
                CREATE TABLE sync_outbox(id INTEGER PRIMARY KEY, change_id INTEGER,
                    entity_type TEXT, entity_id TEXT, operation TEXT, payload_json TEXT,
                    remote_host TEXT, status TEXT);
                CREATE TABLE sync_inbox(status TEXT);
            """)
            db.execute("INSERT INTO sync_meta VALUES (?,?)",
                       ("outbox_delivery_namespace_v1", str(self.namespace)))
        with sqlite3.connect(self.peer) as db:
            for prefix in ("sync", "xcmax"):
                db.executescript(f"""
                    CREATE TABLE {prefix}_inbox(id INTEGER PRIMARY KEY, entity_type TEXT,
                        entity_id TEXT, operation TEXT, payload_json TEXT,
                        origin_node TEXT, status TEXT);
                    CREATE TABLE {prefix}_push_receipts(origin_node TEXT, delivery_id TEXT,
                        fingerprint TEXT, inbox_id INTEGER);
                """)

    def source_row(self, row_id, raw='{"secret":"private-value"}', host="", status="failed"):
        with sqlite3.connect(self.source) as db:
            values = (row_id, "config", "private-entity", "update", raw)
            db.execute("INSERT INTO sync_changes VALUES (?,?,?,?,?,?)", (*values, "node-a"))
            db.execute("INSERT INTO sync_outbox "
                       "(id,change_id,entity_type,entity_id,operation,payload_json,remote_host,status) "
                       "VALUES (?,?,?,?,?,?,?,?)",
                       (row_id, *values, host, status))

    def receipt(self, row_id, prefix="sync", status="applied",
                fingerprint=None, inbox_raw='{"secret":"private-value"}', inbox=True):
        delivery_id = str(uuid.uuid5(self.namespace, str(row_id)))
        message = {"entity_type": "config", "entity_id": "private-entity",
                   "operation": "update", "payload": {"secret": "private-value"},
                   "origin_node": "node-a", "delivery_id": delivery_id}
        fingerprint = fingerprint or hashlib.sha256(canonical(message)).hexdigest()
        with sqlite3.connect(self.peer) as db:
            if inbox:
                db.execute(f"INSERT INTO {prefix}_inbox VALUES (?,?,?,?,?,?,?)",
                           (row_id, "config", "private-entity", "update",
                            inbox_raw, "node-a", status))
            db.execute(f"INSERT INTO {prefix}_push_receipts VALUES (?,?,?,?)",
                       ("node-a", delivery_id, fingerprint, row_id))

    def audit(self, kind="host", **kwargs):
        return reconcile(self.source, self.peer, kind, "", **kwargs)

    def test_verified_applied_pending_conflict_skipped_both_schemas(self):
        for row_id, state in enumerate(("applied", "pending", "conflict", "skipped"), 1):
            self.source_row(row_id)
            for prefix in ("sync", "xcmax"):
                self.receipt(row_id, prefix, state)
        before = (digest(self.source), digest(self.peer))
        for kind in ("host", "modstore"):
            report = self.audit(kind)
            self.assertEqual(len(report["rows"]), 4)
            self.assertEqual({r["evidence"] for r in report["rows"]},
                             {"receipt_verified_" + s for s in
                              ("applied", "pending", "conflict", "skipped")})
            self.assertFalse(report["business_verified"])
            self.assertEqual(report["production_mutations"], 0)
            self.assertNotIn("private-value", json.dumps(report))
            self.assertNotIn("private-entity", json.dumps(report))
        self.assertEqual(before, (digest(self.source), digest(self.peer)))

    def test_absence_is_not_permission_to_replay(self):
        self.source_row(1)
        self.assertEqual(self.audit()["rows"][0]["evidence"], "receipt_absent_unknown")
        with sqlite3.connect(self.source) as db:
            db.execute("DELETE FROM sync_meta")
        self.assertEqual(self.audit()["rows"][0]["evidence"], "legacy_identity_unknown")

    def test_mismatch_missing_duplicate_receipts(self):
        for i in range(1, 5):
            self.source_row(i)
        self.receipt(1, fingerprint="wrong")
        self.receipt(2, inbox=False)
        self.receipt(3, inbox_raw='{"wrong":true}')
        self.receipt(4)
        with sqlite3.connect(self.peer) as db:
            db.execute("INSERT INTO sync_push_receipts SELECT * FROM sync_push_receipts WHERE inbox_id=4")
        self.assertEqual([r["evidence"] for r in self.audit()["rows"]], [
            "receipt_identity_conflict", "receipt_inbox_missing_or_duplicate",
            "receipt_inbox_mismatch", "receipt_identity_conflict"])

    def test_invalid_original_never_matches(self):
        for i, raw in enumerate(('{"a":1,"a":2}', 'null', '{"a":NaN}', '{'), 1):
            self.source_row(i, raw)
        self.assertEqual(self.audit()["page_counts"], {"invalid_original_or_inbox_payload": 4})

    def test_payload_bytes_require_original_utf8_contract(self):
        raw = '{"secret":"private-value"}'
        for row_id, (table, encoding) in enumerate(
            ((table, encoding) for table in ("sync_changes", "sync_outbox", "sync_inbox")
             for encoding in ("utf-8-sig", "utf-16", "utf-32")), 1
        ):
            self.source_row(row_id)
            self.receipt(row_id)
            path = self.peer if table == "sync_inbox" else self.source
            with sqlite3.connect(path) as db:
                db.execute(f"UPDATE {table} SET payload_json=? WHERE id=?",
                           (raw.encode(encoding), row_id))
        self.source_row(10, raw.encode("utf-8"))
        self.receipt(10, inbox_raw=raw.encode("utf-8"))
        report = self.audit()
        self.assertEqual(report["page_counts"], {
            "invalid_original_or_inbox_payload": 9, "receipt_verified_applied": 1})

    def test_scope_pagination_and_snapshot_change(self):
        for i in range(1, 4):
            self.source_row(i)
        self.source_row(4, host="other")
        first = self.audit(limit=2)
        self.assertTrue(first["has_more"])
        self.assertEqual(first["other_destination_rows"], 1)
        resume = {
            "after_id": first["next_after_id"],
            "expected_source": first["source_sha256"],
            "expected_peer": first["peer_sha256"],
            "expected_scope": first["scope_sha256"],
        }
        self.assertEqual([r["outbox_id"] for r in self.audit(**resume)["rows"]], [3])
        with self.assertRaises(ValueError):
            self.audit("modstore", **resume)
        with self.assertRaises(ValueError):
            self.audit(after_id=2)
        self.source_row(5)
        with self.assertRaises(ValueError):
            self.audit(**resume)

    def test_sparse_pages_preserve_ids_across_destinations(self):
        for row_id in (1, 4, 7, 10, 15, 20):
            self.source_row(row_id, host="other" if row_id == 7 else "")
        page = self.audit(limit=2)
        ids = []
        for more in (True, True, False):
            self.assertEqual(page["has_more"], more)
            self.assertEqual(page["other_destination_rows"], 1)
            self.assertEqual(page["source_status_totals"], {"failed": 5})
            ids.extend(item["outbox_id"] for item in page["rows"])
            if more:
                page = self.audit(
                    limit=2, after_id=page["next_after_id"],
                    expected_source=page["source_sha256"],
                    expected_peer=page["peer_sha256"],
                    expected_scope=page["scope_sha256"],
                )
        self.assertEqual(ids, [1, 4, 10, 15, 20])

    def test_refuse_rows_outside_pagination_domain(self):
        self.source_row(1)
        for bad_id in (0, -1):
            with self.subTest(bad_id=bad_id):
                with sqlite3.connect(self.source) as db:
                    db.execute("UPDATE sync_outbox SET id=?", (bad_id,))
                with self.assertRaises(ValueError):
                    self.audit()

    def test_refuse_unaccounted_destination(self):
        self.source_row(1)
        with self.assertRaises(ValueError):
            reconcile(self.source, self.peer, "host", None)
        self.source_row(2, host=b"blob")
        with self.assertRaises(ValueError):
            self.audit()
        with sqlite3.connect(self.source) as db:
            db.execute("UPDATE sync_outbox SET remote_host=NULL WHERE id=2")
        with self.assertRaises(ValueError):
            self.audit()

    def test_refuse_ambiguous_source_keys(self):
        self.source_row(1)
        for table in ("sync_changes", "sync_outbox"):
            with self.subTest(table=table):
                with sqlite3.connect(self.source) as db:
                    db.execute(f"ALTER TABLE {table} RENAME TO saved")
                    db.execute(f"CREATE TABLE {table} AS SELECT * FROM saved UNION ALL SELECT * FROM saved")
                try:
                    with self.assertRaises(ValueError):
                        self.audit(limit=1)
                finally:
                    with sqlite3.connect(self.source) as db:
                        db.execute(f"DROP TABLE {table}")
                        db.execute(f"ALTER TABLE saved RENAME TO {table}")

    def test_receipt_keys_must_match_even_if_sqlite_ignores_case_or_spaces(self):
        for row_id in range(1, 5):
            self.source_row(row_id)
        for prefix, kind in (("sync", "host"), ("xcmax", "modstore")):
            with self.subTest(kind=kind):
                table = f"{prefix}_push_receipts"
                with sqlite3.connect(self.peer) as db:
                    db.execute(f"DROP TABLE {table}")
                    db.execute(f"CREATE TABLE {table}(origin_node TEXT COLLATE NOCASE, "
                               "delivery_id TEXT COLLATE RTRIM, fingerprint TEXT, inbox_id INTEGER)")
                for row_id in range(1, 5):
                    self.receipt(row_id, prefix)
                with sqlite3.connect(self.peer) as db:
                    db.execute(f"UPDATE {table} SET origin_node='NODE-A' WHERE inbox_id=1")
                    db.execute(f"UPDATE {table} SET delivery_id=delivery_id || ' ' WHERE inbox_id=2")
                    db.execute(f"INSERT INTO {table} SELECT 'NODE-A',delivery_id,fingerprint,inbox_id "
                               f"FROM {table} WHERE inbox_id=3")
                before = digest(self.source), digest(self.peer)
                page = self.audit(kind)
                self.assertEqual([row["evidence"] for row in page["rows"]], [
                    "receipt_identity_conflict", "receipt_identity_conflict",
                    "receipt_identity_conflict", "receipt_verified_applied",
                ])
                self.assertEqual(before, (digest(self.source), digest(self.peer)))
                self.assertEqual(page["production_mutations"], 0)
                self.assertFalse(page["business_verified"])

    def test_non_text_origin_does_not_interrupt_the_page(self):
        self.source_row(1)
        self.source_row(2)
        self.receipt(2)
        with sqlite3.connect(self.source) as db:
            db.execute("UPDATE sync_changes SET origin_node=? WHERE id=1", (b"node-a",))
        self.assertEqual([r["evidence"] for r in self.audit()["rows"]],
                         ["source_origin_ambiguous", "receipt_verified_applied"])

    def test_outbox_status_case_is_checked_beyond_first_page(self):
        with sqlite3.connect(self.source) as db:
            db.execute("ALTER TABLE sync_outbox DROP COLUMN status")
            db.execute("ALTER TABLE sync_outbox ADD COLUMN status TEXT COLLATE NOCASE")
        self.source_row(1, status="failed")
        self.source_row(2, status="FAILED")
        before = digest(self.source)
        with self.assertRaisesRegex(ValueError, "unknown source outbox status"):
            self.audit(limit=1)
        self.assertEqual(digest(self.source), before)

    def test_inbox_status_case_is_checked_on_nocase_columns(self):
        with sqlite3.connect(self.source) as db:
            db.execute("DROP TABLE sync_inbox")
            db.execute("CREATE TABLE sync_inbox(status TEXT COLLATE NOCASE)")
            db.execute("INSERT INTO sync_inbox VALUES ('pending'), ('PENDING')")
        before = digest(self.source)
        with self.assertRaisesRegex(ValueError, "unknown source inbox status"):
            self.audit()
        self.assertEqual(digest(self.source), before)

    def test_exact_destination_even_with_nocase_column(self):
        with sqlite3.connect(self.source) as db:
            db.execute("ALTER TABLE sync_outbox DROP COLUMN remote_host")
            db.execute("ALTER TABLE sync_outbox ADD COLUMN remote_host TEXT COLLATE NOCASE")
        self.source_row(1, host="A")
        self.source_row(2, host="a")
        report = reconcile(self.source, self.peer, "host", "A")
        self.assertEqual([item["outbox_id"] for item in report["rows"]], [1])
        self.assertEqual(report["source_status_totals"], {"failed": 1})
        self.assertEqual(report["other_destination_rows"], 1)

    def test_exact_peer_receipt_identity_even_with_collated_columns(self):
        # Fixed so the upper-case delivery variant always changes the UUID.
        self.namespace = uuid.NAMESPACE_DNS
        with sqlite3.connect(self.source) as db:
            db.execute("UPDATE sync_meta SET value=? WHERE key='outbox_delivery_namespace_v1'",
                       (str(self.namespace),))
        self.source_row(1)
        for collation, origin_transform, delivery_transform in (
            ("NOCASE", str.upper, lambda value: value),
            ("NOCASE", lambda value: value, str.upper),
            ("RTRIM", lambda value: value + " ", lambda value: value),
            ("RTRIM", lambda value: value, lambda value: value + " "),
        ):
            with self.subTest(collation=collation, origin=origin_transform("node-a")):
                for prefix, kind in (("sync", "host"), ("xcmax", "modstore")):
                    with sqlite3.connect(self.peer) as db:
                        db.execute(f"DELETE FROM {prefix}_inbox")
                        db.execute(f"DROP TABLE {prefix}_push_receipts")
                        db.execute(f"CREATE TABLE {prefix}_push_receipts("
                                   f"origin_node TEXT COLLATE {collation}, "
                                   f"delivery_id TEXT COLLATE {collation}, "
                                   "fingerprint TEXT, inbox_id INTEGER)")
                    self.assertEqual(self.audit(kind)["rows"][0]["evidence"],
                                     "receipt_absent_unknown")
                    self.receipt(1, prefix=prefix)
                    self.assertEqual(self.audit(kind)["rows"][0]["evidence"],
                                     "receipt_verified_applied")
                    with sqlite3.connect(self.peer) as db:
                        db.execute(f"UPDATE {prefix}_push_receipts SET origin_node=?, delivery_id=?",
                                   (origin_transform("node-a"), delivery_transform(
                                       str(uuid.uuid5(self.namespace, "1")))))
                    before = (digest(self.source), digest(self.peer))
                    self.assertEqual(self.audit(kind)["rows"][0]["evidence"],
                                     "receipt_identity_conflict")
                    self.assertEqual(before, (digest(self.source), digest(self.peer)))

    def test_exact_namespace_key_even_with_collated_columns(self):
        self.source_row(1)
        self.receipt(1)
        for collation, alias in (
            ("NOCASE", "OUTBOX_DELIVERY_NAMESPACE_V1"),
            ("RTRIM", "outbox_delivery_namespace_v1 "),
        ):
            with self.subTest(collation=collation):
                with sqlite3.connect(self.source) as db:
                    db.execute("DROP TABLE sync_meta")
                    db.execute(f"CREATE TABLE sync_meta(key TEXT COLLATE {collation}, value TEXT)")
                    db.execute("INSERT INTO sync_meta VALUES (?,?)",
                               (alias, str(self.namespace)))
                before = (digest(self.source), digest(self.peer))
                self.assertEqual(self.audit()["rows"][0]["evidence"], "legacy_identity_unknown")
                self.assertEqual(before, (digest(self.source), digest(self.peer)))
                with sqlite3.connect(self.source) as db:
                    db.execute("UPDATE sync_meta SET key='outbox_delivery_namespace_v1'")
                self.assertEqual(self.audit()["rows"][0]["evidence"], "receipt_verified_applied")

    def test_refuse_wal_sidecar_and_same_file(self):
        with self.assertRaises(ValueError):
            reconcile(self.source, self.source, "host", "")
        Path(str(self.peer) + "-wal").touch()
        with self.assertRaises(ValueError):
            self.audit()

    def test_missing_receipt_table(self):
        self.source_row(1)
        with sqlite3.connect(self.peer) as db:
            db.execute("DROP TABLE sync_push_receipts")
        self.assertEqual(self.audit()["rows"][0]["evidence"], "peer_ledger_unavailable")


if __name__ == "__main__":
    unittest.main()
