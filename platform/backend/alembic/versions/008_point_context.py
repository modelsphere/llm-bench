"""Link native reports and execution diagnostics to their local point IDs."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "008_point_context"
down_revision = "007_run_measurements"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("submission_runs", sa.Column("point_context_json", JSONB(none_as_null=True)))


def downgrade() -> None:
    op.drop_column("submission_runs", "point_context_json")
