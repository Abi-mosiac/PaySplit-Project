# PaySplit demo walkthrough

This is a presenter-led, 3–4 minute local demo of the API's core split flow. It uses a disposable SQLite database and a simulated salary pay-in. It does not call HePaid or Dojah and does not move real money.

## Start the API

In terminal 1, from the project directory:

```sh
set -a
source .env
set +a
export DATABASE_URL=sqlite:///./paysplit-demo.db
.venv/bin/alembic upgrade head
.venv/bin/uvicorn main:app --host 127.0.0.1 --port 8001
```

Open `http://127.0.0.1:8001/docs` to show the generated OpenAPI contract.

## Run the demo

In terminal 2, use the same database setting:

```sh
set -a
source .env
set +a
export DATABASE_URL=sqlite:///./paysplit-demo.db
PAYSPLIT_API_URL=http://127.0.0.1:8001 PAYSPLIT_DEMO_PAUSE_SECONDS=3 .venv/bin/python demo.py
```

The script creates a unique demo user, three savings wallets, and these rules for a ₦60,000 simulated salary:

- 10% to savings: ₦6,000
- ₦10,000 fixed savings
- ₦20,000 fixed savings
- ₦24,000 remains unallocated

It then retries the same cycle to show idempotency and reads back wallet balances, the statement, balanced debit/credit journals, and the split notification. The account stays in the disposable `paysplit-demo.db`; remove that file after the walkthrough if you no longer need it.

## Presenter timing

- **0:00–0:30:** Introduce PaySplit and show `/docs` and `/health`.
- **0:30–1:10:** Run the demo through signup and explain that the unverified tier has a configurable monthly allowance.
- **1:10–1:50:** Show the three savings destinations and fixed/percentage rules.
- **1:50–2:35:** Explain the ₦60,000 simulated pay-in and how the API allocates ₦36,000 while keeping ₦24,000 unallocated.
- **2:35–3:15:** Show that a repeated cycle is acknowledged without splitting again; inspect wallet balances, statement, journals, and notification.
- **3:15–3:45:** Close with the provider boundary: live KYC and bank transfers need valid sandbox credentials and were not part of this local simulation.
