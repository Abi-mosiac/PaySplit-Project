from __future__ import annotations

import os
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path


TEST_DATABASE = Path(tempfile.gettempdir()) / f"paysplit-tests-{os.getpid()}.db"
os.environ.update({
    "DATABASE_URL": f"sqlite:///{TEST_DATABASE}",
    "APP_ENV": "development",
    "DEMO_MODE": "true",
    "JWT_SECRET": "unit-test-signing-secret-should-never-be-reused",
    "KYC_ID_PEPPER": "unit-test-identity-pepper-should-never-be-reused",
    "UNVERIFIED_MONTHLY_PAYIN_LIMIT_NGN": "1000000",
    "VERIFIED_MONTHLY_PAYIN_LIMIT_NGN": "10000000",
    "HEPAID_SECRET_KEY": "",
    "HEPAID_WEBHOOK_SECRET": "",
    "DOJAH_APP_ID": "",
    "DOJAH_SECRET_KEY": "",
    "SMTP_HOST": "",
    "SMTP_USERNAME": "",
    "SMTP_PASSWORD": "",
    "SMTP_FROM": "",
})

import httpx

from main import Base, EmailVerification, KycCase, LedgerEntry, RefreshSession, SessionLocal, User, engine
from main import app


class DemoWorkflowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        Base.metadata.drop_all(engine)
        Base.metadata.create_all(engine)
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
        self.client = httpx.AsyncClient(transport=transport, base_url="http://testserver")

    async def asyncTearDown(self):
        await self.client.aclose()
        Base.metadata.drop_all(engine)

    async def register_and_login(self, suffix: str):
        email = f"paysplit-{suffix}@example.com"
        password = "Assessment-Demo-Password-2026!"
        response = await self.client.post("/auth/signup", json={"email": email, "password": password})
        self.assertEqual(response.status_code, 201, response.text)
        signup = response.json()
        self.assertTrue(signup["email_verification_required"])
        self.assertNotIn("access_token", signup)
        mailbox = await self.client.get(f"/dev/mailbox/{email}")
        self.assertEqual(mailbox.status_code, 200, mailbox.text)
        token = mailbox.json()["verification_token"]
        verify = await self.client.post("/auth/email/verify", json={"token": token})
        self.assertEqual(verify.status_code, 200, verify.text)
        login = await self.client.post("/auth/login", json={"email": email, "password": password})
        self.assertEqual(login.status_code, 200, login.text)
        return email, password, login.json()

    async def run_demo_kyc(self, access_token: str):
        response = await self.client.post("/kyc/verify", headers={"Authorization": f"Bearer {access_token}"}, json={
            "nin": "00000000000", "selfie_image": "DEMO_ONLY_NOT_A_REAL_IMAGE_" + "x" * 100,
        })
        self.assertEqual(response.status_code, 202, response.text)
        result = response.json()
        self.assertEqual(result["verification_mode"], "simulated")
        self.assertFalse(result["provider_contacted"])
        cases = await self.client.get("/kyc/cases", headers={"Authorization": f"Bearer {access_token}"})
        self.assertEqual(cases.status_code, 200, cases.text)
        self.assertEqual(cases.json()[0]["verification_method"], "demo_simulated")
        return result

    async def test_complete_registration_refresh_kyc_and_salary_split(self):
        email, password, session = await self.register_and_login("full-flow")
        old_refresh = session["refresh_token"]
        rotated_response = await self.client.post("/auth/refresh", json={"refresh_token": old_refresh})
        self.assertEqual(rotated_response.status_code, 200, rotated_response.text)
        rotated = rotated_response.json()
        self.assertNotEqual(rotated["refresh_token"], old_refresh)
        access = rotated["access_token"]
        auth = {"Authorization": f"Bearer {access}"}

        kyc = await self.run_demo_kyc(access)
        self.assertTrue(kyc["verified"])

        mother = (await self.client.post("/beneficiaries", headers=auth, json={
            "name": "Mother", "account_number": "0000000001", "bank_code": "000",
        })).json()
        brother = (await self.client.post("/beneficiaries", headers=auth, json={
            "name": "Brother", "account_number": "0000000002", "bank_code": "000",
        })).json()
        wallets = []
        for name in ("10% destination", "Mother", "Brother", "Savings"):
            response = await self.client.post("/wallets", headers=auth, json={"name": name})
            self.assertEqual(response.status_code, 201, response.text)
            wallets.append(response.json())

        rules = [
            {"wallet_id": wallets[0]["id"], "kind": "percent", "amount": 10},
            {"wallet_id": wallets[1]["id"], "beneficiary_id": mother["id"], "kind": "fixed", "amount": 100000},
            {"wallet_id": wallets[2]["id"], "beneficiary_id": brother["id"], "kind": "fixed", "amount": 50000},
            {"wallet_id": wallets[3]["id"], "kind": "fixed", "amount": 200000},
        ]
        for rule in rules:
            created = await self.client.post("/rules", headers=auth, json=rule)
            self.assertEqual(created.status_code, 201, created.text)

        cycle_key = "assessment-salary-600000"
        payin = await self.client.post("/payins/manual", headers=auth, json={
            "amount": 600000, "cycle_key": cycle_key,
        })
        self.assertEqual(payin.status_code, 202, payin.text)
        self.assertEqual(payin.json()["status"], "simulated_received")
        before_run = await self.client.get("/transactions", headers=auth)
        self.assertEqual(len(before_run.json()), 1)

        split = await self.client.post(f"/splits/{cycle_key}/run", headers=auth)
        self.assertEqual(split.status_code, 200, split.text)
        result = split.json()
        self.assertEqual(result["status"], "simulated")
        self.assertEqual(Decimal(result["income"]), Decimal("600000.00"))
        self.assertEqual(Decimal(result["allocated"]), Decimal("410000.00"))
        self.assertEqual(Decimal(result["remainder"]), Decimal("190000.00"))
        self.assertFalse(result["provider_calls_made"])

        duplicate = await self.client.post(f"/splits/{cycle_key}/run", headers=auth)
        self.assertEqual(duplicate.json()["status"], "already_processed")
        duplicate_payin = await self.client.post("/payins/manual", headers=auth, json={
            "amount": 600000, "cycle_key": cycle_key,
        })
        self.assertEqual(duplicate_payin.json()["status"], "already_processed")

        statement = (await self.client.get("/statements", headers=auth)).json()
        self.assertEqual(Decimal(statement["simulated_allocations"]), Decimal("410000.00"))
        self.assertEqual(Decimal(statement["unallocated_balance"]), Decimal("190000.00"))
        transactions = (await self.client.get("/transactions", headers=auth)).json()
        self.assertEqual(len(transactions), 5)
        self.assertTrue(all(row["status"] in {"simulated", "simulated_processed"} for row in transactions))
        journal_response = await self.client.get("/ledger/journals", headers=auth)
        self.assertEqual(journal_response.status_code, 200)
        self.assertEqual(len(journal_response.json()), 5)
        self.assertTrue(all(row["balanced"] for row in journal_response.json()))
        balances = (await self.client.get("/wallets", headers=auth)).json()
        by_name = {row["name"]: Decimal(row["balance"]) for row in balances}
        self.assertEqual(by_name["10% destination"], Decimal("60000.00"))
        self.assertEqual(by_name["Savings"], Decimal("200000.00"))

        with SessionLocal() as db:
            self.assertEqual(db.query(User).filter_by(email=email).one().email_verified, True)
            self.assertEqual(db.query(EmailVerification).count(), 1)
            self.assertEqual(db.query(KycCase).one().verification_method, "demo_simulated")
            self.assertEqual(db.query(LedgerEntry).filter_by(cycle_key=cycle_key).count(), 5)
            self.assertEqual(db.query(RefreshSession).filter_by(revoked_at=None).count(), 1)

    async def test_refresh_token_reuse_revokes_token_family_and_logout_revokes_access(self):
        _, _, session = await self.register_and_login("refresh-reuse")
        old_refresh = session["refresh_token"]
        rotated = (await self.client.post("/auth/refresh", json={"refresh_token": old_refresh})).json()
        replay = await self.client.post("/auth/refresh", json={"refresh_token": old_refresh})
        self.assertEqual(replay.status_code, 401)
        family_replay = await self.client.post("/auth/refresh", json={"refresh_token": rotated["refresh_token"]})
        self.assertEqual(family_replay.status_code, 401)
        login = await self.client.post("/auth/login", json={
            "email": "paysplit-refresh-reuse@example.com", "password": "Assessment-Demo-Password-2026!",
        })
        access = login.json()["access_token"]
        logout = await self.client.post("/auth/logout", headers={"Authorization": f"Bearer {access}"})
        self.assertEqual(logout.status_code, 204)
        me = await self.client.get("/me", headers={"Authorization": f"Bearer {access}"})
        self.assertEqual(me.status_code, 401)

    async def test_users_cannot_access_each_others_wallets_beneficiaries_rules_or_transactions(self):
        _, _, owner_session = await self.register_and_login("owner")
        _, _, other_session = await self.register_and_login("other")
        owner_auth = {"Authorization": f"Bearer {owner_session['access_token']}"}
        other_auth = {"Authorization": f"Bearer {other_session['access_token']}"}
        owner_wallet = (await self.client.post("/wallets", headers=owner_auth, json={"name": "Owner wallet"})).json()
        owner_beneficiary = (await self.client.post("/beneficiaries", headers=owner_auth, json={
            "name": "Demo recipient", "account_number": "0000000003", "bank_code": "000",
        })).json()
        owner_rule = (await self.client.post("/rules", headers=owner_auth, json={
            "wallet_id": owner_wallet["id"], "kind": "fixed", "amount": 100,
        })).json()
        other_wallet = (await self.client.post("/wallets", headers=other_auth, json={"name": "Other wallet"})).json()

        self.assertEqual((await self.client.get("/wallets", headers=other_auth)).json(), [other_wallet])
        self.assertEqual((await self.client.get("/beneficiaries", headers=other_auth)).json(), [])
        self.assertEqual((await self.client.get("/rules", headers=other_auth)).json(), [])
        self.assertEqual((await self.client.get("/transactions", headers=other_auth)).json(), [])
        self.assertEqual((await self.client.patch(f"/wallets/{owner_wallet['id']}", headers=other_auth,
                                                  json={"name": "Stolen", "bvn": None, "nin": None})).status_code, 404)
        self.assertEqual((await self.client.patch(f"/beneficiaries/{owner_beneficiary['id']}", headers=other_auth,
                                                  json={"name": "Stolen", "account_number": "0000000004", "bank_code": "000"})).status_code, 404)
        self.assertEqual((await self.client.patch(f"/rules/{owner_rule['id']}", headers=other_auth,
                                                  json={"wallet_id": other_wallet["id"], "kind": "fixed", "amount": 100})).status_code, 404)

    async def test_overallocated_percent_rules_create_no_allocation_or_provider_jobs(self):
        _, _, session = await self.register_and_login("overallocated")
        auth = {"Authorization": f"Bearer {session['access_token']}"}
        await self.run_demo_kyc(session["access_token"])
        first_wallet = (await self.client.post("/wallets", headers=auth, json={"name": "Percent A"})).json()
        second_wallet = (await self.client.post("/wallets", headers=auth, json={"name": "Percent B"})).json()
        for wallet, percent in ((first_wallet, 80), (second_wallet, 30)):
            response = await self.client.post("/rules", headers=auth, json={
                "wallet_id": wallet["id"], "kind": "percent", "amount": percent,
            })
            self.assertEqual(response.status_code, 201, response.text)
        cycle = "overallocated-cycle"
        await self.client.post("/payins/manual", headers=auth, json={"amount": 100000, "cycle_key": cycle})
        split = await self.client.post(f"/splits/{cycle}/run", headers=auth)
        self.assertEqual(split.status_code, 422)
        transactions = (await self.client.get("/transactions", headers=auth)).json()
        self.assertEqual(len(transactions), 1)
        self.assertEqual(transactions[0]["type"], "payin")
        with SessionLocal() as db:
            self.assertEqual(db.query(LedgerEntry).filter_by(cycle_key=cycle).count(), 1)
            self.assertEqual(db.query(LedgerEntry).filter_by(cycle_key=cycle, type="transfer").count(), 0)

    async def test_demo_mailbox_requires_localhost_and_auth_is_required(self):
        unauthenticated = await self.client.get("/wallets")
        self.assertEqual(unauthenticated.status_code, 401)
        remote_transport = httpx.ASGITransport(app=app, client=("203.0.113.10", 12345))
        async with httpx.AsyncClient(transport=remote_transport, base_url="http://testserver") as remote:
            response = await remote.get("/dev/mailbox/missing@example.com")
        self.assertEqual(response.status_code, 404)


if __name__ == "__main__":
    unittest.main()
