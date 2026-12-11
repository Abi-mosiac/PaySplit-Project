"""Add in-app notifications and email delivery metadata.

Revision ID: 0004_notifications
Revises: 0003_rate_limits
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "0004_notifications"
down_revision = "0003_rate_limits"
branch_labels = None
depends_on = None


def upgrade():
    inspector = inspect(op.get_bind())
    if not inspector.has_table("notifications"):
        op.create_table(
            "notifications",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("event_key", sa.String(length=180), nullable=False),
            sa.Column("event_type", sa.String(length=48), nullable=False),
            sa.Column("title", sa.String(length=120), nullable=False),
            sa.Column("message", sa.String(length=500), nullable=False),
            sa.Column("email_status", sa.String(length=20), nullable=False, server_default="not_configured"),
            sa.Column("read_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint("user_id", "event_key", name="uq_notification_user_event"),
        )
        op.create_index("ix_notifications_user_id", "notifications", ["user_id"])

    columns = {column["name"] for column in inspect(op.get_bind()).get_columns("outbox_jobs")}
    additions = [
        ("notification_id", sa.Integer(), sa.ForeignKey("notifications.id")),
        ("email_to", sa.String(length=254), None),
        ("email_subject", sa.String(length=180), None),
        ("email_body", sa.Text(), None),
    ]
    with op.batch_alter_table("outbox_jobs") as batch:
        for name, column_type, foreign_key in additions:
            if name not in columns:
                batch.add_column(sa.Column(name, column_type, foreign_key, nullable=True))


def downgrade():
    columns = {column["name"] for column in inspect(op.get_bind()).get_columns("outbox_jobs")}
    with op.batch_alter_table("outbox_jobs") as batch:
        for name in ("email_body", "email_subject", "email_to", "notification_id"):
            if name in columns:
                batch.drop_column(name)
    if inspect(op.get_bind()).has_table("notifications"):
        op.drop_index("ix_notifications_user_id", table_name="notifications")
        op.drop_table("notifications")
