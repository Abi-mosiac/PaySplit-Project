"""Durable provider-job worker. Run as a separate process beside the API."""
from __future__ import annotations

import logging
import os
import time
from datetime import timedelta

from dotenv import load_dotenv
from sqlalchemy import and_, or_, select, update

load_dotenv()

from config import validate_worker_environment
from main import LedgerEntry, Notification, OutboxJob, SessionLocal, User, dispatch_notification_email, dispatch_savings_credits, dispatch_transfers, notify, notify_split_if_complete, post_terminal_journal, reconcile_transfers, utcnow

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
logger = logging.getLogger("paysplit.worker")
POLL_SECONDS = float(os.getenv("WORKER_POLL_SECONDS", "2"))
MAX_ATTEMPTS = int(os.getenv("WORKER_MAX_ATTEMPTS", "12"))
STALE_LOCK = timedelta(minutes=2)


def claim_one():
    now = utcnow()
    stale_before = now - STALE_LOCK
    due = or_(
        and_(OutboxJob.status == "pending", OutboxJob.available_at <= now),
        and_(OutboxJob.status == "processing", OutboxJob.locked_at <= stale_before),
    )
    with SessionLocal.begin() as db:
        job_id = db.scalar(select(OutboxJob.id).where(due).order_by(OutboxJob.created_at).limit(1))
        if job_id is None:
            return None
        changed = db.execute(
            update(OutboxJob)
            .where(OutboxJob.id == job_id, due)
            .values(status="processing", locked_at=now, attempts=OutboxJob.attempts + 1)
        ).rowcount
        if changed != 1:
            return None
        job = db.get(OutboxJob, job_id)
        return {"id": job.id, "kind": job.kind, "user_id": job.user_id, "cycle_key": job.cycle_key,
                "attempts": job.attempts, "notification_id": job.notification_id,
                "email_to": job.email_to, "email_subject": job.email_subject, "email_body": job.email_body}


def process(job: dict):
    try:
        if job["kind"] == "transfer":
            ok = dispatch_transfers(job["user_id"], job["cycle_key"])
        elif job["kind"] == "saving":
            ok = dispatch_savings_credits(job["user_id"], job["cycle_key"])
        elif job["kind"] == "reconcile":
            ok = reconcile_transfers(job["user_id"], job["cycle_key"])
        elif job["kind"] == "email":
            ok = dispatch_notification_email(job)
        else:
            ok = False
        error = None if ok else "provider request failed"
    except Exception:
        logger.exception("Outbox job %s failed", job["id"])
        ok, error = False, "worker exception"

    with SessionLocal.begin() as db:
        row = db.get(OutboxJob, job["id"])
        if not row or row.status != "processing":
            return
        row.locked_at = None
        row.last_error = error
        if ok:
            row.status = "complete"
            if row.notification_id:
                notification = db.get(Notification, row.notification_id)
                if notification:
                    notification.email_status = "sent"
        elif row.attempts >= MAX_ATTEMPTS:
            row.status = "dead"
            if row.notification_id:
                notification = db.get(Notification, row.notification_id)
                if notification:
                    notification.email_status = "failed"
            if job["kind"] in {"saving", "transfer"}:
                failed_type = job["kind"]
                entries = db.scalars(select(LedgerEntry).where(
                    LedgerEntry.user_id == job["user_id"],
                    LedgerEntry.cycle_key == job["cycle_key"],
                    LedgerEntry.type == failed_type,
                    LedgerEntry.status == "awaiting_provider",
                ))
                user = db.get(User, job["user_id"])
                for entry in entries:
                    entry.status = "failed"
                    post_terminal_journal(db, entry)
                    if user:
                        notify(db, user, f"worker-failure:{entry.id}", "transfer_failed" if failed_type == "transfer" else "allocation_failed",
                               "PaySplit allocation failed", f"An allocation in your {entry.cycle_key} split could not be completed after retries.")
        else:
            row.status = "pending"
            row.available_at = utcnow() + timedelta(seconds=min(2 ** min(row.attempts, 8), 300))
        if ok and job["kind"] in {"saving", "transfer", "reconcile"}:
            user = db.get(User, job["user_id"])
            if user:
                notify_split_if_complete(db, user, job["cycle_key"])


def main():
    validate_worker_environment()
    logger.info("PaySplit outbox worker started")
    while True:
        job = claim_one()
        if job is None:
            time.sleep(POLL_SECONDS)
            continue
        logger.info("Processing outbox job %s (%s), attempt %s", job["id"], job["kind"], job["attempts"])
        process(job)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        logger.info("PaySplit outbox worker stopped")
