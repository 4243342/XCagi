"""Schema bootstrap and versioned migration shared with standalone startup."""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.engine import Connection

from alembic.migration import MigrationContext
from alembic.operations import Operations


def bootstrap_empty_sqlite(connection: Connection, metadata: sa.MetaData) -> bool:
    """Create the current schema only for a genuinely empty SQLite database.

    Historical MODstore migrations before May 2026 intentionally performed
    most DDL only on PostgreSQL.  A fresh local/disaster-recovery SQLite file
    must therefore start from current model metadata before the linear Alembic
    chain adds its audit triggers and revision marker.  Existing databases and
    every non-SQLite deployment remain migration-only.
    """

    if connection.dialect.name != "sqlite":
        return False
    existing = {
        str(name)
        for name in sa.inspect(connection).get_table_names()
        if str(name) != "alembic_version"
    }
    if existing:
        # SQLite inspection starts an implicit SQLAlchemy 2.x transaction.
        # Alembic must own the following migration transaction; otherwise the
        # revision row and DDL are rolled back when this connection closes.
        connection.commit()
        return False
    metadata.create_all(connection)
    # ``create_all`` opens an implicit SQLAlchemy 2.x transaction.  Alembic
    # must begin after it is committed, or SQLite will retain the DDL while
    # rolling back the revision row when the connection closes.
    connection.commit()
    return True


def upgrade_unified_models_20261216(connection: Connection) -> None:
    """Frozen Alembic revision body. Standalone startup never stamps other revisions."""
    schema = sa.inspect(connection)
    operations = Operations(MigrationContext.configure(connection))
    for table, columns in {
        "users": (
            sa.Column("avatar_path", sa.String(512), nullable=False, server_default=""),
            sa.Column("avatar_version", sa.Integer(), nullable=False, server_default="0"),
        ),
        "knowledge_collections": (
            sa.Column("embedding_provider", sa.String(64), server_default=""),
            sa.Column("embedding_source", sa.String(64), server_default=""),
            sa.Column("chunk_config", sa.Text(), server_default=""),
        ),
    }.items():
        if schema.has_table(table):
            existing = {col["name"] for col in schema.get_columns(table)}
            for column in columns:
                if column.name not in existing:
                    operations.add_column(
                        table, column, if_not_exists=connection.dialect.name == "postgresql"
                    )


__all__ = ["bootstrap_empty_sqlite", "upgrade_unified_models_20261216"]
