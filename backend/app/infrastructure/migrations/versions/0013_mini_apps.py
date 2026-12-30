"""Add mini-app metadata columns and per-user app grants."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = "0013_mini_apps"
down_revision: str | None = "0012_feature_deletion"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("feature_version", sa.Column("app_schema_json", sa.Text(), nullable=True))
    op.add_column("feature_version", sa.Column("storage_schema_json", sa.Text(), nullable=True))
    op.create_table(
        "user_feature_app_grant",
        sa.Column("user_id", sa.String(length=32), nullable=False),
        sa.Column("feature_definition_id", sa.String(length=32), nullable=False),
        sa.Column("created_by", sa.String(length=32), nullable=True),
        sa.Column("created_at", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["feature_definition_id"], ["feature_definition.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["created_by"], ["user.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("user_id", "feature_definition_id"),
    )
    op.create_index(
        "ix_user_feature_app_grant_definition",
        "user_feature_app_grant",
        ["feature_definition_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_user_feature_app_grant_definition", table_name="user_feature_app_grant")
    op.drop_table("user_feature_app_grant")
    with op.batch_alter_table("feature_version", recreate="always") as batch_op:
        batch_op.drop_column("storage_schema_json")
        batch_op.drop_column("app_schema_json")
