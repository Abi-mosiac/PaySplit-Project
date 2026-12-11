"""PaySplit API: ledger-first split engine and provider integration boundaries."""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import smtplib
import time
from contextlib import asynccontextmanager
from email.message import EmailMessage
import httpx
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_DOWN
from typing import Optional

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, EmailStr, Field, model_validator
from sqlalchemy import Boolean, CheckConstraint, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint, create_engine, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker
from config import app_env, configured_database_url, demo_enabled, validate_environment


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


DATABASE_URL = configured_database_url()
engine = create_engine(DATABASE_URL, connect_args={"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {})
SessionLocal = sessionmaker(engine, expire_on_commit=False)


def demo_mode() -> bool:
    enabled = demo_enabled()
    if enabled and app_env() != "development":
        raise RuntimeError("DEMO_MODE can only be enabled when APP_ENV=development")
    return enabled


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(254), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(256))
    email_verified: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    verified: Mapped[bool] = mapped_column(Boolean, default=False)
    kyc_identity_type: Mapped[Optional[str]] = mapped_column(String(8), nullable=True)
    kyc_identity_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    token_version: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class RefreshSession(Base):
    __tablename__ = "refresh_sessions"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    family_id: Mapped[str] = mapped_column(String(36), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    revoked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    replaced_by_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class KycCase(Base):
    __tablename__ = "kyc_cases"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    identity_type: Mapped[str] = mapped_column(String(8))
    identity_hash: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(24), index=True)
    verification_method: Mapped[str] = mapped_column(String(24), default="dojah_sync", server_default="dojah_sync")
    liveness_score: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class EmailVerification(Base):
    __tablename__ = "email_verifications"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class DemoEmailMessage(Base):
    __tablename__ = "demo_email_messages"
    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(254), index=True)
    subject: Mapped[str] = mapped_column(String(180))
    verification_token: Mapped[str] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PasswordReset(Base):
    __tablename__ = "password_resets"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class IncomeAccount(Base):
    __tablename__ = "income_accounts"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), unique=True, index=True)
    hepaid_id: Mapped[str] = mapped_column(String(80), unique=True)
    reference: Mapped[str] = mapped_column(String(100), unique=True)
    account_data: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class WebhookEvent(Base):
    __tablename__ = "webhook_events"
    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[str] = mapped_column(String(100), unique=True)
    event_type: Mapped[str] = mapped_column(String(80))
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class OutboxJob(Base):
    __tablename__ = "outbox_jobs"
    id: Mapped[int] = mapped_column(primary_key=True)
    job_key: Mapped[str] = mapped_column(String(180), unique=True)
    kind: Mapped[str] = mapped_column(String(32))
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    cycle_key: Mapped[str] = mapped_column(String(100), index=True)
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    locked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[Optional[str]] = mapped_column(String(240), nullable=True)
    notification_id: Mapped[Optional[int]] = mapped_column(ForeignKey("notifications.id"), nullable=True)
    email_to: Mapped[Optional[str]] = mapped_column(String(254), nullable=True)
    email_subject: Mapped[Optional[str]] = mapped_column(String(180), nullable=True)
    email_body: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class RateLimitBucket(Base):
    __tablename__ = "rate_limit_buckets"
    bucket_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    window_start: Mapped[int] = mapped_column(Integer)
    hits: Mapped[int] = mapped_column(Integer, default=0)


