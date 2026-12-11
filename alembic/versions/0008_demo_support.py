"""Add local demo email verification and KYC method labels.

Revision ID: 0008_demo_support
Revises: 0007_kyc_cases
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect


revision = "0008_demo_support"
down_revision = "0007_kyc_cases"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = inspect(bind)
    user_columns = {column["name"] for column in inspector.get_columns("users")}
    if "email_verified" not in user_columns:
        # Existing accounts retain the access they had before this feature.
        op.add_column("users", sa.Column("email_verified", sa.Boolean(), nullable=False, server_default=sa.true()))
    case_columns = {column["name"] for column in inspector.get_columns("kyc_cases")}
    if "verification_method" not in case_columns:
        op.add_column("kyc_cases", sa.Column("verification_method", sa.String(length=24), nullable=False,
                                               server_default="dojah_sync"))
    if not inspector.has_table("email_verifications"):
        op.create_table(
            "email_verifications",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("token_hash", sa.String(length=64), nullable=False),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_email_verifications_user_id", "email_verifications", ["user_id"])
        op.create_index("ix_email_verifications_token_hash", "email_verifications", ["token_hash"], unique=True)
    if not inspector.has_table("demo_email_messages"):
        op.create_table(
            "demo_email_messages",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("email", sa.String(length=254), nullable=False),
            sa.Column("subject", sa.String(length=180), nullable=False),
            sa.Column("verification_token", sa.String(length=200), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_demo_email_messages_email", "demo_email_messages", ["email"])


def downgrade():
    inspector = inspect(op.get_bind())
    if inspector.has_table("demo_email_messages"):
        op.drop_index("ix_demo_email_messages_email", table_name="demo_email_messages")
        op.drop_table("demo_email_messages")
    if inspector.has_table("email_verifications"):
        op.drop_index("ix_email_verifications_token_hash", table_name="email_verifications")
        op.drop_index("ix_email_verifications_user_id", table_name="email_verifications")
        op.drop_table("email_verifications")
    case_columns = {column["name"] for column in inspect(op.get_bind()).get_columns("kyc_cases")}
    if "verification_method" in case_columns:
        op.drop_column("kyc_cases", "verification_method")
    user_columns = {column["name"] for column in inspect(op.get_bind()).get_columns("users")}
    if "email_verified" in user_columns:
        op.drop_column("users", "email_verified")
