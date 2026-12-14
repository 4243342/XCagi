"""Publish aggregate-only queue observations for a colocated management installation."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import tempfile
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

ROOT = Path("/opt/fhd-full")
DEST = Path("/run/xcagi-operations/fhd.json")


def identity(root: Path) -> tuple[str, str, str]:
    pending = root / ".deploy-identity-pending"
    if os.path.lexists(pending):
        raise ValueError("deployment identity transaction pending")
    sha = (root / ".deploy-git-sha").read_text().strip()
    receipt_bytes = (root / ".deploy-receipt.json").read_bytes()
    receipt = json.loads(receipt_bytes)
    artifact = (root / ".deploy-sha256").read_text().strip()
    if (
        not re.fullmatch("[0-9a-f]{40}", sha)
        or not re.fullmatch("[0-9a-f]{64}", artifact)
        or receipt.get("schema") != "xcagi.deployment/systemd-v1"
        or receipt.get("source_sha") != sha
        or receipt.get("release_artifact_sha256") != artifact
    ):
        raise ValueError("deployment identity unavailable")
    if os.path.lexists(pending):
        raise ValueError("deployment identity transaction pending")
    return sha, artifact, hashlib.sha256(receipt_bytes).hexdigest()


def sample(connection, sidecar: Path) -> dict[str, int]:
    result = dict(
        connection.execute(
            text(
                "SELECT count(*) FILTER (WHERE state='unknown') AS unknown, "
                "count(*) FILTER (WHERE state='blocked') AS blocked "
                "FROM agent_task_executions WHERE state IN ('unknown','blocked')"
            )
        )
        .mappings()
        .one()
    )
    with closing(sqlite3.connect(sidecar.as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
        db.execute("PRAGMA query_only=1")
        db.execute("BEGIN")
        result["pending"], result["failed"] = db.execute(
            "SELECT count(CASE WHEN status='pending' THEN 1 END), "
            "count(CASE WHEN status='failed' THEN 1 END) FROM sync_outbox"
        ).fetchone()
        result["conflicts"] = db.execute(
            "SELECT count(*) FROM sync_inbox WHERE status='conflict'"
        ).fetchone()[0]
    return result


def publish() -> None:
    binding = identity(ROOT)
    url = make_url(os.environ["DATABASE_URL"])
    if url.get_backend_name() != "postgresql":
        raise ValueError("expected the FHD PostgreSQL ledger")
    engine = create_engine(url, connect_args={"connect_timeout": 5}, hide_parameters=True)
    try:
        with engine.connect() as conn:
            conn.exec_driver_sql("SET TRANSACTION READ ONLY")
            conn.exec_driver_sql("SET LOCAL statement_timeout = '5s'")
            counts = sample(conn, ROOT / "data/mod_dbs/xcmax_sync.db")
    finally:
        engine.dispose()
    if identity(ROOT) != binding:
        raise ValueError("release changed during observation")
    payload = {
        "version": 1,
        "source_sha": binding[0],
        "counts": counts,
        "observed_at": datetime.now(UTC).isoformat(),
    }
    with tempfile.NamedTemporaryFile("w", dir=DEST.parent, delete=False) as tmp:
        json.dump(payload, tmp, sort_keys=True)
    os.replace(tmp.name, DEST)


if __name__ == "__main__":
    try:
        publish()
    except Exception as exc:
        # Never log credentials, paths, customer data or query text from driver errors.
        raise SystemExit("aggregate collection unavailable: " + type(exc).__name__) from None
