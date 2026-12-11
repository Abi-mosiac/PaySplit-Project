# PaySplit API

Backend implementation for the PaySplit assessment. It uses FastAPI, SQLAlchemy, and SQLite by default. All monetary amounts are stored as integer kobo; API money values are decimal NGN strings. Swagger UI is available at `/docs`, the OpenAPI document at `/openapi.json`, and an importable [Postman collection](PaySplit.postman_collection.json) is included.

## Run locally

```sh
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# Set JWT_SECRET and KYC_ID_PEPPER to different random values of at least 32 characters.
alembic upgrade head
uvicorn main:app --reload --env-file .env
```

Run the durable provider worker in a second terminal using the same environment and database:

```sh
source .venv/bin/activate
python worker.py
```

For production, use PostgreSQL, set `APP_ENV=production`, use a secret manager for credentials, enforce HTTPS, and run behind a trusted proxy. Do not commit `.env` or provider credentials. `POST /payins/manual` is a local development trigger and is disabled when `APP_ENV=production`.

## Implemented API surface

- `POST /auth/signup`, `POST /auth/login`, `POST /auth/logout`, `POST /auth/password-reset/request`, `POST /auth/password-reset/confirm`, `GET /me`; signed short-lived bearer tokens with revocation, reset tokens stored as hashes, and PBKDF2 password hashes. Password reset email needs SMTP environment settings.
- Database-backed request limits apply to sign-up, sign-in, password reset, KYC, and income-account creation.
- `GET /limits` reports each user's verification tier and remaining calendar-month pay-in allowance. Defaults are 100,000 NGN for unverified users and 10,000,000 NGN for verified users; deployments can set `UNVERIFIED_MONTHLY_PAYIN_LIMIT_NGN` and `VERIFIED_MONTHLY_PAYIN_LIMIT_NGN`. These are configurable product defaults, not regulatory advice.
- `POST /wallets`, `GET /wallets`, `PATCH /wallets/{id}`, `DELETE /wallets/{id}`.
- `POST /beneficiaries`, `GET /beneficiaries`, `PATCH /beneficiaries/{id}`, `DELETE /beneficiaries/{id}`. Account numbers are masked in responses.
- `POST /rules`, `GET /rules`, `PATCH /rules/{id}`, `DELETE /rules/{id}`. Fixed rules use NGN amounts; percentage rules use percentages. Amounts are converted to kobo/basis points internally.
- `POST /income-account`, `GET /income-account` reserve and read a HePaid NGN virtual account. Creation requires an already KYC-verified user and a NIN/BVN for the gateway.
- `POST /payins/manual` (development only), `POST /splits/{cycle_key}/run`, `GET /transactions`, `GET /ledger/journals`, `GET /statements`.
- `GET /notifications` and `POST /notifications/{id}/read` expose user-scoped verification, split, and transfer alerts. SMTP email delivery uses the durable worker outbox when `SMTP_HOST`, `SMTP_USERNAME`, `SMTP_PASSWORD`, and `SMTP_FROM` are configured (587 with STARTTLS or 465 with TLS).
- `/kyc/verify` calls Dojah's BVN/NIN selfie-verification and liveness endpoints when sandbox credentials are configured. It only approves a clear selfie match plus a numeric liveness score of at least 65; uncertain responses remain unverified.
- `POST /webhooks/hepaid` verifies the raw-body HMAC signature and five-minute timestamp, de-duplicates event IDs, posts virtual-account credits, and updates transfer outcomes. Provider actions are written to a transactional outbox and processed by `worker.py`, with exponential retry and transfer status reconciliation.
- Alembic manages the initial schema and upgrades from the earlier local development schema.

## Example flow

1. Sign up and use the returned bearer token.
2. Complete `/kyc/verify` with a NIN or BVN and a selfie image.
3. Create a savings wallet and (for a transfer rule) a beneficiary. When HePaid is configured, the wallet request also needs the verified ID number; raw identity numbers are sent to HePaid but not stored locally.
4. Create rules with wallet IDs from the API.
5. Reserve an income account and simulate a transfer into its bank account in the HePaid test gateway. The signed `virtual_account.credited` event records the net credited amount (after provider fees) and calculates the user's monthly split.
6. In development only, `POST /payins/manual` with `{ "amount": 600000, "cycle_key": "salary-2026-12" }` can exercise split calculations. A repeated cycle key is idempotently acknowledged.
7. Read `/transactions`, `/wallets`, and `/statements`.

All protected routes require `Authorization: Bearer <access_token>`. Error responses use standard HTTP status codes with a `detail` field. IDs are scoped to the authenticated user. NGN values are decimal strings to avoid floating point rounding.

## Assessment status and production work required

This repository is not ready for a live-money deployment. HePaid's test virtual account, name-enquiry, transfer, wallet-credit, and signed webhook calls are implemented. The sandbox key in the assessment PDF returned HTTP 401 on a read-only product check. Dojah calls are wired, but no Dojah sandbox credentials are configured. Configure `HEPAID_SECRET_KEY`, `HEPAID_WEBHOOK_SECRET`, `HEPAID_BASE_URL`, `DOJAH_APP_ID`, `DOJAH_SECRET_KEY`, and `DOJAH_BASE_URL` as secrets/environment variables, then complete sandbox runs. Raw KYC IDs and selfie data are sent to providers but are not persisted; a keyed digest of the verified ID is stored to ensure the same ID is used for provider accounts.

- HePaid income-account and savings-wallet creation, wallet credits, signed event callbacks, idempotent transfer submission, durable outbox retries, and transfer status reconciliation are implemented. They still need an end-to-end sandbox run with configured credentials.
- Dojah KYC is synchronous (selfie verification plus liveness). Signed callbacks and persistent KYC case management are not implemented. Unverified beneficiaries are blocked at split time.
- Access sessions expire and logout revokes all active access tokens; refresh-token rotation is not implemented. Notifications are persisted in-app, and event emails are queued durably when SMTP is configured. SMTP delivery still needs a sandbox account test.
- Every pay-in and allocation now creates balanced debit/credit journal postings; provider payout success and failure append settlement or reversal postings. This is an auditable assessment ledger, not yet a full bank reconciliation or production accounting system.
- Provider-branded receipts and production deployment are outstanding.

No provider credential from the assessment PDF is copied into the repository. Set sandbox credentials through environment secrets. A live API URL and demo recording require a hosting account/project and end-to-end sandbox runs, so neither is claimed here.

## Tool-choice write-up

- **Python 3.12 + FastAPI:** typed request validation and generated OpenAPI make the separate web/mobile API easy to consume.
- **SQLAlchemy + Alembic:** portable persistence for SQLite/PostgreSQL with versioned schema changes.
- **Integer kobo + Decimal:** avoids binary floating-point errors in monetary calculations.
- **PBKDF2 + HMAC bearer tokens:** dependency-light local auth foundation; production should use a vetted JWT/session implementation, key rotation, rate limits, MFA policy, and refresh/revocation storage.
- **Docker:** portable packaging for a free container host. HePaid and Dojah are the selected sandbox providers; actual credentials and host configuration remain environment-specific.

## Deployment

The included Dockerfile runs the API and applies Alembic migrations. Deploy a second worker service from the same image with command `python worker.py`. Configure `DATABASE_URL` (use `postgresql+psycopg://...`), `JWT_SECRET`, `APP_ENV=production`, provider secrets, and SMTP settings as host secrets. A public HTTPS URL is required for HePaid webhooks. A hosting account and valid provider sandbox credentials are needed for deployment and end-to-end runs.
