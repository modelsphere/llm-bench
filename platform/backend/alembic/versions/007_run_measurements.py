"""Store each module's evidence. Leave historical metrics and seals intact."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "007_run_measurements"
down_revision = "006_metric_catalog"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("submission_runs", sa.Column("measurement_json", JSONB(none_as_null=True)))


def downgrade() -> None:
    op.drop_column("submission_runs", "measurement_json")
