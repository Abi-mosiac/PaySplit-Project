"""Add columns introduced after the initial local development schema.

Revision ID: 0002_legacy_columns
Revises: 0001_initial
"""
from alembic import op
from sqlalchemy import Boolean, Column, Integer, String, inspect

revision = "0002_legacy_columns"
down_revision = "0001_initial"
branch_labels = None
depends_on = None


def _add_missing_columns(table_name: str, columns: list[Column]):
    inspector = inspect(op.get_bind())
    if not inspector.has_table(table_name):
        return
    existing = {column["name"] for column in inspector.get_columns(table_name)}
    for column in columns:
        if column.name not in existing:
            op.add_column(table_name, column)


def upgrade():
    _add_missing_columns("users", [
        Column("kyc_identity_type", String(8), nullable=True),
        Column("kyc_identity_hash", String(64), nullable=True),
        Column("token_version", Integer(), nullable=False, server_default="0"),
    ])
    _add_missing_columns("wallets", [
        Column("provider_reference", String(100), nullable=True),
        Column("provider_id", String(80), nullable=True),
        Column("provider_status", String(20), nullable=True),
        Column("account_data", String(), nullable=True),
    ])
    _add_missing_columns("beneficiaries", [Column("resolved_name", String(200), nullable=True)])
    inspector = inspect(op.get_bind())
    wallet_indexes = {index["name"] for index in inspector.get_indexes("wallets")}
    if "ix_wallets_provider_reference_unique" not in wallet_indexes:
        op.create_index("ix_wallets_provider_reference_unique", "wallets", ["provider_reference"], unique=True)
    if "ix_wallets_provider_id_unique" not in wallet_indexes:
        op.create_index("ix_wallets_provider_id_unique", "wallets", ["provider_id"], unique=True)


def downgrade():
    op.drop_index("ix_wallets_provider_id_unique", table_name="wallets")
    op.drop_index("ix_wallets_provider_reference_unique", table_name="wallets")
    with op.batch_alter_table("beneficiaries") as batch:
        batch.drop_column("resolved_name")
    with op.batch_alter_table("wallets") as batch:
        batch.drop_column("account_data")
        batch.drop_column("provider_status")
        batch.drop_column("provider_id")
        batch.drop_column("provider_reference")
    with op.batch_alter_table("users") as batch:
        batch.drop_column("token_version")
        batch.drop_column("kyc_identity_hash")
        batch.drop_column("kyc_identity_type")
