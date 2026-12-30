"""Add declarative preset schedules metadata and per-schedule entrypoint support."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = "0015_declarative_schedules"
down_revision: str | None = "0014_feature_keys_and_groups"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("feature_version", sa.Column("schedules_schema_json", sa.Text(), nullable=True))
    op.add_column("scheduled_task", sa.Column("preset_key", sa.String(length=64), nullable=True))
    op.add_column("scheduled_task", sa.Column("entrypoint", sa.String(length=80), nullable=True))
    op.add_column(
        "scheduled_task",
        sa.Column("auto_enable_on_config", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.create_index(
        "uq_scheduled_task_feature_preset",
        "scheduled_task",
        ["customer_feature_id", "preset_key"],
        unique=True,
        sqlite_where=sa.text("preset_key IS NOT NULL"),
    )
    op.add_column("run", sa.Column("entrypoint_override", sa.String(length=80), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("run", recreate="always") as batch_op:
        batch_op.drop_column("entrypoint_override")
    op.drop_index("uq_scheduled_task_feature_preset", table_name="scheduled_task")
    with op.batch_alter_table("scheduled_task", recreate="always") as batch_op:
        batch_op.drop_column("auto_enable_on_config")
        batch_op.drop_column("entrypoint")
        batch_op.drop_column("preset_key")
    with op.batch_alter_table("feature_version", recreate="always") as batch_op:
        batch_op.drop_column("schedules_schema_json")
