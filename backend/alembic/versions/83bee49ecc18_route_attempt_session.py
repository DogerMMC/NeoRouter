"""Track session ownership on route attempts."""

import sqlalchemy as sa

from alembic import op

revision = "83bee49ecc18"
down_revision = "3d143cad359d"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("route_attempts") as batch:
        batch.add_column(sa.Column("session_id", sa.String(length=40), nullable=True))
        batch.create_index("ix_route_attempts_session_id", ["session_id"])


def downgrade() -> None:
    with op.batch_alter_table("route_attempts") as batch:
        batch.drop_index("ix_route_attempts_session_id")
        batch.drop_column("session_id")
