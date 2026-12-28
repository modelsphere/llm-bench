"""Opt in per definition. Existing benchmarks retain their original scoring rules."""

import sqlalchemy as sa
from alembic import op

revision = "009_measurement_only"
down_revision = "008_point_context"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "benchmarks",
        sa.Column("measurement_only", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    # Downgrading an active definition would restore default scoring on its next submission.
    op.execute(
        "DO $$ BEGIN IF EXISTS (SELECT 1 FROM benchmarks WHERE measurement_only) THEN "
        "RAISE EXCEPTION 'Cannot discard measurement-only definitions'; END IF; END $$"
    )
    op.drop_column("benchmarks", "measurement_only")
