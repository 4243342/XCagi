"""XCMAX 同步应用层门面。"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any


def push_outbox(*, remote_host: str, remote_port: int) -> Any:
    from app.domain.shared_services.xcmax_sync_service import push_outbox as _push

    return _push(remote_host=remote_host, remote_port=remote_port)


def outbox_change_was_sent(change_id: int) -> bool:
    from app.db.xcmax_sync import SyncDb

    return SyncDb().outbox_change_was_sent(change_id)


def record_change(
    entity_type: str,
    entity_id: str,
    operation: str,
    payload: dict[str, Any],
    *,
    actor: str = "system",
    version: int = 1,
) -> int:
    from app.domain.shared_services.xcmax_sync_service import record_change as _record

    return _record(
        entity_type,
        entity_id,
        operation,
        payload,
        actor=actor,
        version=version,
    )


def apply_inbox(limit: int = 200, **kwargs: Any) -> Any:
    from app.domain.shared_services.xcmax_sync_service import apply_inbox as _apply

    return _apply(limit=limit, **kwargs)


def pull_from_remote(*, remote_host: str, remote_port: int, **kwargs: Any) -> Any:
    from app.db.xcmax_sync import SyncDb
    from app.domain.shared_services.xcmax_sync_service import pull_from_remote as _pull

    result = _pull(remote_host=remote_host, remote_port=remote_port, **kwargs)
    # A confirmed empty page proves contact, but must never advance the business cursor.
    SyncDb.write_meta("peer_pull", {
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "ok": "error" not in result,
        "host": remote_host,
        "port": remote_port,
    })
    return result


def read_sync_meta(key: str) -> dict[str, Any]:
    from app.domain.shared_services.xcmax_sync_service import _read_sync_meta

    return _read_sync_meta(key)
