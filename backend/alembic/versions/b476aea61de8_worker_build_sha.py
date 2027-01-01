"""Identify the worker release in deployment health probes."""

import sqlalchemy as sa

from alembic import op

revision = "b476aea61de8"
down_revision = "83bee49ecc18"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("worker_heartbeats", sa.Column("build_sha", sa.String(length=64), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("worker_heartbeats") as batch:
        batch.drop_column("build_sha")
