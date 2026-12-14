"""Allow each member to own their built-in chats, retaining ordinary ownership."""

import sqlalchemy as sa

from alembic import op

revision = "2026_12_12_pinned_scope"
down_revision = "2026_12_12_conversation_scope"
branch_labels = None
depends_on = None

TABLE = "ai_conversation_sessions"
ORIGINAL = "uq_conversation_scope_session"
MEMBER = "uq_conversation_member_session"
ORDINARY = "uq_conversation_ordinary_session"
KEY = ["scope_tenant_id", "scope_mod_id", "public_session_id"]
# Freeze this revision independently of future changes to the application list.
PINNED = (
    "pinned:cs",
    "pinned:assistant",
    "pinned:codex",
    "pinned:cursor",
    "pinned:claude",
    "pinned:trae",
)


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table(TABLE):
        return
    indexes = {idx["name"] for idx in inspector.get_indexes(TABLE)}
    if MEMBER not in indexes:
        op.create_index(MEMBER, TABLE, [*KEY, "user_id"], unique=True)
    if ORDINARY not in indexes:
        ordinary = sa.column("public_session_id").not_in(PINNED)
        op.create_index(
            ORDINARY, TABLE, KEY, unique=True, sqlite_where=ordinary, postgresql_where=ordinary
        )
    if ORIGINAL in indexes:
        op.drop_index(ORIGINAL, table_name=TABLE)


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table(TABLE):
        return
    indexes = {idx["name"] for idx in inspector.get_indexes(TABLE)}
    # Restore the original uniqueness constraint first. If two members already
    # use the same shortcut this must fail before dropping either current index.
    if ORIGINAL not in indexes:
        op.create_index(ORIGINAL, TABLE, KEY, unique=True)
    for name in (ORDINARY, MEMBER):
        if name in indexes:
            op.drop_index(name, table_name=TABLE)
