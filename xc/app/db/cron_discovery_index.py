"""A derived SQL index for the active employee-cron occurrence's job name."""

from __future__ import annotations

from sqlalchemy import bindparam, func, literal_column, null, select, text

INDEX = "ix_agent_runs_cron_job_v1"
FUNCTION = "xcagi_cron_job_v1"
PATH = "$.metadata.cron_occurrence.job_id"

# The Python decoder keeps the last duplicate object member, SQLite's scalar
# JSON path chooses the first. If removing a member exposes another one, the
# ordinary discovery decoder must resolve this record. Escaped keys also fall back.
_UNIQUE_PATH = " AND ".join(
    f"json_type(json_remove(payload_json, '{path}'), '{path}') IS NULL"
    for path in ("$.metadata", "$.metadata.cron_occurrence", PATH)
)
_SQLITE_KEY = f"""CASE
    WHEN NOT json_valid(payload_json) OR instr(payload_json, char(92)||'u') > 0 THEN NULL
    WHEN json_type(payload_json) <> 'object' THEN NULL
    WHEN instr(payload_json, '"cron_occurrence"') = 0 THEN ''
    WHEN json_type(payload_json, '{PATH}') = 'text'
         AND length(json_extract(payload_json, '{PATH}')) <= 256 AND {_UNIQUE_PATH}
    THEN '=' || json_extract(payload_json, '{PATH}') END"""

_POSTGRES_FUNCTION = f"""
CREATE OR REPLACE FUNCTION {FUNCTION}(payload text) RETURNS text
LANGUAGE plpgsql IMMUTABLE STRICT SET search_path = pg_catalog AS $$
DECLARE document json; meta json; occurrence json; job json; value text;
BEGIN
    document := payload::json;
    IF json_typeof(document) <> 'object' THEN RETURN NULL; END IF;
    meta := document -> 'metadata';
    IF meta IS NULL THEN RETURN ''; END IF;
    IF json_typeof(meta) <> 'object' THEN RETURN NULL; END IF;
    occurrence := meta -> 'cron_occurrence';
    IF occurrence IS NULL THEN RETURN ''; END IF;
    job := occurrence -> 'job_id';
    IF json_typeof(job) = 'string' THEN
        value := job #>> '{{}}';
        IF length(value) <= 256 THEN RETURN '=' || value; END IF;
    END IF;
    RETURN NULL;
-- PostgreSQL's JSON parser can also raise 54001 for deeply nested input.
-- This index is only a projection; let the existing ambiguous-row decoder decide.
EXCEPTION WHEN data_exception OR statement_too_complex THEN RETURN NULL;
END $$"""


def _key(dialect):
    return _SQLITE_KEY if dialect == "sqlite" else f"{FUNCTION}(payload_json)"


def installed(connection):
    dialect = connection.dialect.name
    if dialect == "sqlite":
        sql = "SELECT 1 FROM sqlite_master WHERE type='index' AND tbl_name='agent_runs' AND name=:name"
    elif dialect == "postgresql":
        sql = """SELECT 1 FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid
                 WHERE i.indrelid=to_regclass('agent_runs') AND i.indisvalid AND c.relname=:name"""
    else:
        return False
    return connection.scalar(text(sql), {"name": INDEX}) == 1


def create_index(connection, name, table, columns, *, online=False):
    # A cancelled PostgreSQL online build can leave an invalid index behind.
    # Only remove an invalid index belonging to this exact managed table.
    mode = " CONCURRENTLY" if online else ""
    if online:
        invalid = connection.scalar(text("""
            SELECT NOT indisvalid FROM pg_index
            WHERE indrelid=to_regclass(:table) AND indexrelid=to_regclass(:name)
        """), {"table": table, "name": name})
        if invalid:
            connection.exec_driver_sql(f"DROP INDEX CONCURRENTLY {name}")
    connection.exec_driver_sql(f"CREATE INDEX{mode} IF NOT EXISTS {name} ON {table} ({columns})")


def install(connection, *, online=False):
    dialect = connection.dialect.name
    if dialect not in {"sqlite", "postgresql"} or installed(connection):
        return
    if dialect == "postgresql":
        connection.exec_driver_sql(_POSTGRES_FUNCTION)
    create_index(connection, INDEX, "agent_runs", f"({_key(dialect)}), run_id", online=online)


def uninstall(connection):
    if connection.dialect.name in {"sqlite", "postgresql"}:
        connection.exec_driver_sql(f"DROP INDEX IF EXISTS {INDEX}")
    if connection.dialect.name == "postgresql":
        connection.exec_driver_sql(f"DROP FUNCTION IF EXISTS {FUNCTION}(text)")


def indexed_due_candidates(db, job_ids):
    """Return candidate row IDs; an unprovisioned database keeps its original path."""
    connection = db.connection()
    if (len(job_ids) > 400 or any(not isinstance(job, str) for job in job_ids)
            or not installed(connection)):
        return None
    from app.db.models.agent import AgentRunRecord, AgentTaskRecord

    runs, tasks = AgentRunRecord.__table__.c, AgentTaskRecord.__table__
    # SQLite must use the same fixed expression as the index definition.
    key = (literal_column(_SQLITE_KEY) if connection.dialect.name == "sqlite"
           else func.xcagi_cron_job_v1(runs.payload_json))
    matched = select(runs.run_id, key.label("job")).where(key.in_(bindparam("wanted", expanding=True)))
    ambiguous = select(runs.run_id, null().label("job")).where(key.is_(None))
    found = matched.union_all(ambiguous).cte("found").prefix_with("MATERIALIZED")
    statement = (
        select(tasks.c.id, found.c.job)
        .select_from(found.join(tasks, tasks.c.active_run_id == found.c.run_id))
        .where(tasks.c.source == bindparam("source"))
    )
    rows = db.execute(statement, {"wanted": ["=" + job for job in job_ids], "source": "employee_cron"})
    return ((row_id, job[1:] if job is not None else None) for row_id, job in rows)
