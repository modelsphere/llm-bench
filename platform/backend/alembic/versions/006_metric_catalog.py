"""Preserve the actual catalog at publication. Older seals stay untouched."""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "006_metric_catalog"
down_revision = "005_execution_snapshot"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("benchmarks", sa.Column("metric_catalog_json", JSONB()))


def downgrade() -> None:
    op.drop_column("benchmarks", "metric_catalog_json")
