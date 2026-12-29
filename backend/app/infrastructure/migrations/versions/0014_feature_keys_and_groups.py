"""Add immutable optional feature_key to feature_definition."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = "0014_feature_keys_and_groups"
down_revision: str | None = "0013_mini_apps"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("feature_definition", sa.Column("feature_key", sa.String(length=64), nullable=True))
    op.create_index(
        "uq_feature_definition_key",
        "feature_definition",
        ["feature_key"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index("uq_feature_definition_key", table_name="feature_definition")
    with op.batch_alter_table("feature_definition", recreate="always") as batch_op:
        batch_op.drop_column("feature_key")