class Notification(Base):
    __tablename__ = "notifications"
    __table_args__ = (UniqueConstraint("user_id", "event_key", name="uq_notification_user_event"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    event_key: Mapped[str] = mapped_column(String(180))
    event_type: Mapped[str] = mapped_column(String(48))
    title: Mapped[str] = mapped_column(String(120))
    message: Mapped[str] = mapped_column(String(500))
    email_status: Mapped[str] = mapped_column(String(20), default="not_configured")
    read_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Wallet(Base):
    __tablename__ = "wallets"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    name: Mapped[str] = mapped_column(String(80))
    currency: Mapped[str] = mapped_column(String(3), default="NGN")
    balance_kobo: Mapped[int] = mapped_column(Integer, default=0)
    provider_reference: Mapped[Optional[str]] = mapped_column(String(100), nullable=True, unique=True)
    provider_id: Mapped[Optional[str]] = mapped_column(String(80), nullable=True, unique=True)
    provider_status: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    account_data: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Beneficiary(Base):
    __tablename__ = "beneficiaries"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    name: Mapped[str] = mapped_column(String(100))
    account_number: Mapped[str] = mapped_column(String(20))
    bank_code: Mapped[str] = mapped_column(String(20))
    resolved_name: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Rule(Base):
    __tablename__ = "rules"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    wallet_id: Mapped[int] = mapped_column(ForeignKey("wallets.id"))
    beneficiary_id: Mapped[Optional[int]] = mapped_column(ForeignKey("beneficiaries.id"), nullable=True)
    kind: Mapped[str] = mapped_column(String(12))
    amount: Mapped[int] = mapped_column(Integer)  # kobo for fixed; basis points for percent
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)


class LedgerEntry(Base):
    __tablename__ = "ledger_entries"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    wallet_id: Mapped[Optional[int]] = mapped_column(ForeignKey("wallets.id"), nullable=True)
    cycle_key: Mapped[str] = mapped_column(String(100), index=True)
    idempotency_key: Mapped[str] = mapped_column(String(180), unique=True)
    type: Mapped[str] = mapped_column(String(24))
    amount_kobo: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20), default="pending")
    provider_reference: Mapped[Optional[str]] = mapped_column(String(180), nullable=True)
    description: Mapped[str] = mapped_column(String(240))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Journal(Base):
    __tablename__ = "journals"
    __table_args__ = (UniqueConstraint("source_ledger_entry_id", "stage", name="uq_journal_source_stage"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    source_ledger_entry_id: Mapped[int] = mapped_column(ForeignKey("ledger_entries.id"), index=True)
    stage: Mapped[str] = mapped_column(String(16))
    cycle_key: Mapped[str] = mapped_column(String(100), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class JournalPosting(Base):
    __tablename__ = "journal_postings"
    __table_args__ = (
        CheckConstraint("debit_kobo >= 0 AND credit_kobo >= 0", name="ck_posting_nonnegative"),
        CheckConstraint("(debit_kobo > 0 AND credit_kobo = 0) OR (credit_kobo > 0 AND debit_kobo = 0)", name="ck_posting_one_sided"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    journal_id: Mapped[int] = mapped_column(ForeignKey("journals.id", ondelete="CASCADE"), index=True)
    line_number: Mapped[int] = mapped_column(Integer)
    account_code: Mapped[str] = mapped_column(String(150), index=True)
    debit_kobo: Mapped[int] = mapped_column(Integer, default=0)
    credit_kobo: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Audit(Base):
    __tablename__ = "audit_events"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    action: Mapped[str] = mapped_column(String(80))
    detail: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    validate_environment()
    yield


app = FastAPI(title="PaySplit API", version="0.1.0", description="Ledger-first salary splitting API. Amounts are NGN naira unless stated; writes use integer kobo internally.", lifespan=lifespan)
bearer = HTTPBearer(auto_error=False)


def db_session():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def password_hash(password: str, salt: Optional[bytes] = None) -> str:
    salt = salt or secrets.token_bytes(16)
    key = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 310_000)
    return f"{salt.hex()}${key.hex()}"


def password_valid(password: str, stored: str) -> bool:
    salt_hex, digest = stored.split("$")
    return hmac.compare_digest(password_hash(password, bytes.fromhex(salt_hex)).split("$")[1], digest)


def identity_digest(identity_type: str, value: str) -> str:
    pepper = os.getenv("KYC_ID_PEPPER") or os.getenv("JWT_SECRET", "")
    if len(pepper) < 32:
        raise HTTPException(503, "A server secret is required for KYC data protection")
    return hmac.new(pepper.encode(), f"{identity_type}:{value}".encode(), hashlib.sha256).hexdigest()


def token_for(user_id: int) -> str:
    secret = os.getenv("JWT_SECRET", "")
    if len(secret) < 32:
        raise HTTPException(503, "JWT_SECRET must be configured with at least 32 characters")
    expiry = int((utcnow() + timedelta(minutes=int(os.getenv("ACCESS_TOKEN_MINUTES", "30")))).timestamp())
    with SessionLocal() as db:
        user = db.get(User, user_id)
        if not user:
            raise HTTPException(401, "User not found")
        payload = f"{user_id}:{user.token_version}:{expiry}"
    sig = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}:{sig}"


def session_tokens(user: User, db: Session, family_id: Optional[str] = None) -> dict:
    refresh_token = secrets.token_urlsafe(48)
    token_hash = hashlib.sha256(refresh_token.encode()).hexdigest()
    refresh_days = max(1, min(int(os.getenv("REFRESH_TOKEN_DAYS", "30")), 365))
    db.add(RefreshSession(
        user_id=user.id,
        family_id=family_id or secrets.token_hex(16),
        token_hash=token_hash,
        expires_at=utcnow() + timedelta(days=refresh_days),
    ))
    access_minutes = int(os.getenv("ACCESS_TOKEN_MINUTES", "30"))
    return {
        "access_token": token_for(user.id),
        "token_type": "bearer",
        "expires_in": access_minutes * 60,
        "refresh_token": refresh_token,
        "refresh_expires_in": refresh_days * 86400,
    }


def current_user(creds: HTTPAuthorizationCredentials = Depends(bearer), db: Session = Depends(db_session)) -> User:
    if not creds or creds.scheme.lower() != "bearer":
        raise HTTPException(401, "Bearer token required")
    try:
        user_id, token_version, expiry, sig = creds.credentials.split(":")
        payload = f"{user_id}:{token_version}:{expiry}"
        secret = os.getenv("JWT_SECRET", "")
        expected = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
        if len(secret) < 32 or int(expiry) < int(utcnow().timestamp()) or not hmac.compare_digest(expected, sig):
            raise ValueError()
    except Exception:
        raise HTTPException(401, "Invalid or expired access token")
    user = db.get(User, int(user_id))
    if not user or user.token_version != int(token_version):
        raise HTTPException(401, "User not found")
    return user


def require_local_demo_request(request: Request):
    if not demo_mode() or app_env() != "development":
        raise HTTPException(404, "Not found")
    client_host = request.client.host if request.client else ""
    try:
        is_loopback = ipaddress.ip_address(client_host).is_loopback
    except ValueError:
        is_loopback = False
    if not is_loopback:
        raise HTTPException(404, "Not found")


class Signup(BaseModel):
    email: EmailStr
    password: str = Field(min_length=12, max_length=128)


class Login(BaseModel):
    email: EmailStr
    password: str


class EmailVerify(BaseModel):
    token: str = Field(min_length=30, max_length=200)


class PasswordResetConfirm(BaseModel):
    token: str = Field(min_length=30, max_length=200)
    new_password: str = Field(min_length=12, max_length=128)


class PasswordResetRequest(BaseModel):
    email: EmailStr


class RefreshRequest(BaseModel):
    refresh_token: str = Field(min_length=32, max_length=200)


class WalletIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    nin: Optional[str] = Field(default=None, pattern=r"^\d{11}$")
    bvn: Optional[str] = Field(default=None, pattern=r"^\d{11}$")

    @model_validator(mode="after")
    def one_identity(self):
        if self.nin and self.bvn:
            raise ValueError("Provide at most one identity number")
        return self


class BeneficiaryIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    account_number: str = Field(pattern=r"^\d{10}$")
    bank_code: str = Field(min_length=2, max_length=20)


class IncomeAccountIn(BaseModel):
    account_name: str = Field(min_length=2, max_length=120)
    nin: Optional[str] = Field(default=None, pattern=r"^\d{11}$")
    bvn: Optional[str] = Field(default=None, pattern=r"^\d{11}$")

    @model_validator(mode="after")
    def one_identity(self):
        if bool(self.nin) == bool(self.bvn):
            raise ValueError("Provide exactly one of NIN or BVN")
        return self


class RuleIn(BaseModel):
    wallet_id: int
    beneficiary_id: Optional[int] = None
    kind: str = Field(pattern="^(fixed|percent)$")
    amount: Decimal = Field(gt=0)
    enabled: bool = True

    @model_validator(mode="after")
    def valid_amount(self):
        if self.kind == "percent" and self.amount > 100:
            raise ValueError("percent cannot exceed 100")
        if self.amount != self.amount.quantize(Decimal("0.01")):
            raise ValueError("amount may have at most two decimal places")
        return self


class PayIn(BaseModel):
    amount: Decimal = Field(gt=0, le=10_000_000)
    cycle_key: str = Field(min_length=3, max_length=100)
    provider_reference: Optional[str] = None

    @model_validator(mode="after")
    def money_precision(self):
        if self.amount != self.amount.quantize(Decimal("0.01")):
            raise ValueError("amount may have at most two decimal places")
        return self


class KYCRequest(BaseModel):
    nin: Optional[str] = Field(default=None, pattern=r"^\d{11}$")
    bvn: Optional[str] = Field(default=None, pattern=r"^\d{11}$")
    selfie_image: str = Field(min_length=100, max_length=5_000_000)

    @model_validator(mode="after")
    def exactly_one_id(self):
        if bool(self.nin) == bool(self.bvn):
            raise ValueError("Provide exactly one of NIN or BVN")
        return self


def owns(db: Session, model, object_id: int, user_id: int):
    obj = db.get(model, object_id)
    if not obj or obj.user_id != user_id:
        raise HTTPException(404, "Resource not found")
    return obj


def audit(db: Session, user_id: Optional[int], action: str, detail: dict):
    db.add(Audit(user_id=user_id, action=action, detail=json.dumps(detail, separators=(",", ":"))))


def post_journal(db: Session, entry: LedgerEntry, stage: str = "original"):
    """Add a balanced, append-only debit/credit pair for a money movement."""
    if db.scalar(select(Journal.id).where(Journal.source_ledger_entry_id == entry.id, Journal.stage == stage)):
        return
    user_funds = f"liability:user:{entry.user_id}:unallocated"
    wallet_liability = f"liability:user:{entry.user_id}:wallet:{entry.wallet_id}"
    clearing = "asset:hepaid_clearing"
    postings: list[tuple[str, int, int]] = []
    amount = entry.amount_kobo
    if stage == "original":
        if entry.type in {"payin", "payin_unallocated", "wallet_topup"}:
            credit_account = wallet_liability if entry.type == "wallet_topup" else user_funds
            postings = [(clearing, amount, 0), (credit_account, 0, amount)]
        elif entry.type == "provider_fee":
            postings = [("expense:provider_fee", amount, 0), ("liability:provider_fee_payable", 0, amount)]
        elif entry.type == "saving":
            postings = [(user_funds, amount, 0), (wallet_liability, 0, amount)]
        elif entry.type == "transfer":
            postings = [(user_funds, amount, 0), ("liability:provider_payable", 0, amount)]
    elif stage == "settled":
        if entry.type == "transfer":
            postings = [("liability:provider_payable", amount, 0), (clearing, 0, amount)]
        elif entry.type == "saving":
            wallet = db.get(Wallet, entry.wallet_id) if entry.wallet_id else None
            if wallet and wallet.provider_reference:
                postings = [(f"asset:hepaid_wallet:{wallet.id}", amount, 0), (clearing, 0, amount)]
    elif stage == "reversed":
        if entry.type == "transfer":
            postings = [("liability:provider_payable", amount, 0), (user_funds, 0, amount)]
        elif entry.type == "saving":
            postings = [(wallet_liability, amount, 0), (user_funds, 0, amount)]
    elif stage == "reversal" and entry.type == "transfer":
        postings = [(clearing, amount, 0), (user_funds, 0, amount)]
    if not postings:
        return
    journal = Journal(user_id=entry.user_id, source_ledger_entry_id=entry.id,
                      stage=stage, cycle_key=entry.cycle_key)
    db.add(journal)
    db.flush()
    db.add_all([JournalPosting(journal_id=journal.id, line_number=index, account_code=account,
                               debit_kobo=debit, credit_kobo=credit)
                for index, (account, debit, credit) in enumerate(postings, start=1)])


def post_terminal_journal(db: Session, entry: LedgerEntry):
    if entry.status == "completed":
        post_journal(db, entry, "settled")
    elif entry.status == "failed":
        post_journal(db, entry, "reversed")
    elif entry.status == "reversed":
        settled = db.scalar(select(Journal.id).where(
            Journal.source_ledger_entry_id == entry.id, Journal.stage == "settled"))
        post_journal(db, entry, "reversal" if settled else "reversed")


def notify(db: Session, user: User, event_key: str, event_type: str, title: str, message: str):
    """Persist an in-app notification and queue its email in the same transaction."""
    if db.scalar(select(Notification.id).where(Notification.user_id == user.id, Notification.event_key == event_key)):
        return
    email_configured = all(os.getenv(name) for name in ("SMTP_HOST", "SMTP_USERNAME", "SMTP_PASSWORD", "SMTP_FROM"))
    notification = Notification(user_id=user.id, event_key=event_key, event_type=event_type,
                                title=title, message=message,
                                email_status="queued" if email_configured else "not_configured")
    db.add(notification)
    db.flush()
    if email_configured:
        db.add(OutboxJob(job_key=f"email:{notification.id}", kind="email", user_id=user.id,
                         cycle_key=f"notification:{notification.id}", notification_id=notification.id,
                         email_to=user.email, email_subject=title, email_body=message,
                         status="pending", attempts=0, available_at=utcnow()))


def dispatch_notification_email(job: dict) -> bool:
    if not all(job.get(field) for field in ("email_to", "email_subject", "email_body")):
        return False
    message = EmailMessage()
    message["Subject"] = job["email_subject"]
    message["From"] = os.getenv("SMTP_FROM", "")
    message["To"] = job["email_to"]
    message.set_content(job["email_body"])
    try:
        host = os.getenv("SMTP_HOST", "")
        port = int(os.getenv("SMTP_PORT", "587"))
        if port == 465:
            with smtplib.SMTP_SSL(host, port, timeout=15) as smtp:
                smtp.login(os.getenv("SMTP_USERNAME", ""), os.getenv("SMTP_PASSWORD", ""))
                smtp.send_message(message)
        else:
            with smtplib.SMTP(host, port, timeout=15) as smtp:
                smtp.starttls()
                smtp.login(os.getenv("SMTP_USERNAME", ""), os.getenv("SMTP_PASSWORD", ""))
                smtp.send_message(message)
        return True
    except (OSError, smtplib.SMTPException, ValueError):
        return False


def notify_split_if_complete(db: Session, user: User, cycle_key: str):
    payin = db.scalar(select(LedgerEntry.id).where(
        LedgerEntry.user_id == user.id, LedgerEntry.cycle_key == cycle_key, LedgerEntry.type == "payin"))
    if not payin:
        return
    rows = list(db.scalars(select(LedgerEntry).where(
        LedgerEntry.user_id == user.id, LedgerEntry.cycle_key == cycle_key,
        LedgerEntry.type.in_(("saving", "transfer")))))
    if all(row.status in {"completed", "simulated"} for row in rows):
        simulated = any(row.status == "simulated" for row in rows)
        event_type = "split_simulated" if simulated else "split_completed"
        title = "Salary split simulated" if simulated else "Salary split completed"
        message = (f"DEMO_MODE simulated allocations for {cycle_key}; no money moved."
                   if simulated else f"Your PaySplit allocations for {cycle_key} have completed successfully.")
        notify(db, user, f"split-{event_type}:{cycle_key}", event_type, title, message)


def month_start() -> datetime:
    now = utcnow()
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def monthly_payin_limit_kobo(user: User) -> int:
    setting = "VERIFIED_MONTHLY_PAYIN_LIMIT_NGN" if user.verified else "UNVERIFIED_MONTHLY_PAYIN_LIMIT_NGN"
    default = "10000000" if user.verified else "100000"
    return kobo(Decimal(os.getenv(setting, default)))


def monthly_payins_kobo(db: Session, user_id: int) -> int:
    return int(db.scalar(select(func.coalesce(func.sum(LedgerEntry.amount_kobo), 0)).where(
        LedgerEntry.user_id == user_id,
        LedgerEntry.type.in_(("payin", "payin_unallocated")),
        LedgerEntry.created_at >= month_start(),
    )) or 0)


def enforce_monthly_payin_limit(db: Session, user: User, incoming_kobo: int):
    limit = monthly_payin_limit_kobo(user)
    used = monthly_payins_kobo(db, user.id)
    if incoming_kobo < 1 or used + incoming_kobo > limit:
        raise HTTPException(422, "Monthly pay-in limit exceeded for your verification tier")


def enforce_rate_limit(db: Session, request: Request, scope: str, identity: str, limit: int, period_seconds: int = 60, retry_insert: bool = True):
    client_ip = request.client.host if request.client else "unknown"
    key = hashlib.sha256(f"{scope}:{client_ip}:{identity}".encode()).hexdigest()
    now = int(time.time())
    window = now - now % period_seconds
    bucket = db.get(RateLimitBucket, key)
    try:
        if bucket:
            if bucket.window_start == window:
                db.execute(update(RateLimitBucket).where(RateLimitBucket.bucket_key == key).values(hits=RateLimitBucket.hits + 1))
            else:
                db.execute(update(RateLimitBucket).where(RateLimitBucket.bucket_key == key).values(window_start=window, hits=1))
        else:
            db.add(RateLimitBucket(bucket_key=key, window_start=window, hits=1))
        db.commit()
    except IntegrityError:
        db.rollback()
        if retry_insert:
            return enforce_rate_limit(db, request, scope, identity, limit, period_seconds, False)
        raise HTTPException(429, "Too many requests")
    hits = db.scalar(select(RateLimitBucket.hits).where(RateLimitBucket.bucket_key == key)) or 0
    if hits > limit:
        retry_after = max(1, window + period_seconds - now)
        raise HTTPException(429, "Too many requests", headers={"Retry-After": str(retry_after)})


def enqueue_cycle_jobs(db: Session, user_id: int, cycle_key: str):
    kinds = db.execute(select(LedgerEntry.type).where(
        LedgerEntry.user_id == user_id,
        LedgerEntry.cycle_key == cycle_key,
        LedgerEntry.status == "awaiting_provider",
        LedgerEntry.type.in_(("saving", "transfer")),
    )).scalars().all()
    for kind in set(kinds):
        enqueue_job(db, kind, user_id, cycle_key)


def enqueue_job(db: Session, kind: str, user_id: int, cycle_key: str):
    job_key = f"{kind}:{user_id}:{cycle_key}"
    if not db.scalar(select(OutboxJob.id).where(OutboxJob.job_key == job_key)):
        db.add(OutboxJob(job_key=job_key, kind=kind, user_id=user_id, cycle_key=cycle_key, status="pending", attempts=0, available_at=utcnow()))


def hepaid_request(method: str, path: str, *, payload: Optional[dict] = None, params: Optional[dict] = None, idempotency_key: Optional[str] = None):
    if demo_mode():
        raise HTTPException(503, "Provider calls are disabled in DEMO_MODE; no HePaid request was sent")
    key = os.getenv("HEPAID_SECRET_KEY", "")
    if not key.startswith("hp_test_sk_"):
        raise HTTPException(503, "A HePaid test secret key is required")
    base = os.getenv("HEPAID_BASE_URL", "https://hepaid-be-dev-14573850302.europe-west1.run.app/v1").rstrip("/")
    headers = {"Authorization": f"Bearer {key}", "Accept": "application/json"}
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key[:255]
    try:
        response = httpx.request(method, base + path, headers=headers, json=payload, params=params, timeout=httpx.Timeout(20.0, connect=5.0))
        response.raise_for_status()
        envelope = response.json()
    except (httpx.HTTPError, ValueError):
        raise HTTPException(502, "HePaid sandbox request failed")
    if not isinstance(envelope, dict) or envelope.get("success") is not True or not isinstance(envelope.get("data"), dict):
        raise HTTPException(502, "HePaid sandbox rejected the request")
    return envelope["data"]


def dispatch_transfers(user_id: int, cycle_key: str) -> bool:
    """Submit eligible split rows using each row's stable provider idempotency key."""
    succeeded = True
    with SessionLocal() as db:
        entries = list(db.scalars(select(LedgerEntry).where(LedgerEntry.user_id == user_id, LedgerEntry.cycle_key == cycle_key, LedgerEntry.type == "transfer", LedgerEntry.status == "awaiting_provider")))
        for entry in entries:
            try:
                rule_id = int(entry.description.rsplit(" ", 1)[-1])
                rule = db.get(Rule, rule_id)
                beneficiary = db.get(Beneficiary, rule.beneficiary_id) if rule and rule.beneficiary_id else None
                if not beneficiary:
                    entry.status = "failed"; db.commit(); continue
                reference = f"paysplit-{entry.id}"
                entry.provider_reference = reference
                db.commit()
                resolved = {"accountName": beneficiary.resolved_name} if beneficiary.resolved_name else hepaid_request("GET", "/banks/resolve", params={"currency": "NGN", "bankCode": beneficiary.bank_code, "accountNumber": beneficiary.account_number})
                beneficiary.resolved_name = resolved["accountName"]
                db.commit()
                transfer = hepaid_request("POST", "/transfers", idempotency_key=entry.idempotency_key, payload={
                    "reference": reference, "amount": entry.amount_kobo, "currency": "NGN",
                    "recipient": {"bankCode": beneficiary.bank_code, "bankName": resolved.get("bankName"), "accountNumber": beneficiary.account_number, "accountName": resolved["accountName"]},
                    "narration": "PaySplit salary allocation",
                    "metadata": {"ledgerEntryId": str(entry.id), "cycleKey": cycle_key},
                })
                db.refresh(entry)
                if entry.status not in {"completed", "failed", "reversed"}:
                    entry.provider_reference = transfer.get("reference", reference)
                    entry.status = {"Pending": "pending", "Processing": "processing", "Succeeded": "completed", "Failed": "failed", "Reversed": "reversed"}.get(transfer.get("status"), "pending")
                    if entry.status in {"pending", "processing"}:
                        enqueue_job(db, "reconcile", user_id, cycle_key)
                post_terminal_journal(db, entry)
                db.commit()
            except Exception:
                db.rollback()
                succeeded = False
    return succeeded


def reconcile_transfers(user_id: int, cycle_key: str) -> bool:
    """Refresh provider-pending transfers, retrying the lookup until final."""
    still_pending = False
    with SessionLocal() as db:
        entries = list(db.scalars(select(LedgerEntry).where(
            LedgerEntry.user_id == user_id,
            LedgerEntry.cycle_key == cycle_key,
            LedgerEntry.type == "transfer",
            LedgerEntry.status.in_(("pending", "processing")),
            LedgerEntry.provider_reference.is_not(None),
        )))
        for entry in entries:
            try:
                transfer = hepaid_request("GET", f"/transfers/{entry.provider_reference}")
                new_status = {"Pending": "pending", "Processing": "processing", "Succeeded": "completed", "Failed": "failed", "Reversed": "reversed"}.get(transfer.get("status"), "pending")
                entry.status = new_status
                post_terminal_journal(db, entry)
                still_pending = still_pending or new_status in {"pending", "processing"}
                db.commit()
            except Exception:
                db.rollback()
                still_pending = True
    return not still_pending


def dispatch_savings_credits(user_id: int, cycle_key: str) -> bool:
    """Credit HePaid savings wallets after acknowledging the provider webhook."""
    succeeded = True
    with SessionLocal() as db:
        entries = list(db.scalars(select(LedgerEntry).where(LedgerEntry.user_id == user_id, LedgerEntry.cycle_key == cycle_key, LedgerEntry.type == "saving", LedgerEntry.status == "awaiting_provider")))
        for entry in entries:
            try:
                wallet = db.get(Wallet, entry.wallet_id)
                if not wallet or not wallet.provider_reference:
                    entry.status = "failed"; post_terminal_journal(db, entry); db.commit(); continue
                rule_id = int(entry.description.rsplit(" ", 1)[-1])
                credit_ref = f"ps-credit-{user_id}-{hashlib.sha256(f'{cycle_key}:{rule_id}'.encode()).hexdigest()[:20]}"
                credit = hepaid_request("POST", f"/wallets/{wallet.provider_reference}/credits", idempotency_key=entry.idempotency_key, payload={
                    "reference": credit_ref, "amount": entry.amount_kobo, "currency": "NGN",
                    "narration": "PaySplit salary savings",
                    "metadata": {"cycleKey": cycle_key, "ruleId": str(rule_id)},
                })
                entry.provider_reference = credit.get("reference", credit_ref)
                entry.status = "completed"
                wallet.balance_kobo += entry.amount_kobo
                post_terminal_journal(db, entry)
                db.commit()
            except Exception:
                db.rollback()
                succeeded = False
    return succeeded


def _check_hepaid_signature(raw_body: bytes, header: str, secret: str) -> bool:
    parts = dict(part.split("=", 1) for part in header.split(",") if "=" in part)
    timestamp, signature = parts.get("t", ""), parts.get("v1", "")
    if not timestamp.isdigit() or abs(time.time() - int(timestamp)) > 300:
        return False
    expected = hmac.new(secret.encode(), f"{timestamp}.".encode() + raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(signature, expected)


@app.get("/health")
def health():
    return {"status": "ok", "service": "paysplit-api"}


@app.post("/auth/signup", status_code=201)
def signup(body: Signup, request: Request, db: Session = Depends(db_session)):
    enforce_rate_limit(db, request, "signup", "", limit=5, period_seconds=3600)
    email = body.email.lower()
    if db.scalar(select(User).where(User.email == email)):
        raise HTTPException(409, "Email already registered")
    user = User(email=email, password_hash=password_hash(body.password), email_verified=not demo_mode())
    db.add(user); db.commit(); db.refresh(user)
    audit(db, user.id, "signup", {})
    if demo_mode():
        token = secrets.token_urlsafe(32)
        db.add(EmailVerification(user_id=user.id,
                                 token_hash=hashlib.sha256(token.encode()).hexdigest(),
                                 expires_at=utcnow() + timedelta(minutes=20)))
        db.add(DemoEmailMessage(email=user.email, subject="Verify your PaySplit demo email",
                                verification_token=token))
        audit(db, user.id, "demo_email_verification_queued", {"delivery": "local_demo_mailbox"})
        db.commit()
        return {"message": "Check the local demo mailbox to verify this email",
                "email_verification_required": True,
                "user": {"id": user.id, "email": user.email, "email_verified": False}}
    tokens = session_tokens(user, db)
    db.commit()
    return {**tokens, "user": {"id": user.id, "email": user.email, "verified": user.verified}}


@app.post("/auth/login")
def login(body: Login, request: Request, db: Session = Depends(db_session)):
    enforce_rate_limit(db, request, "login", body.email.lower(), limit=10, period_seconds=60)
    user = db.scalar(select(User).where(User.email == body.email.lower()))
    if not user or not password_valid(body.password, user.password_hash):
        raise HTTPException(401, "Invalid email or password")
    if demo_mode() and not user.email_verified:
        raise HTTPException(403, "Verify your email using the local demo mailbox before signing in")
    tokens = session_tokens(user, db)
    db.commit()
    return tokens


@app.get("/dev/mailbox/{email}")
def demo_mailbox(email: str, request: Request, db: Session = Depends(db_session)):
    require_local_demo_request(request)
    normalized_email = email.lower()
    message = db.scalar(select(DemoEmailMessage).where(DemoEmailMessage.email == normalized_email)
                        .order_by(DemoEmailMessage.created_at.desc()).limit(1))
    if not message:
        raise HTTPException(404, "No demo email found")
    return {"email": message.email, "subject": message.subject,
            "verification_token": message.verification_token, "created_at": message.created_at}


@app.post("/auth/email/verify")
def verify_email(body: EmailVerify, db: Session = Depends(db_session)):
    if not demo_mode():
        raise HTTPException(404, "Not found")
    token_hash = hashlib.sha256(body.token.encode()).hexdigest()
    verification = db.scalar(select(EmailVerification).where(
        EmailVerification.token_hash == token_hash, EmailVerification.used_at.is_(None)))
    if not verification:
        raise HTTPException(400, "Verification token is invalid or expired")
    expires_at = verification.expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if expires_at <= utcnow():
        raise HTTPException(400, "Verification token is invalid or expired")
    user = db.get(User, verification.user_id)
    if not user:
        raise HTTPException(400, "Verification token is invalid or expired")
    user.email_verified = True
    verification.used_at = utcnow()
    audit(db, user.id, "email_verified", {"delivery": "local_demo_mailbox"})
    db.commit()
    return {"email_verified": True, "message": "Email verified; sign in to continue"}


@app.post("/auth/refresh")
def refresh_session(body: RefreshRequest, db: Session = Depends(db_session)):
    token_hash = hashlib.sha256(body.refresh_token.encode()).hexdigest()
    session = db.scalar(select(RefreshSession).where(RefreshSession.token_hash == token_hash))
    if not session:
        raise HTTPException(401, "Invalid or expired refresh token")
    expires_at = session.expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if session.revoked_at is not None:
        db.execute(update(RefreshSession).where(
            RefreshSession.family_id == session.family_id,
            RefreshSession.revoked_at.is_(None),
        ).values(revoked_at=utcnow()))
        db.commit()
        raise HTTPException(401, "Refresh token reuse detected; sign in again")
    if expires_at <= utcnow():
        session.revoked_at = utcnow()
        db.commit()
        raise HTTPException(401, "Invalid or expired refresh token")
    changed = db.execute(update(RefreshSession).where(
        RefreshSession.id == session.id,
        RefreshSession.revoked_at.is_(None),
    ).values(revoked_at=utcnow())).rowcount
    if changed != 1:
        db.rollback()
        raise HTTPException(401, "Invalid or expired refresh token")
    user = db.get(User, session.user_id)
    if not user:
        db.rollback()
        raise HTTPException(401, "Invalid or expired refresh token")
    rotated = session_tokens(user, db, session.family_id)
    session.replaced_by_hash = hashlib.sha256(rotated["refresh_token"].encode()).hexdigest()
    db.commit()
    return rotated


@app.post("/auth/logout", status_code=204)
def logout(user: User = Depends(current_user), db: Session = Depends(db_session)):
    user.token_version += 1
    db.execute(update(RefreshSession).where(
        RefreshSession.user_id == user.id,
        RefreshSession.revoked_at.is_(None),
    ).values(revoked_at=utcnow()))
    audit(db, user.id, "logout_all_sessions", {})
    db.commit()


@app.post("/auth/password-reset/request", status_code=202)
def password_reset_request(body: PasswordResetRequest, request: Request, db: Session = Depends(db_session)):
    enforce_rate_limit(db, request, "password-reset", body.email.lower(), limit=3, period_seconds=900)
    # Same response for known/unknown users prevents account enumeration.
    user = db.scalar(select(User).where(User.email == body.email.lower()))
    if user:
        smtp_host = os.getenv("SMTP_HOST")
        smtp_password = os.getenv("SMTP_PASSWORD")
        smtp_from = os.getenv("SMTP_FROM")
        if smtp_host and smtp_password and smtp_from:
            token = secrets.token_urlsafe(32)
            reset = PasswordReset(user_id=user.id, token_hash=hashlib.sha256(token.encode()).hexdigest(), expires_at=utcnow() + timedelta(minutes=30))
            db.add(reset); db.commit()
            message = EmailMessage()
            message["Subject"] = "Reset your PaySplit password"
            message["From"] = smtp_from
            message["To"] = user.email
            message.set_content(f"Use this one-time token to reset your password: {token}\nIt expires in 30 minutes. If you did not request a reset, ignore this email.")
            try:
                port = int(os.getenv("SMTP_PORT", "587"))
                with smtplib.SMTP(smtp_host, port, timeout=10) as smtp:
                    smtp.starttls(); smtp.login(os.getenv("SMTP_USERNAME", ""), smtp_password); smtp.send_message(message)
            except (OSError, smtplib.SMTPException):
                db.delete(reset); db.commit()
    return {"message": "If the account exists, reset instructions will be sent"}


@app.post("/auth/password-reset/confirm")
def password_reset_confirm(body: PasswordResetConfirm, db: Session = Depends(db_session)):
    token_hash = hashlib.sha256(body.token.encode()).hexdigest()
    reset = db.scalar(select(PasswordReset).where(PasswordReset.token_hash == token_hash, PasswordReset.used_at.is_(None)))
    if not reset:
        raise HTTPException(400, "Reset token is invalid or expired")
    expires_at = reset.expires_at
    if expires_at and expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if not expires_at or expires_at < utcnow():
        raise HTTPException(400, "Reset token is invalid or expired")
    user = db.get(User, reset.user_id)
    if not user:
        raise HTTPException(400, "Reset token is invalid or expired")
    user.password_hash = password_hash(body.new_password)
    user.token_version += 1
    db.execute(update(RefreshSession).where(
        RefreshSession.user_id == user.id,
        RefreshSession.revoked_at.is_(None),
    ).values(revoked_at=utcnow()))
    reset.used_at = utcnow()
    audit(db, user.id, "password_reset", {})
    db.commit()
    return {"message": "Password updated; sign in again"}


@app.post("/kyc/verify", status_code=202)
def kyc_start(body: KYCRequest, request: Request, user: User = Depends(current_user), db: Session = Depends(db_session)):
    enforce_rate_limit(db, request, "kyc", str(user.id), limit=5, period_seconds=3600)
    is_nin = bool(body.nin)
    identity_type = "Nin" if is_nin else "Bvn"
    identity_hash = identity_digest(identity_type, body.nin or body.bvn)
    if demo_mode():
        case = KycCase(user_id=user.id, identity_type=identity_type, identity_hash=identity_hash,
                       status="simulated_verified", verification_method="demo_simulated",
                       liveness_score=98.0, completed_at=utcnow())
        user.verified = True
        user.kyc_identity_type = identity_type
        user.kyc_identity_hash = identity_hash
        db.add(case)
        db.flush()
        audit(db, user.id, "kyc_result", {"provider": "local_demo", "case_id": case.id,
                                           "result": "simulated_verified", "liveness_score": 98.0})
        notify(db, user, f"kyc:{case.id}", "verification_result", "Simulated demo identity check",
               "DEMO_MODE simulated verification. Dojah was not contacted; this status is not a real KYC result.")
        db.commit()
        return {"case_id": case.id, "status": "simulated_verified", "verified": True,
                "verification_mode": "simulated", "provider_contacted": False}
    app_id = os.getenv("DOJAH_APP_ID")
    secret = os.getenv("DOJAH_SECRET_KEY")
    if not app_id or not secret:
        raise HTTPException(503, "KYC provider is not configured")
    base = os.getenv("DOJAH_BASE_URL", "https://sandbox.dojah.io").rstrip("/")
    case = KycCase(
        user_id=user.id,
        identity_type=identity_type,
        identity_hash=identity_hash,
        status="pending",
        verification_method="dojah_sync",
    )
    db.add(case)
    db.commit()
    db.refresh(case)
    path = "/api/v1/kyc/nin/verify" if is_nin else "/v1/kyc/bvn/verify"
    id_payload = {"nin" if is_nin else "bvn": body.nin or body.bvn, "selfie_image": body.selfie_image}
    headers = {"Authorization": secret, "AppId": app_id, "Accept": "application/json"}
    try:
        with httpx.Client(timeout=httpx.Timeout(20.0, connect=5.0)) as client:
            identity_response = client.post(base + path, headers=headers, json=id_payload)
            identity_response.raise_for_status()
            identity_result = identity_response.json()
            liveness_response = client.post(base + "/api/v1/ml/liveness", headers=headers, json={"image": body.selfie_image})
            liveness_response.raise_for_status()
            liveness_result = liveness_response.json()
    except (httpx.HTTPError, ValueError):
        case.status = "provider_error"
        case.completed_at = utcnow()
        audit(db, user.id, "kyc_provider_error", {"provider": "dojah", "case_id": case.id}); db.commit()
        raise HTTPException(502, "KYC provider request failed")

    entity = identity_result.get("entity", {}) if isinstance(identity_result, dict) else {}
    selfie_match = entity.get("selfie_verification", {}).get("match") if isinstance(entity, dict) else None
    live_score = _find_liveness_score(liveness_result)
    # Dojah's published default liveness success band begins at 65/100. Unknown
    # response shapes or pending scores stay unverified; they cannot unlock transfers.
    user.verified = selfie_match is True and live_score is not None and live_score >= 65
    case.status = "verified" if user.verified else "review_required"
    case.liveness_score = live_score
    case.completed_at = utcnow()
    if user.verified:
        user.kyc_identity_type = identity_type
        user.kyc_identity_hash = case.identity_hash
    else:
        user.kyc_identity_type = None
        user.kyc_identity_hash = None
    result = "verified" if user.verified else "review_required"
    audit(db, user.id, "kyc_result", {"provider": "dojah", "case_id": case.id, "result": result, "liveness_score": live_score})
    event_key = f"kyc:{case.id}"
    message = "Your identity verification was successful." if user.verified else "Your identity verification needs further review. Transfers remain disabled until verification succeeds."
    notify(db, user, event_key, "verification_result", "Identity verification update", message)
    db.commit()
    return {"case_id": case.id, "status": result, "verified": user.verified,
            "verification_mode": "dojah_sandbox", "provider_contacted": True}


@app.get("/kyc/cases")
def list_kyc_cases(user: User = Depends(current_user), limit: int = 20, db: Session = Depends(db_session)):
    limit = max(1, min(limit, 100))
    cases = db.scalars(select(KycCase).where(KycCase.user_id == user.id)
                       .order_by(KycCase.created_at.desc()).limit(limit))
    return [{"id": case.id, "identity_type": case.identity_type, "status": case.status,
             "verification_method": case.verification_method,
             "liveness_score": case.liveness_score, "created_at": case.created_at,
             "completed_at": case.completed_at} for case in cases]


def _find_liveness_score(value):
    """Read only an explicit numeric liveness score from provider JSON."""
    if isinstance(value, dict):
        for key, item in value.items():
            if key.lower() in {"liveness_score", "livenessscore"} and isinstance(item, (int, float)):
                return float(item)
            found = _find_liveness_score(item)
            if found is not None:
                return found
    elif isinstance(value, list):
        for item in value:
            found = _find_liveness_score(item)
            if found is not None:
                return found
    return None


@app.get("/me")
def me(user: User = Depends(current_user)):
    return {"id": user.id, "email": user.email, "verified": user.verified, "created_at": user.created_at}


@app.get("/limits")
def account_limits(user: User = Depends(current_user), db: Session = Depends(db_session)):
    limit = monthly_payin_limit_kobo(user)
    used = monthly_payins_kobo(db, user.id)
    return {"tier": "verified" if user.verified else "unverified", "period": "calendar_month_utc",
            "currency": "NGN", "monthly_payin_limit": f"{Decimal(limit)/100:.2f}",
            "monthly_payins_used": f"{Decimal(used)/100:.2f}",
            "monthly_payins_remaining": f"{Decimal(max(0, limit-used))/100:.2f}",
            "beneficiary_transfers_enabled": user.verified}


@app.get("/notifications")
def list_notifications(user: User = Depends(current_user), limit: int = 50, db: Session = Depends(db_session)):
    limit = max(1, min(limit, 100))
    rows = db.scalars(select(Notification).where(Notification.user_id == user.id)
                      .order_by(Notification.created_at.desc()).limit(limit))
    return [{"id": row.id, "type": row.event_type, "title": row.title, "message": row.message,
             "read": row.read_at is not None, "email_status": row.email_status, "created_at": row.created_at}
            for row in rows]


@app.post("/notifications/{notification_id}/read", status_code=204)
def mark_notification_read(notification_id: int, user: User = Depends(current_user), db: Session = Depends(db_session)):
    row = db.scalar(select(Notification).where(Notification.id == notification_id, Notification.user_id == user.id))
    if not row:
        raise HTTPException(404, "Notification not found")
    row.read_at = utcnow()
    db.commit()


@app.post("/income-account", status_code=201)
def create_income_account(body: IncomeAccountIn, request: Request, user: User = Depends(current_user), db: Session = Depends(db_session)):
    enforce_rate_limit(db, request, "income-account", str(user.id), limit=5, period_seconds=3600)
    if not user.verified:
        raise HTTPException(403, "Complete KYC verification before creating an income account")
    identity_type = "Nin" if body.nin else "Bvn"
    if user.kyc_identity_type != identity_type or not user.kyc_identity_hash or not hmac.compare_digest(user.kyc_identity_hash, identity_digest(identity_type, body.nin or body.bvn)):
        raise HTTPException(403, "Use the same identity number that passed KYC")
    existing = db.scalar(select(IncomeAccount).where(IncomeAccount.user_id == user.id))
    if existing:
        return {"reference": existing.reference, "status": existing.status, "accounts": json.loads(existing.account_data)}
    ref = f"paysplit-user-{user.id}"
    if demo_mode():
        accounts = [{"bankName": "PaySplit Demo Bank", "accountNumber": "0000000000",
                     "accountName": body.account_name, "simulation": True}]
        account = IncomeAccount(user_id=user.id, hepaid_id=f"demo-income-{user.id}",
                                reference=f"demo-{ref}", account_data=json.dumps(accounts),
                                status="simulated")
        db.add(account)
        audit(db, user.id, "income_account_created", {"provider": "local_demo", "simulation": True})
        db.commit()
        return {"reference": account.reference, "status": "simulated", "provider": "local_demo",
                "provider_contacted": False, "accounts": accounts}
    result = hepaid_request("POST", "/virtual-accounts", idempotency_key=f"income-account-{user.id}", payload={
        "reference": ref,
        "customer": {"email": user.email, "name": body.account_name, "externalId": str(user.id)},
        "accountName": body.account_name,
        "currency": "NGN",
        "identity": {"type": identity_type, "number": body.nin or body.bvn},
        "metadata": {"paysplitUserId": str(user.id)},
    })
    accounts = result.get("accounts") or []
    if not result.get("id") or not accounts:
        raise HTTPException(502, "HePaid did not return an income account")
    account = IncomeAccount(user_id=user.id, hepaid_id=result["id"], reference=ref, account_data=json.dumps(accounts), status=result.get("status", "Pending"))
    db.add(account); audit(db, user.id, "income_account_created", {"provider": "hepaid", "reference": ref}); db.commit()
    return {"reference": ref, "status": account.status, "accounts": accounts}


@app.get("/income-account")
def get_income_account(user: User = Depends(current_user), db: Session = Depends(db_session)):
    account = db.scalar(select(IncomeAccount).where(IncomeAccount.user_id == user.id))
    if not account: raise HTTPException(404, "Income account not found")
    return {"reference": account.reference, "status": account.status, "accounts": json.loads(account.account_data)}


@app.post("/wallets", status_code=201)
def create_wallet(body: WalletIn, user: User = Depends(current_user), db: Session = Depends(db_session)):
    key = "" if demo_mode() else os.getenv("HEPAID_SECRET_KEY", "")
    if app_env() == "production" and not key:
        raise HTTPException(503, "HePaid sandbox/provider is not configured")
    provider_data = None
    if key:
        if not user.verified:
            raise HTTPException(403, "Complete KYC verification before creating a savings wallet")
        if not body.nin and not body.bvn:
            raise HTTPException(422, "Provide the verified NIN or BVN for the savings wallet")
        identity_type = "Nin" if body.nin else "Bvn"
        if user.kyc_identity_type != identity_type or not user.kyc_identity_hash or not hmac.compare_digest(user.kyc_identity_hash, identity_digest(identity_type, body.nin or body.bvn)):
            raise HTTPException(403, "Use the same identity number that passed KYC")
        wallet_hash = hashlib.sha256(f"{user.id}:{body.name}".encode()).hexdigest()[:16]
        provider_ref = f"psw-{user.id}-{wallet_hash}"
        existing = db.scalar(select(Wallet).where(Wallet.user_id == user.id, Wallet.provider_reference == provider_ref))
        if existing:
            return {"id": existing.id, "name": existing.name, "currency": existing.currency, "balance": f"{Decimal(existing.balance_kobo)/100:.2f}", "provider_status": existing.provider_status, "funding_accounts": json.loads(existing.account_data or "[]")}
        provider_data = hepaid_request("POST", "/wallets", idempotency_key=f"wallet-create-{user.id}-{wallet_hash}", payload={
            "reference": provider_ref,
            "customer": {"email": user.email, "name": body.name, "externalId": str(user.id)},
            "identity": {"type": "Nin" if body.nin else "Bvn", "number": body.nin or body.bvn},
            "accountName": body.name,
            "currency": "NGN",
            "metadata": {"paysplitUserId": str(user.id)},
        })
    w = Wallet(user_id=user.id, name=body.name,
               provider_reference=provider_data.get("reference") if provider_data else None,
               provider_id=provider_data.get("id") if provider_data else None,
               provider_status=provider_data.get("status") if provider_data else None,
               account_data=json.dumps((provider_data.get("fundingAccount") or {}).get("accounts", [])) if provider_data else None)
    db.add(w); db.commit(); db.refresh(w)
    audit(db, user.id, "wallet_created", {"id": w.id, "provider": "hepaid" if provider_data else "local"}); db.commit()
    return {"id": w.id, "name": w.name, "currency": w.currency, "balance": "0.00", "provider_status": w.provider_status, "funding_accounts": json.loads(w.account_data or "[]")}


@app.get("/wallets")
def list_wallets(user: User = Depends(current_user), db: Session = Depends(db_session)):
    return [{"id": w.id, "name": w.name, "currency": w.currency, "balance": f"{Decimal(w.balance_kobo)/100:.2f}", "provider_status": w.provider_status, "funding_accounts": json.loads(w.account_data or "[]")} for w in db.scalars(select(Wallet).where(Wallet.user_id == user.id))]


@app.patch("/wallets/{wallet_id}")
def update_wallet(wallet_id: int, body: WalletIn, user: User = Depends(current_user), db: Session = Depends(db_session)):
    w = owns(db, Wallet, wallet_id, user.id); w.name = body.name; db.commit()
    return {"id": w.id, "name": w.name, "currency": w.currency, "balance": f"{Decimal(w.balance_kobo)/100:.2f}"}


@app.delete("/wallets/{wallet_id}", status_code=204)
def delete_wallet(wallet_id: int, user: User = Depends(current_user), db: Session = Depends(db_session)):
    w = owns(db, Wallet, wallet_id, user.id)
    if w.balance_kobo or db.scalar(select(Rule).where(Rule.wallet_id == w.id)):
        raise HTTPException(409, "Wallet with a balance or active rules cannot be deleted")
    if w.provider_reference:
        hepaid_request("POST", f"/wallets/{w.provider_reference}/close", idempotency_key=f"wallet-close-{w.id}", payload={})
    db.delete(w); db.commit()


@app.post("/beneficiaries", status_code=201)
def create_beneficiary(body: BeneficiaryIn, user: User = Depends(current_user), db: Session = Depends(db_session)):
    b = Beneficiary(user_id=user.id, **body.model_dump()); db.add(b); db.commit(); db.refresh(b)
    audit(db, user.id, "beneficiary_created", {"id": b.id}); db.commit()
    return {"id": b.id, "name": b.name, "account_number": f"••••••{b.account_number[-4:]}", "bank_code": b.bank_code}


@app.get("/beneficiaries")
def list_beneficiaries(user: User = Depends(current_user), db: Session = Depends(db_session)):
    return [{"id": b.id, "name": b.name, "account_number": f"••••••{b.account_number[-4:]}", "bank_code": b.bank_code} for b in db.scalars(select(Beneficiary).where(Beneficiary.user_id == user.id))]


@app.patch("/beneficiaries/{beneficiary_id}")
def update_beneficiary(beneficiary_id: int, body: BeneficiaryIn, user: User = Depends(current_user), db: Session = Depends(db_session)):
    b = owns(db, Beneficiary, beneficiary_id, user.id)
    for key, value in body.model_dump().items(): setattr(b, key, value)
    audit(db, user.id, "beneficiary_updated", {"id": b.id}); db.commit()
    return {"id": b.id, "name": b.name, "account_number": f"••••••{b.account_number[-4:]}", "bank_code": b.bank_code}


@app.delete("/beneficiaries/{beneficiary_id}", status_code=204)
def delete_beneficiary(beneficiary_id: int, user: User = Depends(current_user), db: Session = Depends(db_session)):
    b = owns(db, Beneficiary, beneficiary_id, user.id)
    if db.scalar(select(Rule).where(Rule.beneficiary_id == b.id)):
        raise HTTPException(409, "Remove beneficiary from rules before deleting")
    db.delete(b); db.commit()


@app.post("/rules", status_code=201)
def create_rule(body: RuleIn, user: User = Depends(current_user), db: Session = Depends(db_session)):
    owns(db, Wallet, body.wallet_id, user.id)
    if body.beneficiary_id is not None: owns(db, Beneficiary, body.beneficiary_id, user.id)
    amount = int(body.amount * 100)  # fixed values are kobo; percentages are basis points
    r = Rule(user_id=user.id, amount=amount, **body.model_dump(exclude={"amount"})); db.add(r); db.commit(); db.refresh(r)
    return {"id": r.id, "wallet_id": r.wallet_id, "beneficiary_id": r.beneficiary_id, "kind": r.kind, "amount": str(body.amount), "enabled": r.enabled}


@app.get("/rules")
def list_rules(user: User = Depends(current_user), db: Session = Depends(db_session)):
    return [{"id": r.id, "wallet_id": r.wallet_id, "beneficiary_id": r.beneficiary_id, "kind": r.kind, "amount": f"{Decimal(r.amount)/100:.2f}", "enabled": r.enabled} for r in db.scalars(select(Rule).where(Rule.user_id == user.id))]


@app.patch("/rules/{rule_id}")
def update_rule(rule_id: int, body: RuleIn, user: User = Depends(current_user), db: Session = Depends(db_session)):
    r = owns(db, Rule, rule_id, user.id); owns(db, Wallet, body.wallet_id, user.id)
    if body.beneficiary_id is not None: owns(db, Beneficiary, body.beneficiary_id, user.id)
    r.wallet_id = body.wallet_id; r.beneficiary_id = body.beneficiary_id; r.kind = body.kind
    r.amount = int(body.amount * 100); r.enabled = body.enabled
    db.commit()
    return {"id": r.id, "wallet_id": r.wallet_id, "beneficiary_id": r.beneficiary_id, "kind": r.kind, "amount": str(body.amount), "enabled": r.enabled}


@app.delete("/rules/{rule_id}", status_code=204)
def delete_rule(rule_id: int, user: User = Depends(current_user), db: Session = Depends(db_session)):
    r = owns(db, Rule, rule_id, user.id); db.delete(r); db.commit()


def kobo(value: Decimal) -> int:
    return int((value * 100).quantize(Decimal("1"), rounding=ROUND_DOWN))


def perform_split(db: Session, user: User, amount: int, cycle_key: str, source_ref: str,
                  recorded_payin: Optional[LedgerEntry] = None):
    existing_payin = db.scalar(select(LedgerEntry).where(
        LedgerEntry.user_id == user.id, LedgerEntry.cycle_key == cycle_key,
        LedgerEntry.type == "payin"))
    existing_allocations = db.scalar(select(LedgerEntry.id).where(
        LedgerEntry.user_id == user.id, LedgerEntry.cycle_key == cycle_key,
        LedgerEntry.type.in_(("saving", "transfer"))).limit(1))
    if existing_payin:
        if recorded_payin is None or existing_payin.id != recorded_payin.id or existing_allocations:
            return {"cycle_key": cycle_key, "status": "already_processed"}
        payin = existing_payin
        amount = payin.amount_kobo
        source_ref = payin.provider_reference or source_ref
    else:
        if recorded_payin is not None:
            raise HTTPException(404, "Recorded salary not found")
        enforce_monthly_payin_limit(db, user, amount)
        payin = LedgerEntry(user_id=user.id, cycle_key=cycle_key,
                            idempotency_key=f"payin:{user.id}:{cycle_key}", type="payin",
                            amount_kobo=amount,
                            status="simulated" if demo_mode() else "completed",
                            provider_reference=source_ref,
                            description="Simulated salary pay-in" if demo_mode() else "Salary pay-in")
        db.add(payin)
        db.flush()
        post_journal(db, payin)
    rules = list(db.scalars(select(Rule).where(Rule.user_id == user.id, Rule.enabled == True)))
    pct = sum(r.amount for r in rules if r.kind == "percent")
    if pct > 10000:
        raise HTTPException(422, "Combined percentage rules cannot exceed 100%")
    allocations = [
        (r, r.amount if r.kind == "fixed" else int(
            (Decimal(amount) * Decimal(r.amount) / Decimal(10000))
            .quantize(Decimal("1"), rounding=ROUND_DOWN)))
        for r in rules
    ]
    total = sum(a for _, a in allocations)
    if total > amount:
        raise HTTPException(422, "Rules exceed this pay-in; no funds were moved")
    if any(a and r.beneficiary_id and a < 100 for r, a in allocations):
        raise HTTPException(422, "HePaid transfers must be at least 1 NGN")
    if any(a and r.beneficiary_id for r, a in allocations) and not user.verified:
        raise HTTPException(403, "KYC verification is required before beneficiary disbursements")
    if any(a and r.beneficiary_id is None and a < 100 and db.get(Wallet, r.wallet_id).provider_reference for r, a in allocations):
        raise HTTPException(422, "HePaid wallet credits must be at least 1 NGN")
    for rule, allocation in allocations:
        if allocation == 0: continue
        wallet = owns(db, Wallet, rule.wallet_id, user.id)
        entry = LedgerEntry(user_id=user.id, wallet_id=wallet.id, cycle_key=cycle_key, idempotency_key=f"split:{user.id}:{cycle_key}:{rule.id}", type="saving" if rule.beneficiary_id is None else "transfer", amount_kobo=allocation, status="pending", description=f"Split rule {rule.id}")
        db.add(entry)
        db.flush(); post_journal(db, entry)
        if demo_mode():
            entry.status = "simulated"
            if not rule.beneficiary_id:
                wallet.balance_kobo += allocation
        elif rule.beneficiary_id:
            # Submit after the webhook response; the worker uses this stable row key.
            entry.status = "awaiting_provider"
        else:
            if wallet.provider_reference:
                # Provider calls run after acknowledging webhooks; this entry's key makes retries safe.
                entry.status = "awaiting_provider"
            else:
                # Local development wallet mirror; outgoing transfers never inflate savings balances.
                wallet.balance_kobo += allocation
                entry.status = "completed"
    if demo_mode():
        payin.status = "simulated_processed"
    enqueue_cycle_jobs(db, user.id, cycle_key)
    provider_pending = (not demo_mode() and
                        any(a and (r.beneficiary_id or db.get(Wallet, r.wallet_id).provider_reference)
                            for r, a in allocations))
    split_status = "simulated" if demo_mode() else ("pending_provider" if provider_pending else "completed")
    if split_status in {"simulated", "completed"}:
        notify_split_if_complete(db, user, cycle_key)
    audit(db, user.id, "split_created", {"cycle_key": cycle_key, "income_kobo": amount, "allocated_kobo": total, "remainder_kobo": amount-total})
    db.commit()
    return {"cycle_key": cycle_key, "status": split_status,
            "simulation": demo_mode(), "provider_calls_made": False if demo_mode() else None,
            "income": f"{Decimal(amount)/100:.2f}",
            "allocated": f"{Decimal(total)/100:.2f}",
            "remainder": f"{Decimal(amount-total)/100:.2f}"}


@app.post("/payins/manual", status_code=202)
def manual_payin(body: PayIn, user: User = Depends(current_user), db: Session = Depends(db_session)):
    # Development/manual trigger only. Never accept client-authored pay-ins in production.
    if app_env() == "production":
        raise HTTPException(404, "Not found")
    if demo_mode():
        existing = db.scalar(select(LedgerEntry).where(
            LedgerEntry.user_id == user.id, LedgerEntry.cycle_key == body.cycle_key,
            LedgerEntry.type == "payin"))
        if existing:
            has_split = db.scalar(select(LedgerEntry.id).where(
                LedgerEntry.user_id == user.id, LedgerEntry.cycle_key == body.cycle_key,
                LedgerEntry.type.in_(("saving", "transfer"))).limit(1))
            return {"cycle_key": body.cycle_key,
                    "status": "already_processed" if has_split or existing.status == "simulated_processed" else "already_recorded",
                    "simulation": True, "provider_calls_made": False}
        amount = kobo(body.amount)
        enforce_monthly_payin_limit(db, user, amount)
        payin = LedgerEntry(user_id=user.id, cycle_key=body.cycle_key,
                            idempotency_key=f"payin:{user.id}:{body.cycle_key}",
                            type="payin", amount_kobo=amount, status="simulated",
                            provider_reference=body.provider_reference or f"demo:{body.cycle_key}",
                            description="Simulated salary received (DEMO_MODE)")
        db.add(payin)
        db.flush()
        post_journal(db, payin)
        audit(db, user.id, "demo_payin_recorded", {"cycle_key": body.cycle_key, "amount_kobo": amount})
        db.commit()
        return {"cycle_key": body.cycle_key, "status": "simulated_received",
                "simulation": True, "provider_calls_made": False,
                "income": f"{Decimal(amount)/100:.2f}"}
    result = perform_split(db, user, kobo(body.amount), body.cycle_key, body.provider_reference or f"manual:{body.cycle_key}")
    return result


@app.post("/webhooks/hepaid")
async def hepaid_webhook(request: Request, db: Session = Depends(db_session)):
    if demo_mode():
        raise HTTPException(404, "Provider webhooks are disabled in DEMO_MODE")
    raw = await request.body()
    secret = os.getenv("HEPAID_WEBHOOK_SECRET", "")
    signature = request.headers.get("HePaid-Signature", "")
    if not secret or not _check_hepaid_signature(raw, signature, secret):
        raise HTTPException(400, "Invalid HePaid webhook signature")
    try:
        event = json.loads(raw)
    except ValueError:
        raise HTTPException(400, "Invalid webhook body")
    event_id, event_type = event.get("id"), event.get("type")
    if not isinstance(event_id, str) or not isinstance(event_type, str):
        raise HTTPException(400, "Invalid webhook event")
    if db.scalar(select(WebhookEvent).where(WebhookEvent.event_id == event_id)):
        return {"received": True, "duplicate": True}
    data = event.get("data") or {}
    if event_type == "virtual_account.credited":
        va = data.get("virtualAccount") or {}
        txn = data.get("transaction") or {}
        account = db.scalar(select(IncomeAccount).where(IncomeAccount.hepaid_id == va.get("id")))
        if not account:
            raise HTTPException(404, "Income account not found")
        if txn.get("status") == "Succeeded" and txn.get("currency") == "NGN":
            gross = int(txn.get("amountPaid") or 0)
            fee = int(txn.get("fee") or 0)
            paid = gross - fee
            if paid <= 0: raise HTTPException(422, "Credited amount after fees must be positive")
            paid_at = txn.get("paidAt") or event.get("createdAt", "")
            month = paid_at[:7] if isinstance(paid_at, str) and len(paid_at) >= 7 else utcnow().strftime("%Y-%m")
            cycle_key = f"salary-{month}"
            user = db.get(User, account.user_id)
            if user:
                provider_txn_id = str(txn.get("id") or txn.get("reference"))
                already_seen = db.scalar(select(LedgerEntry).where(LedgerEntry.user_id == user.id, LedgerEntry.provider_reference == provider_txn_id))
                if not already_seen:
                    prior_cycle = db.scalar(select(LedgerEntry).where(LedgerEntry.user_id == user.id, LedgerEntry.cycle_key == cycle_key, LedgerEntry.type == "payin"))
                    if fee:
                        fee_entry = LedgerEntry(user_id=user.id, cycle_key=cycle_key, idempotency_key=f"provider-fee:{user.id}:{provider_txn_id}", type="provider_fee", amount_kobo=fee, status="completed", provider_reference=provider_txn_id, description="HePaid pay-in fee")
                        db.add(fee_entry); db.flush(); post_journal(db, fee_entry)
                    if prior_cycle:
                        # Additional credits in the same monthly pay cycle are retained and audited,
                        # but never trigger a second split.
                        enforce_monthly_payin_limit(db, user, paid)
                        extra_payin = LedgerEntry(user_id=user.id, cycle_key=cycle_key, idempotency_key=f"extra-payin:{user.id}:{provider_txn_id}", type="payin_unallocated", amount_kobo=paid, status="completed", provider_reference=provider_txn_id, description="Additional pay-in after cycle split")
                        db.add(extra_payin); db.flush(); post_journal(db, extra_payin)
                        audit(db, user.id, "payin_after_cycle_split", {"cycle_key": cycle_key, "amount_kobo": paid})
                        db.commit()
                    else:
                        perform_split(db, user, paid, cycle_key, provider_txn_id)
    elif event_type == "wallet.credited":
        provider_wallet = data.get("wallet") or {}
        txn = data.get("transaction") or {}
        wallet = db.scalar(select(Wallet).where(Wallet.provider_reference == provider_wallet.get("reference")))
        if wallet and txn.get("status") == "Succeeded" and txn.get("currency") == "NGN":
            net_amount = int(txn.get("amountPaid") or 0) - int(txn.get("fee") or 0)
            transaction_id = str(txn.get("id") or event_id)
            if net_amount > 0 and not db.scalar(select(LedgerEntry).where(LedgerEntry.idempotency_key == f"wallet-topup:{transaction_id}")):
                wallet.balance_kobo += net_amount
                topup = LedgerEntry(user_id=wallet.user_id, wallet_id=wallet.id, cycle_key=f"topup-{transaction_id}", idempotency_key=f"wallet-topup:{transaction_id}", type="wallet_topup", amount_kobo=net_amount, status="completed", provider_reference=transaction_id, description="HePaid savings wallet top-up")
                db.add(topup); db.flush(); post_journal(db, topup)
    elif event_type in {"transfer.succeeded", "transfer.failed", "transfer.reversed"}:
        ref = data.get("reference")
        entry = db.scalar(select(LedgerEntry).where(LedgerEntry.provider_reference == ref, LedgerEntry.type == "transfer"))
        if entry:
            terminal_status = {"transfer.succeeded": "completed", "transfer.failed": "failed", "transfer.reversed": "reversed"}[event_type]
            if entry.status not in {"completed", "failed", "reversed"} or (entry.status == "completed" and terminal_status == "reversed"):
                entry.status = terminal_status
            post_terminal_journal(db, entry)
            user = db.get(User, entry.user_id)
            if user and entry.status in {"failed", "reversed"}:
                notify(db, user, f"transfer:{entry.id}:{entry.status}", "transfer_failed", "PaySplit transfer failed",
                       f"A transfer in your {entry.cycle_key} split did not complete. Check your transactions for details.")
            elif user:
                notify_split_if_complete(db, user, entry.cycle_key)
    db.add(WebhookEvent(event_id=event_id, event_type=event_type)); db.commit()
    return {"received": True, "duplicate": False}


@app.post("/splits/{cycle_key}/run")
def run_split(cycle_key: str, user: User = Depends(current_user), db: Session = Depends(db_session)):
    payin = db.scalar(select(LedgerEntry).where(LedgerEntry.user_id == user.id, LedgerEntry.cycle_key == cycle_key, LedgerEntry.type == "payin"))
    if not payin: raise HTTPException(404, "No pay-in found for this cycle")
    if demo_mode():
        if payin.status == "simulated_processed":
            return {"cycle_key": cycle_key, "status": "already_processed",
                    "simulation": True, "provider_calls_made": False}
        if payin.status != "simulated":
            raise HTTPException(409, "Only locally simulated pay-ins can be split in DEMO_MODE")
        return perform_split(db, user, payin.amount_kobo, cycle_key,
                             payin.provider_reference or f"demo:{cycle_key}",
                             recorded_payin=payin)
    jobs = list(db.scalars(select(OutboxJob).where(OutboxJob.user_id == user.id, OutboxJob.cycle_key == cycle_key, OutboxJob.status == "dead")))
    if jobs:
        for job in jobs:
            job.status = "pending"; job.attempts = 0; job.available_at = utcnow(); job.last_error = None
        db.commit()
        return {"cycle_key": cycle_key, "status": "retry_queued"}
    return {"cycle_key": cycle_key, "status": "already_processed"}


@app.get("/transactions")
def transactions(user: User = Depends(current_user), limit: int = 100, db: Session = Depends(db_session)):
    limit = max(1, min(limit, 200))
    rows = db.scalars(select(LedgerEntry).where(LedgerEntry.user_id == user.id).order_by(LedgerEntry.created_at.desc()).limit(limit))
    return [{"id": r.id, "wallet_id": r.wallet_id, "cycle_key": r.cycle_key, "type": r.type, "amount": f"{Decimal(r.amount_kobo)/100:.2f}", "currency": "NGN", "status": r.status, "reference": r.provider_reference, "description": r.description, "created_at": r.created_at} for r in rows]


@app.get("/transactions/{transaction_id}/receipt")
def transaction_receipt(transaction_id: int, user: User = Depends(current_user), db: Session = Depends(db_session)):
    row = db.scalar(select(LedgerEntry).where(LedgerEntry.id == transaction_id, LedgerEntry.user_id == user.id))
    if not row: raise HTTPException(404, "Transaction not found")
    if row.status not in {"completed", "failed", "reversed", "simulated", "simulated_processed"}:
        raise HTTPException(409, "Receipt is available after the transaction reaches a final status")
    return {"receipt_number": f"PS-{row.id:010d}", "transaction_id": row.id, "type": row.type, "amount": f"{Decimal(row.amount_kobo)/100:.2f}", "currency": "NGN", "status": row.status, "reference": row.provider_reference, "description": row.description, "created_at": row.created_at}


@app.get("/ledger/journals")
def journal_history(user: User = Depends(current_user), limit: int = 100, db: Session = Depends(db_session)):
    limit = max(1, min(limit, 200))
    journals = list(db.scalars(select(Journal).where(Journal.user_id == user.id)
                               .order_by(Journal.created_at.desc()).limit(limit)))
    if not journals:
        return []
    posting_rows = db.scalars(select(JournalPosting).where(
        JournalPosting.journal_id.in_([journal.id for journal in journals]))
        .order_by(JournalPosting.journal_id, JournalPosting.line_number))
    by_journal: dict[int, list[JournalPosting]] = {}
    for posting in posting_rows:
        by_journal.setdefault(posting.journal_id, []).append(posting)
    result = []
    for journal in journals:
        lines = by_journal.get(journal.id, [])
        debits = sum(line.debit_kobo for line in lines)
        credits = sum(line.credit_kobo for line in lines)
        result.append({"id": journal.id, "transaction_id": journal.source_ledger_entry_id,
                       "stage": journal.stage, "cycle_key": journal.cycle_key,
                       "total_debits": f"{Decimal(debits)/100:.2f}",
                       "total_credits": f"{Decimal(credits)/100:.2f}", "balanced": debits == credits,
                       "created_at": journal.created_at,
                       "postings": [{"account": line.account_code,
                                     "debit": f"{Decimal(line.debit_kobo)/100:.2f}",
                                     "credit": f"{Decimal(line.credit_kobo)/100:.2f}"} for line in lines]})
    return result


@app.get("/statements")
def statement(user: User = Depends(current_user), db: Session = Depends(db_session)):
    rows = list(db.scalars(select(LedgerEntry).where(LedgerEntry.user_id == user.id).order_by(LedgerEntry.created_at)))
    credits = sum(r.amount_kobo for r in rows if r.type in ("payin", "payin_unallocated"))
    fees = sum(r.amount_kobo for r in rows if r.type == "provider_fee")
    allocations = sum(r.amount_kobo for r in rows if r.type in ("saving", "transfer") and r.status == "completed")
    simulated = sum(r.amount_kobo for r in rows if r.type in ("saving", "transfer") and r.status == "simulated")
    pending = sum(r.amount_kobo for r in rows if r.type in ("saving", "transfer") and r.status in ("pending", "processing", "awaiting_provider"))
    unallocated = max(0, credits - allocations - simulated - pending)
    return {"currency": "NGN", "net_payins": f"{Decimal(credits)/100:.2f}", "provider_fees": f"{Decimal(fees)/100:.2f}", "completed_allocations": f"{Decimal(allocations)/100:.2f}", "simulated_allocations": f"{Decimal(simulated)/100:.2f}", "pending_allocations": f"{Decimal(pending)/100:.2f}", "unallocated_balance": f"{Decimal(unallocated)/100:.2f}", "entries": len(rows), "transactions": [{"id": r.id, "type": r.type, "amount": f"{Decimal(r.amount_kobo)/100:.2f}", "status": r.status, "created_at": r.created_at} for r in rows]}


@app.get("/openapi.json", include_in_schema=False)
def openapi():
    return app.openapi()
