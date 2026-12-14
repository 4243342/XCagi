"""Record verified conversation ownership without classifying historical rows."""

import sqlalchemy as sa

from alembic import op

revision = "2026_12_12_conversation_scope"
down_revision = "2026_12_12_local_file_mtime"
branch_labels = None
depends_on = None

TABLE = "ai_conversation_sessions"
INDEX = "uq_conversation_scope_session"
COLUMNS = ("scope_tenant_id", "scope_mod_id", "public_session_id")


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table(TABLE):
        return
    existing = {col["name"] for col in inspector.get_columns(TABLE)}
    for name in COLUMNS:
        if name not in existing:
            op.add_column(TABLE, sa.Column(name, sa.String(), nullable=True))
    if not any(idx["name"] == INDEX for idx in inspector.get_indexes(TABLE)):
        op.create_index(INDEX, TABLE, list(COLUMNS), unique=True)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table(TABLE):
        return
    existing = {col["name"] for col in inspector.get_columns(TABLE)}
    columns = [sa.column(name) for name in COLUMNS if name in existing]
    if not columns:
        return
    table = sa.table(TABLE, *columns)
    has_scope = sa.select(1).select_from(table).where(sa.or_(*(c.is_not(None) for c in columns)))
    if bind.scalar(has_scope.limit(1)):
        raise RuntimeError("Cannot discard recorded conversation scope")
    if any(idx["name"] == INDEX for idx in inspector.get_indexes(TABLE)):
        op.drop_index(INDEX, table_name=TABLE)
    for col in columns:
        op.drop_column(TABLE, col.name)
