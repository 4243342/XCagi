"""Complete existing user and knowledge rows before the unified models read them."""

from alembic import op
from modstore_server.db.alembic_bootstrap import upgrade_unified_models_20261216

revision = "20261216_unified_models"
down_revision = "20261207_enterprise_solutions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    upgrade_unified_models_20261216(op.get_bind())


def downgrade() -> None:
    # Some installations already owned these columns before the migration.
    raise RuntimeError("refusing to drop existing avatar and knowledge settings")
