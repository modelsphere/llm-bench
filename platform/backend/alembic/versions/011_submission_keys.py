"""Scope benchmark submission retries to the authenticated caller."""

import sqlalchemy as sa
from alembic import op

revision = "011_submission_keys"
down_revision = "010_history_v1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("submissions", sa.Column("idempotency_key_digest", sa.String(64)))
    op.add_column("submissions", sa.Column("idempotency_request_mac", sa.String(64)))
    op.create_index(
        "uq_submissions_user_key",
        "submissions",
        ["user_id", "idempotency_key_digest"],
        unique=True,
        postgresql_where=sa.text("idempotency_key_digest IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_submissions_user_key", table_name="submissions")
    op.drop_column("submissions", "idempotency_request_mac")
    op.drop_column("submissions", "idempotency_key_digest")
