"""add silo_episode_id to episodes

Revision ID: a7c3e1f9b264
Revises: d6f1c4a8b253
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a7c3e1f9b264"
down_revision: str | None = "d6f1c4a8b253"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if "silo_episode_id" not in {c["name"] for c in inspector.get_columns("episodes")}:
        with op.batch_alter_table("episodes") as batch_op:
            batch_op.add_column(
                sa.Column("silo_episode_id", sa.String(length=100), nullable=True)
            )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if "silo_episode_id" in {c["name"] for c in inspector.get_columns("episodes")}:
        with op.batch_alter_table("episodes") as batch_op:
            batch_op.drop_column("silo_episode_id")
