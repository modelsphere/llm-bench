"""Timed collection profiles can put the gateway's rejected requests back.

`include_rejected` (timed layout only): the window's 429s are added at the
time they arrived, retries counted once (app.datasets.rejected). On for a new
profile; an existing one keeps what it had (off), so its next build does not
change under the campaigns replaying it.

Revision ID: 004_include_rejected
Revises: 003_frozen_metric_configs
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "004_include_rejected"
down_revision = "003_frozen_metric_configs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("replay_dataset_profiles", sa.Column(
        "include_rejected", sa.Boolean(), nullable=False, server_default=sa.text("false")))
    op.alter_column("replay_dataset_profiles", "include_rejected", server_default=sa.text("true"))


def downgrade() -> None:
    op.drop_column("replay_dataset_profiles", "include_rejected")
