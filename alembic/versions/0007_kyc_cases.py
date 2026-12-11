"""Persist KYC attempts and outcomes without storing raw identity data.

Revision ID: 0007_kyc_cases
Revises: 0006_refresh_sessions
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect


revision = "0007_kyc_cases"
down_revision = "0006_refresh_sessions"
branch_labels = None
depends_on = None


def upgrade():
    # The initial migration creates the current model metadata on fresh installs.
    if inspect(op.get_bind()).has_table("kyc_cases"):
        return
    op.create_table(
        "kyc_cases",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("identity_type", sa.String(length=8), nullable=False),
        sa.Column("identity_hash", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("liveness_score", sa.Float(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_kyc_cases_user_id", "kyc_cases", ["user_id"])
    op.create_index("ix_kyc_cases_status", "kyc_cases", ["status"])


def downgrade():
    if inspect(op.get_bind()).has_table("kyc_cases"):
        op.drop_index("ix_kyc_cases_status", table_name="kyc_cases")
        op.drop_index("ix_kyc_cases_user_id", table_name="kyc_cases")
        op.drop_table("kyc_cases")
