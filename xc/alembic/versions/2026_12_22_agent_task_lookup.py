"""Index SQLite task identity on existing run ledgers."""

import sqlalchemy as sa

from alembic import op
from app.db.models.agent import TASK_INDEX, install_task_index

revision = "2026_12_22_agent_task_lookup"
down_revision = "2026_12_21_cron_index_depth"


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name == "sqlite" and sa.inspect(bind).has_table("agent_runs"):
        install_task_index(bind)


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        bind.exec_driver_sql(f"DROP INDEX IF EXISTS {TASK_INDEX}")
