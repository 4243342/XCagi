"""Complete existing user and knowledge rows before the unified models read them."""

import sqlalchemy as sa

from alembic import op

revision = "20261216_unified_models"
down_revision = "20261207_enterprise_solutions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    for table, columns in (
        (
            "users",
            (
                sa.Column("avatar_path", sa.String(512), nullable=False, server_default=""),
                sa.Column("avatar_version", sa.Integer(), nullable=False, server_default="0"),
            ),
        ),
        (
            "knowledge_collections",
            (
                sa.Column("embedding_provider", sa.String(64), server_default=""),
                sa.Column("embedding_source", sa.String(64), server_default=""),
                sa.Column("chunk_config", sa.Text(), server_default=""),
            ),
        ),
    ):
        if inspector.has_table(table):
            existing = {col["name"] for col in inspector.get_columns(table)}
            for column in columns:
                if column.name not in existing:
                    op.add_column(table, column)


def downgrade() -> None:
    # Some installations already owned these columns before the migration.
    raise RuntimeError("refusing to drop existing avatar and knowledge settings")
