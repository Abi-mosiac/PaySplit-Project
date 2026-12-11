"""Add balanced double-entry journals and backfill existing movements.

Revision ID: 0005_double_entry
Revises: 0004_notifications
"""
from alembic import op
from datetime import datetime
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "0005_double_entry"
down_revision = "0004_notifications"
branch_labels = None
depends_on = None


def _lines(row, stage, provider_wallet=False):
    amount = row["amount_kobo"]
    user_funds = f"liability:user:{row['user_id']}:unallocated"
    wallet_liability = f"liability:user:{row['user_id']}:wallet:{row['wallet_id']}"
    clearing = "asset:hepaid_clearing"
    if stage == "original":
        if row["type"] in ("payin", "payin_unallocated", "wallet_topup"):
            credit = wallet_liability if row["type"] == "wallet_topup" else user_funds
            return [(clearing, amount, 0), (credit, 0, amount)]
        if row["type"] == "provider_fee":
            return [("expense:provider_fee", amount, 0), ("liability:provider_fee_payable", 0, amount)]
        if row["type"] == "saving":
            return [(user_funds, amount, 0), (wallet_liability, 0, amount)]
        if row["type"] == "transfer":
            return [(user_funds, amount, 0), ("liability:provider_payable", 0, amount)]
    if stage == "settled":
        if row["type"] == "transfer":
            return [("liability:provider_payable", amount, 0), (clearing, 0, amount)]
        if row["type"] == "saving" and provider_wallet:
            return [(f"asset:hepaid_wallet:{row['wallet_id']}", amount, 0), (clearing, 0, amount)]
    if stage == "reversed":
        if row["type"] == "transfer":
            return [("liability:provider_payable", amount, 0), (user_funds, 0, amount)]
        if row["type"] == "saving":
            return [(wallet_liability, amount, 0), (user_funds, 0, amount)]
    if stage == "reversal" and row["type"] == "transfer":
        return [(clearing, amount, 0), (user_funds, 0, amount)]
    return []


def upgrade():
    bind = op.get_bind()
    inspector = inspect(bind)
    if not inspector.has_table("journals"):
        op.create_table(
            "journals",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("source_ledger_entry_id", sa.Integer(), sa.ForeignKey("ledger_entries.id"), nullable=False),
            sa.Column("stage", sa.String(length=16), nullable=False),
            sa.Column("cycle_key", sa.String(length=100), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint("source_ledger_entry_id", "stage", name="uq_journal_source_stage"),
        )
        op.create_index("ix_journals_user_id", "journals", ["user_id"])
        op.create_index("ix_journals_source_ledger_entry_id", "journals", ["source_ledger_entry_id"])
        op.create_index("ix_journals_cycle_key", "journals", ["cycle_key"])
    if not inspect(bind).has_table("journal_postings"):
        op.create_table(
            "journal_postings",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("journal_id", sa.Integer(), sa.ForeignKey("journals.id", ondelete="CASCADE"), nullable=False),
            sa.Column("line_number", sa.Integer(), nullable=False),
            sa.Column("account_code", sa.String(length=150), nullable=False),
            sa.Column("debit_kobo", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("credit_kobo", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.CheckConstraint("debit_kobo >= 0 AND credit_kobo >= 0", name="ck_posting_nonnegative"),
            sa.CheckConstraint("(debit_kobo > 0 AND credit_kobo = 0) OR (credit_kobo > 0 AND debit_kobo = 0)", name="ck_posting_one_sided"),
        )
        op.create_index("ix_journal_postings_journal_id", "journal_postings", ["journal_id"])
        op.create_index("ix_journal_postings_account_code", "journal_postings", ["account_code"])

    journals = sa.table("journals", sa.column("id", sa.Integer), sa.column("user_id", sa.Integer),
                        sa.column("source_ledger_entry_id", sa.Integer), sa.column("stage", sa.String),
                        sa.column("cycle_key", sa.String), sa.column("created_at", sa.DateTime))
    postings = sa.table("journal_postings", sa.column("journal_id", sa.Integer),
                        sa.column("line_number", sa.Integer), sa.column("account_code", sa.String),
                        sa.column("debit_kobo", sa.Integer), sa.column("credit_kobo", sa.Integer),
                        sa.column("created_at", sa.DateTime))
    wallets = {row["id"]: bool(row["provider_reference"]) for row in bind.execute(
        sa.text("SELECT id, provider_reference FROM wallets")).mappings()}
    for row in bind.execute(sa.text("SELECT id, user_id, wallet_id, cycle_key, type, amount_kobo, status, created_at FROM ledger_entries")).mappings():
        if bind.execute(sa.select(journals.c.id).where(
            journals.c.source_ledger_entry_id == row["id"], journals.c.stage == "original")).first():
            continue
        created_at = row["created_at"]
        if isinstance(created_at, str):
            created_at = datetime.fromisoformat(created_at)
        result = bind.execute(journals.insert().values(
            user_id=row["user_id"], source_ledger_entry_id=row["id"], stage="original",
            cycle_key=row["cycle_key"], created_at=created_at))
        journal_id = result.lastrowid
        for line_number, (account, debit, credit) in enumerate(_lines(row, "original"), 1):
            bind.execute(postings.insert().values(journal_id=journal_id, line_number=line_number,
                account_code=account, debit_kobo=debit, credit_kobo=credit, created_at=created_at))
        if row["status"] in ("completed", "failed", "reversed"):
            stage = "settled" if row["status"] == "completed" else "reversed"
            terminal_lines = _lines(row, stage, wallets.get(row["wallet_id"], False))
            if terminal_lines:
                result = bind.execute(journals.insert().values(user_id=row["user_id"],
                    source_ledger_entry_id=row["id"], stage=stage, cycle_key=row["cycle_key"], created_at=created_at))
                journal_id = result.lastrowid
                for line_number, (account, debit, credit) in enumerate(terminal_lines, 1):
                    bind.execute(postings.insert().values(journal_id=journal_id, line_number=line_number,
                        account_code=account, debit_kobo=debit, credit_kobo=credit, created_at=created_at))


def downgrade():
    if inspect(op.get_bind()).has_table("journal_postings"):
        op.drop_index("ix_journal_postings_account_code", table_name="journal_postings")
        op.drop_index("ix_journal_postings_journal_id", table_name="journal_postings")
        op.drop_table("journal_postings")
    if inspect(op.get_bind()).has_table("journals"):
        op.drop_index("ix_journals_cycle_key", table_name="journals")
        op.drop_index("ix_journals_source_ledger_entry_id", table_name="journals")
        op.drop_index("ix_journals_user_id", table_name="journals")
        op.drop_table("journals")
