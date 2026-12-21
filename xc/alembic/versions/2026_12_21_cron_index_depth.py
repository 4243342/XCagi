"""Keep the derived cron index from rejecting deep historical run payloads."""

import sqlalchemy as sa

from alembic import op
from app.db.cron_discovery_index import INDEX, _POSTGRES_FUNCTION, install, installed

revision = "2026_12_21_cron_index_depth"
down_revision = "2026_12_12_pinned_scope"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql" or not sa.inspect(bind).has_table("agent_runs"):
        return
    # Replace the function and rebuild its dependent expression index in one
    # transaction; do not rewrite the run ledger or let writes interleave.
    # This intentionally requires a maintenance window on a large live table.
    bind.exec_driver_sql("LOCK TABLE agent_runs IN SHARE MODE")
    if installed(bind):
        bind.exec_driver_sql(_POSTGRES_FUNCTION)
        bind.exec_driver_sql(f"REINDEX INDEX {INDEX}")
    else:
        install(bind)
    if not installed(bind):
        raise RuntimeError("Canonical cron discovery index is not valid after repair")


def downgrade() -> None:
    # No schema or key format changed. Older application versions consume the
    # same NULL fallback; restoring the throwing parser could reject existing
    # payloads on subsequent writes. Retain the backward-compatible repair.
    pass
