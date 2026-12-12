"""Keep local file modification times in nanoseconds on PostgreSQL."""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "2026_12_12_local_file_mtime"
down_revision = "2026_12_12_cron_result_notice"
branch_labels = None
depends_on = None

TABLE = "local_file_documents"


def _change_type(*, widen: bool) -> None:
    bind = op.get_bind()
    # SQLite INTEGER already stores signed 64-bit values.
    if bind.dialect.name != "postgresql" or not sa.inspect(bind).has_table(TABLE):
        return
    column = next(c for c in sa.inspect(bind).get_columns(TABLE) if c["name"] == "mtime_ns")
    if isinstance(column["type"], sa.BigInteger) == widen:
        return
    # PostgreSQL checks range on narrowing and aborts rather than truncating
    # timestamps that cannot be represented by the previous schema.
    op.alter_column(
        TABLE,
        "mtime_ns",
        existing_type=column["type"],
        type_=sa.BigInteger() if widen else sa.Integer(),
    )


def upgrade() -> None:
    _change_type(widen=True)


def downgrade() -> None:
    _change_type(widen=False)
