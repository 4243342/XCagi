"""Agent runtime persistence models."""

from __future__ import annotations

from sqlalchemy import (
    Boolean,
    Column,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    UniqueConstraint,
    bindparam,
    event,
    false,
    literal_column,
)
from sqlalchemy.dialects import sqlite
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.schema import CreateIndex

from app.db.db_base import Base


class AgentRunRecord(Base):
    __tablename__ = "agent_runs"
    __table_args__ = (
        Index("ix_agent_runs_user_updated", "user_id", "updated_at"),
        Index("ix_agent_runs_status_updated", "status", "updated_at"),
    )

    run_id: Mapped[str] = mapped_column(String(96), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    intent: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    plan_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    payload_json: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[str] = mapped_column(String(48), nullable=False, index=True)
    updated_at: Mapped[str] = mapped_column(String(48), nullable=False, index=True)


TASK_ID_PATH = "$.metadata.task_context.task_id"
TASK_INDEX = "ix_agent_runs_user_task_v1"
# SQLite keeps integer 0 distinct from every text ID, including "0". Non-strict
# payloads and ambiguous scalars must still pass through the original decoder.
_TASK_KEY = f"""CASE WHEN json_valid(payload_json) THEN
    CASE coalesce(json_type(payload_json, '{TASK_ID_PATH}'), 'null')
        WHEN 'text' THEN json_extract(payload_json, '{TASK_ID_PATH}')
        WHEN 'null' THEN '' ELSE 0 END ELSE 0 END"""
TASK_INDEX_COLUMNS = f"user_id, ({_TASK_KEY})"
RECOVERY_INDEX = "ix_agent_runs_recovery_user_v1"
# A negative result alone may skip recovery discovery. Escaped keys, strategy
# events and possible history/evaluation rows retain the original scoped window.
# SQLite reads the first duplicate member, Python the last. Keep ambiguous
# paths, but ordinary goal contracts with request.history need no observation.
_REPEATED = " OR ".join(
    f"json_type(json_remove(payload_json, '{path}'), '{path}') IS NOT NULL"
    for path in ("$.metadata", "$.metadata.plan_revision", "$.metadata.recovery_learning")
)
_RECOVERY = f"""CASE
    WHEN typeof(payload_json) <> 'text' OR instr(payload_json, char(92)||'u')
         OR instr(payload_json, 'recovery.strategy_') THEN 1
    WHEN (instr(payload_json, '"history"') AND instr(payload_json, '"plan_revision"'))
      OR (instr(payload_json, '"evaluation"') AND instr(payload_json, '"recovery_learning"'))
    THEN CASE WHEN NOT json_valid(payload_json) THEN 1 ELSE
         json_type(payload_json, '$.metadata') IS NOT 'object'
         OR json_type(payload_json, '$.metadata.plan_revision.history') IS NOT NULL
         OR json_type(payload_json, '$.metadata.recovery_learning.evaluation') IS NOT NULL
         OR {_REPEATED} END ELSE 0 END"""
SQLITE_RECOVERY = literal_column(f"({_RECOVERY})")
# Keep this SQLite-only partial index out of shared metadata and autogeneration.
_RECOVERY_INDEX = Index(
    RECOVERY_INDEX,
    Table(AgentRunRecord.__tablename__, MetaData(), Column("user_id")).c.user_id,
    sqlite_where=SQLITE_RECOVERY,
)
# The host schema validator supplies the CREATE INDEX prefix.
RECOVERY_DDL = str(CreateIndex(_RECOVERY_INDEX).compile(dialect=sqlite.dialect())).removeprefix(
    "CREATE INDEX "
)


def sqlite_task_candidates(task_ids: set[str]):
    keys = bindparam("task_keys", [0, *sorted(task_ids)], expanding=True)
    return literal_column(_TASK_KEY).in_(keys)


def install_task_index(connection) -> None:
    if connection.dialect.name == "sqlite":
        from app.db.cron_discovery_index import create_index

        create_index(connection, TASK_INDEX, "agent_runs", TASK_INDEX_COLUMNS)


def install_recovery_index(connection) -> None:
    if connection.dialect.name == "sqlite":
        connection.execute(CreateIndex(_RECOVERY_INDEX, if_not_exists=True))


@event.listens_for(AgentRunRecord.__table__, "after_create")
def _install_run_indexes(table, connection, **kwargs):
    from app.db.cron_discovery_index import install

    install(connection)
    install_task_index(connection)
    install_recovery_index(connection)


class AgentTaskRecord(Base):
    """Stable task identity; AgentRun rows are execution attempts beneath it."""

    __tablename__ = "agent_tasks"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "user_id",
            "task_id",
            name="uq_agent_tasks_tenant_user_task",
        ),
        Index("ix_agent_tasks_user_updated", "user_id", "updated_at"),
        Index("ix_agent_tasks_user_attention", "user_id", "attention_state", "updated_at"),
        Index("ix_agent_tasks_tenant_status", "tenant_id", "status", "updated_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[str] = mapped_column(String(160), nullable=False)
    user_id: Mapped[str] = mapped_column(String(128), nullable=False)
    tenant_id: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    title: Mapped[str] = mapped_column(String(160), nullable=False)
    source: Mapped[str] = mapped_column(String(48), nullable=False, default="agent")
    task_type: Mapped[str] = mapped_column(String(48), nullable=False, default="agent")
    status: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    attention_state: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    active_run_id: Mapped[str | None] = mapped_column(String(96), nullable=True, index=True)
    root_run_id: Mapped[str | None] = mapped_column(String(96), nullable=True)
    conversation_id: Mapped[str | None] = mapped_column(String(160), nullable=True, index=True)
    workspace_id: Mapped[str | None] = mapped_column(String(160), nullable=True)
    workspace_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    workspace_isolation: Mapped[str] = mapped_column(
        String(48), nullable=False, default="business_workspace"
    )
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    run_count: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    archived_at: Mapped[str | None] = mapped_column(String(48), nullable=True)
    metadata_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    created_at: Mapped[str] = mapped_column(String(48), nullable=False, index=True)
    updated_at: Mapped[str] = mapped_column(String(48), nullable=False, index=True)


class AgentTaskCommandRecord(Base):
    """Append-only durable lifecycle intent for a task execution attempt."""

    __tablename__ = "agent_task_commands"
    __table_args__ = (
        Index("ix_agent_task_commands_run_created", "run_id", "created_at"),
        Index("ix_agent_task_commands_task_created", "task_id", "created_at"),
    )

    command_id: Mapped[str] = mapped_column(String(96), primary_key=True)
    task_id: Mapped[str] = mapped_column(String(160), nullable=False)
    run_id: Mapped[str] = mapped_column(String(96), nullable=False)
    action: Mapped[str] = mapped_column(String(24), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="requested")
    requested_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    metadata_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    created_at: Mapped[str] = mapped_column(String(48), nullable=False, index=True)
    applied_at: Mapped[str | None] = mapped_column(String(48), nullable=True)


class AgentTaskExecutionRecord(Base):
    """Durable queue row and renewable execution lease for one AgentRun."""

    __tablename__ = "agent_task_executions"
    __table_args__ = (
        Index(
            "ix_agent_task_executions_queue",
            "state",
            "available_at",
            "priority",
            "created_at",
        ),
        Index(
            "ix_agent_task_executions_owner_lease",
            "lease_owner",
            "lease_expires_at",
        ),
        Index("ix_agent_task_executions_task_updated", "task_id", "updated_at"),
        Index("ix_agent_task_executions_result_notice", "result_notice_pending", "state", "run_id"),
    )

    run_id: Mapped[str] = mapped_column(String(96), primary_key=True)
    task_id: Mapped[str] = mapped_column(String(160), nullable=False)
    user_id: Mapped[str] = mapped_column(String(128), nullable=False)
    tenant_id: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    state: Mapped[str] = mapped_column(String(24), nullable=False, index=True)
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=100)
    available_at: Mapped[str] = mapped_column(String(48), nullable=False, index=True)
    lease_owner: Mapped[str | None] = mapped_column(String(160), nullable=True)
    lease_expires_at: Mapped[str | None] = mapped_column(String(48), nullable=True, index=True)
    heartbeat_at: Mapped[str | None] = mapped_column(String(48), nullable=True)
    execution_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    recovery_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Opted-in new cron occurrences only; an indexed projection, never completion.
    result_notice_pending: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    requested_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    last_error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[str] = mapped_column(String(48), nullable=False)
    updated_at: Mapped[str] = mapped_column(String(48), nullable=False, index=True)
    finished_at: Mapped[str | None] = mapped_column(String(48), nullable=True)
