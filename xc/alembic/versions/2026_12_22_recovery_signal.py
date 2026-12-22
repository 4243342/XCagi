"""Limit recovery discovery to users with possible evidence in SQLite."""

import sqlalchemy as sa

from alembic import op
from app.db.models.agent import RECOVERY_INDEX, install_recovery_index

revision = "2026_12_22_recovery_signal"
down_revision = "2026_12_22_agent_task_lookup"


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name == "sqlite" and sa.inspect(bind).has_table("agent_runs"):
        install_recovery_index(bind)


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        bind.exec_driver_sql(f"DROP INDEX IF EXISTS {RECOVERY_INDEX}")
