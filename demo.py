"""Repeatable local-only salary split walkthrough. Requires DEMO_MODE API."""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from decimal import Decimal


BASE_URL = os.getenv("PAYSPLIT_API_URL", "http://127.0.0.1:8000").rstrip("/")
PAUSE = max(0.0, float(os.getenv("PAYSPLIT_DEMO_PAUSE_SECONDS", "1")))


def request(method: str, path: str, body: dict | None = None, token: str | None = None):
    headers = {"Accept": "application/json"}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(BASE_URL + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as response:
            result = json.loads(response.read().decode()) if response.status != 204 else None
            return response.status, result
    except urllib.error.HTTPError as error:
        try:
            detail = json.loads(error.read().decode())
        except (ValueError, OSError):
            detail = {"detail": error.reason}
        raise RuntimeError(f"{method} {path} returned HTTP {error.code}: {detail}") from error
    except OSError as error:
        raise RuntimeError(f"Could not reach {BASE_URL}. Start the demo API first.") from error


def show(step: str, method: str, path: str, summary: str):
    print(f"\n{step}\n  {method} {path}\n  {summary}", flush=True)
    if PAUSE:
        time.sleep(PAUSE)


def main():
    run_id = uuid.uuid4().hex[:8]
    email = f"paysplit-demo-{run_id}@example.com"
    password = f"Demo-{uuid.uuid4().hex[:20]}!"
    cycle_key = f"demo-salary-{datetime.now(timezone.utc):%Y%m}-{run_id}"

    print("PaySplit assessment demo | local DEMO_MODE", flush=True)
    print(f"API: {BASE_URL}", flush=True)
    print("All provider-dependent outcomes are simulated. No external service or real money is used.", flush=True)

    status, health = request("GET", "/health")
    show("1/12 · API health", "GET", "/health", f"HTTP {status} · {health['status']}")

    status, signup = request("POST", "/auth/signup", {"email": email, "password": password})
    if not signup.get("email_verification_required"):
        raise RuntimeError("API is not running with DEMO_MODE=true")
    show("2/12 · Register user", "POST", "/auth/signup",
         f"HTTP {status} · email verification required · user ID {signup['user']['id']}")

    mailbox_path = "/dev/mailbox/" + urllib.parse.quote(email, safe="")
    _, email_message = request("GET", mailbox_path)
    verified = request("POST", "/auth/email/verify", {"token": email_message["verification_token"]})[1]
    if not verified.get("email_verified"):
        raise RuntimeError("Local demo email verification did not complete")
    show("3/12 · Verify email", "GET /dev/mailbox · POST /auth/email/verify",
         "", "Development-only mailbox token accepted; no SMTP email was sent.")

    status, session = request("POST", "/auth/login", {"email": email, "password": password})
    token = session["access_token"]
    old_refresh_token = session["refresh_token"]
    show("4/12 · Log in", "POST", "/auth/login", f"HTTP {status} · bearer token issued (value hidden)")

    status, refreshed = request("POST", "/auth/refresh", {"refresh_token": old_refresh_token})
    if refreshed["refresh_token"] == old_refresh_token:
        raise RuntimeError("Refresh token did not rotate")
    token = refreshed["access_token"]
    show("5/12 · Rotate session", "POST", "/auth/refresh",
         f"HTTP {status} · old refresh token rotated; token values hidden")

    status, kyc = request("POST", "/kyc/verify", {
        "nin": "00000000000",
        "selfie_image": "DEMO_ONLY_NOT_A_REAL_IMAGE_" + "x" * 100,
    }, token)
    if kyc.get("verification_mode") != "simulated" or kyc.get("provider_contacted"):
        raise RuntimeError("KYC result was not clearly marked as a local simulation")
    show("6/12 · Submit KYC demo data", "POST", "/kyc/verify",
         "Simulated verification; Dojah was not contacted and this is not real identity verification.")

    _, mother = request("POST", "/beneficiaries", {
        "name": "Mother", "account_number": "0000000001", "bank_code": "000",
    }, token)
    _, brother = request("POST", "/beneficiaries", {
        "name": "Brother", "account_number": "0000000002", "bank_code": "000",
    }, token)
    show("7/12 · Add demo beneficiaries", "POST", "/beneficiaries",
         "Mother and Brother use synthetic account numbers; no bank lookup is made.")

    destinations = []
    for name in ("10% destination", "Mother transfer", "Brother transfer", "Savings"):
        _, wallet = request("POST", "/wallets", {"name": name}, token)
        destinations.append(wallet)
    show("8/12 · Create destinations", "POST", "/wallets",
         f"Created {len(destinations)} local demo destinations.")

    rules = [
        {"wallet_id": destinations[0]["id"], "kind": "percent", "amount": 10},
        {"wallet_id": destinations[1]["id"], "beneficiary_id": mother["id"], "kind": "fixed", "amount": 100000},
        {"wallet_id": destinations[2]["id"], "beneficiary_id": brother["id"], "kind": "fixed", "amount": 50000},
        {"wallet_id": destinations[3]["id"], "kind": "fixed", "amount": 200000},
    ]
    for rule in rules:
        request("POST", "/rules", rule, token)
    show("9/12 · Create split rules", "POST", "/rules",
         "10% + ₦100,000 Mother + ₦50,000 Brother + ₦200,000 Savings")

    status, payin = request("POST", "/payins/manual", {
        "amount": 600000, "cycle_key": cycle_key,
    }, token)
    show("10/12 · Record salary", "POST", "/payins/manual",
         f"HTTP {status} · ₦{payin['income']} received in the local simulation; split not yet run")

    split_path = f"/splits/{urllib.parse.quote(cycle_key, safe='')}/run"
    status, split = request("POST", split_path, token=token)
    if (Decimal(split["allocated"]) != Decimal("410000.00") or
            Decimal(split["remainder"]) != Decimal("190000.00") or
            split.get("status") != "simulated"):
        raise RuntimeError(f"Unexpected split result: {split}")
    show("11/12 · Execute salary rules", "POST", f"/splits/{cycle_key}/run",
         f"HTTP {status} · ₦{split['allocated']} allocated · ₦{split['remainder']} remains · simulated")

    duplicate = request("POST", split_path, token=token)[1]
    if duplicate.get("status") != "already_processed":
        raise RuntimeError("Duplicate salary cycle was not rejected")
    _, balances = request("GET", "/wallets", token=token)
    _, statement = request("GET", "/statements", token=token)
    _, transactions = request("GET", "/transactions", token=token)
    _, journals = request("GET", "/ledger/journals", token=token)
    if Decimal(statement["unallocated_balance"]) != Decimal("190000.00"):
        raise RuntimeError(f"Unexpected remaining salary: {statement['unallocated_balance']}")
    if any(not journal["balanced"] for journal in journals):
        raise RuntimeError("An unbalanced journal was returned")
    if any(row["status"] not in {"simulated", "simulated_processed"} for row in transactions):
        raise RuntimeError("A demo transaction has a status that is not clearly simulated")
    if Decimal(statement["simulated_allocations"]) != Decimal("410000.00"):
        raise RuntimeError(f"Unexpected simulated allocation total: {statement['simulated_allocations']}")
    balance_summary = ", ".join(f"{wallet['name']} ₦{wallet['balance']}" for wallet in balances)
    show("12/12 · Inspect records and duplicate protection", "GET", "/transactions · /statements · /ledger/journals",
         f"duplicate={duplicate['status']} · remaining ₦{statement['unallocated_balance']} · "
         f"simulated allocations ₦{statement['simulated_allocations']} · "
         f"wallets: {balance_summary} · "
         f"journals balanced {sum(j['balanced'] for j in journals)}/{len(journals)} · "
         f"transactions {len(transactions)}")

    print("\nDemo complete. Simulated KYC, pay-in, and transfers only; no provider calls or real money movement.", flush=True)


if __name__ == "__main__":
    main()
