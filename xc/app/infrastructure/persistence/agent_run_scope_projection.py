"""PostgreSQL identity projections shared by task list reads."""

from __future__ import annotations

import weakref
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Session

_SCOPE_CACHE: weakref.WeakKeyDictionary[Connection, dict[str, list[tuple[str, str, str]]]] = (
    weakref.WeakKeyDictionary()
)

_SCOPE_SQL = """
WITH parsed AS MATERIALIZED (
    SELECT run_id, payload_json,
           CASE WHEN pg_input_is_valid(payload_json, 'jsonb')
                THEN payload_json::jsonb END AS doc
    FROM agent_runs
    WHERE user_id = :uid
)
SELECT run_id,
       doc #>> '{user_id}' AS raw_user,
       doc #>> '{metadata,task_context,task_id}' AS raw_task,
       doc #>> '{metadata,runtime_context,tenant_id}' AS raw_tenant,
       doc #>> '{metadata,runtime_context,_mod_authorization,mod_id}' AS raw_mod,
       CASE WHEN doc IS NULL THEN payload_json END AS payload_json
FROM parsed
"""

_RECENT_REFS_SQL = """
WITH parsed AS MATERIALIZED (
    SELECT run_id, updated_at, payload_json,
           CASE WHEN pg_input_is_valid(payload_json, 'jsonb')
                THEN payload_json::jsonb END AS doc
    FROM agent_runs
    WHERE (:all_users OR user_id = :uid)
)
SELECT run_id,
       doc #>> '{metadata,task_context,task_id}' AS raw_task,
       doc #>> '{metadata,runtime_context,tenant_id}' AS raw_tenant,
       CASE WHEN doc IS NULL THEN payload_json END AS payload_json
FROM parsed
ORDER BY updated_at DESC
"""


def postgres_run_scopes(
    db: Session,
    *,
    user_id: str,
    task_ids: set[str] | None,
    hydrate: Any,
) -> dict[str, list[tuple[str, str, str]]]:
    from app.db.models.agent import AgentRunRecord

    bind = db.get_bind()
    cache = _SCOPE_CACHE.setdefault(bind, {}) if isinstance(bind, Connection) else None
    scopes = cache.get(user_id) if cache is not None else None
    if scopes is None:
        scopes = {}
        rows = db.execute(text(_SCOPE_SQL), {"uid": user_id})
        for row in rows.yield_per(100):
            values = row._mapping
            if values["payload_json"] is not None:
                record = db.get(AgentRunRecord, values["run_id"])
                run = hydrate(record) if record is not None else None
                if run is None:
                    continue
                context = run.metadata.get("task_context")
                task_id = str(context.get("task_id") or "") if isinstance(context, dict) else ""
                runtime = run.metadata.get("runtime_context") or {}
                binding = (
                    (runtime.get("_mod_authorization") or {}) if isinstance(runtime, dict) else {}
                )
                scope = (
                    run.user_id,
                    str(runtime.get("tenant_id") or "") if isinstance(runtime, dict) else "",
                    str(binding.get("mod_id") or ""),
                )
            else:
                task_id = str(values["raw_task"] or "")
                scope = (
                    str(values["raw_user"] or ""),
                    str(values["raw_tenant"] or ""),
                    str(values["raw_mod"] or ""),
                )
            if task_id:
                scopes.setdefault(task_id, []).append(scope)
        if cache is not None:
            cache[user_id] = scopes
    return {
        task_id: list(items)
        for task_id, items in scopes.items()
        if task_ids is None or task_id in task_ids
    }


def postgres_recent_task_refs(
    db: Session,
    *,
    user_id: str | None,
    tenant_id: str | None,
    limit: int,
    hydrate: Any,
) -> list[tuple[str, str, str]]:
    from app.db.models.agent import AgentRunRecord

    rows = db.execute(
        text(_RECENT_REFS_SQL),
        {"uid": str(user_id or ""), "all_users": user_id is None},
    )
    refs: list[tuple[str, str, str]] = []
    matched = 0
    for row in rows.yield_per(100):
        values = row._mapping
        if values["payload_json"] is not None:
            record = db.get(AgentRunRecord, values["run_id"])
            run = hydrate(record) if record is not None else None
            if run is None:
                continue
            context = run.metadata.get("task_context")
            task_id = str(context.get("task_id") or "") if isinstance(context, dict) else ""
            runtime = run.metadata.get("runtime_context")
            runtime = runtime if isinstance(runtime, dict) else {}
            run_tenant = str(runtime.get("tenant_id") or "")
        else:
            task_id = str(values["raw_task"] or "")
            run_tenant = str(values["raw_tenant"] or "")
        if tenant_id is not None and run_tenant != tenant_id:
            continue
        if task_id:
            refs.append((values["run_id"], task_id, run_tenant))
        matched += 1
        if matched >= limit:
            break
    return refs
