"""Keep submitted inputs separate from attempt outputs. No historical inference."""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "005_execution_snapshot"
down_revision = "004_include_rejected"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("benchmarks", sa.Column("sealed_digest", sa.String(64)))
    op.add_column("submissions", sa.Column("execution_snapshot_json", JSONB()))
    op.add_column("submissions", sa.Column("prior_attempts_json", JSONB()))


def downgrade() -> None:
    op.drop_column("submissions", "prior_attempts_json")
    op.drop_column("submissions", "execution_snapshot_json")
    op.drop_column("benchmarks", "sealed_digest")
