"""Persist fixed-window API rate limits.

Revision ID: 0003_rate_limits
Revises: 0002_legacy_columns
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "0003_rate_limits"
down_revision = "0002_legacy_columns"
branch_labels = None
depends_on = None


def upgrade():
    if not inspect(op.get_bind()).has_table("rate_limit_buckets"):
        op.create_table(
            "rate_limit_buckets",
            sa.Column("bucket_key", sa.String(length=64), primary_key=True),
            sa.Column("window_start", sa.Integer(), nullable=False),
            sa.Column("hits", sa.Integer(), nullable=False),
        )


def downgrade():
    if inspect(op.get_bind()).has_table("rate_limit_buckets"):
        op.drop_table("rate_limit_buckets")
