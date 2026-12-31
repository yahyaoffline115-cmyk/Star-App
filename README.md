# Star

A payments ledger that checks every card payment for fraud before any money moves.

Star scores each payment with a model trained on 284,807 real card transactions and checks it against fraud rules you can edit. Safe payments post to a double-entry ledger in milliseconds. Risky ones are held for a person to approve or reject, and no money moves until they decide. Refunds and chargebacks send money back without ever editing history, and every change reaches the merchant as a signed webhook. A live dashboard shows all of it, along with proof that the books still balance.

## What it does

- **Scores every payment** with LightGBM and explains each score with its top four reasons (SHAP values).
- **Keeps a double-entry ledger.** Every posted transfer writes entries that sum to zero, and every balance always equals the sum of its entries.
- **Holds risky payments for review.** A held payment moves no money until someone approves it.
- **Lets you write fraud rules.** Rules like "review anything over $2,000" or "block very risky payments over $500" run next to the model. Block wins, then allow, then review, and each payment records the rule that decided it.
- **Handles refunds and chargebacks.** Money goes back as new transfers, never as edits. Refunds can be partial, and together they can never return more than the payment was for, even when several race each other. Frauds that get through come back as chargebacks with a fee, so every miss has a dollar cost.
- **Sends webhooks that don't get lost.** Each change writes its event in the same database transaction as the money movement (a transactional outbox). A relay signs each delivery with HMAC-SHA256, retries failures with exponential backoff, and merchants ignore repeats.
- **Is safe to retry.** Each payment carries an idempotency key. A client that retries gets the original result back and is never charged twice. Reusing a key for a different payment is refused with 409.
- **Stays correct under load.** Account rows are locked in a fixed order, so concurrent payments can't overdraw an account or deadlock. A built-in stress test fires 1,000 payments at once with duplicate retries mixed in, then checks the books.
- **Is tested with random sequences.** Hypothesis plays out thousands of random payments, retries, reviews, refunds and chargebacks, and checks the books after every step.
- **Streams everything live** to a React dashboard over server-sent events.

## How it works

```mermaid
flowchart LR
  C[Client or live replay] -->|POST /v1/payments<br/>Idempotency-Key| A[FastAPI]
  A --> S[Fraud score<br/>LightGBM + SHAP]
  S --> RU{Fraud rules}
  RU -->|block| D[Declined]
  RU -->|allow, or score below the line| P[Post to ledger]
  RU -->|review, or score at or above the line| H[Hold for review]
  H -->|approve| P
  H -->|reject| R[Rejected, nothing moves]
  P -->|entries + outbox event,<br/>one transaction| DB[(Postgres)]
  DB --> WH[Webhook relay<br/>signed, retried] --> M[Merchant servers]
  A -->|server-sent events| W[React dashboard]
```

### Ledger

- Three tables: `accounts`, `transfers` and `entries`. A posted transfer writes one negative entry for the payer and one positive entry for the payee.
- Money from outside (customer top-ups) comes from a `world` account, so the sum of every entry in the database is always exactly zero.
- `GET /v1/ledger/check` proves it: all entries sum to zero, each transfer's entries sum to zero, every balance matches its entries, and no customer is below zero.
- **Locking.** On Postgres, a transfer locks both account rows with `SELECT … FOR NO KEY UPDATE`, always in sorted id order, so two transfers can never end up waiting on each other forever. It uses `FOR NO KEY UPDATE` rather than `FOR UPDATE` because inserting an entry takes a `KEY SHARE` lock on the account it references (the foreign key). `FOR UPDATE` conflicts with that lock and deadlocked under load in testing. On SQLite, each transaction takes the write lock up front (`BEGIN IMMEDIATE`).
- **Idempotency.** Keys are unique, and each transfer stores a hash of its request. Same key and same request returns the original result with `Idempotent-Replayed: true`. Same key with a different request returns 409. When two identical requests race, the unique index lets one win and the other returns the winner's result.

### Fraud rules

- A rule is up to three conditions on the amount, risk score, hour of day or merchant, plus an action: block (decline it), allow (post it even if the model would hold it) or review (hold it for a person).
- When several rules match, block wins, then allow, then review. When none match, the score and the review threshold decide.
- Each payment stores the rule that decided it, so the dashboard can say "Blocked by the rule …" and count how many payments each rule decided.

### Refunds and chargebacks

- A refund is a new transfer from the merchant back to the customer. The original payment is never changed.
- Before refunding, Star locks the payment's row and checks what's left, so refunds racing each other can never return more than the payment was for. `GET /v1/ledger/check` verifies this for every payment.
- A payment the dataset marks as fraud that still posts (the model missed it, a rule allowed it, or a reviewer approved it) comes back as a chargeback, plus a $15 fee for the merchant. In real life that takes weeks; the sandbox waits 30 seconds.
- Merchants can go below zero after chargebacks, because they owe the platform, as with real card processors. Customers never can.

### Webhooks

- Every state change writes an event row in the same transaction as its ledger entries (a transactional outbox). There is never a payment without its event, or an event for a change that rolled back.
- A relay turns each event into a delivery per merchant endpoint, claims due deliveries with `FOR UPDATE SKIP LOCKED` on Postgres (so several relays could share the work), signs them the way Stripe does (`Star-Signature: t=…,v1=HMAC-SHA256(secret, "t.body")`) and POSTs them.
- Failures retry with exponential backoff and jitter: about 2, 4, 8 seconds and so on, capped at 60. After 8 attempts a delivery is marked dead.
- Delivery is at least once. The demo merchant servers at `/demo/merchants/{id}/webhooks` check the signature and timestamp and ignore event ids they've already handled. The dashboard can switch them to flaky or down to show the retries.

### Fraud model

- **Data:** the [Credit Card Fraud Detection](https://www.kaggle.com/datasets/mlg-ulb/creditcardfraud) dataset from Worldline and the Machine Learning Group at ULB. It has 284,807 transactions by European cardholders over two days in September 2013, and 492 of them (0.17%) are fraud. The bank anonymized most fields into 28 numeric signals, V1 to V28.
- **Features:** V1 to V28, the amount, and the hour of day.
- **Split by time, not at random:** the first 70% of transactions train the model, the next 15% pick the threshold, and the last 15% are the test set. The model is always judged on payments that happened after the ones it learned from, like it would be in production.
- **Model:** LightGBM, compared against a logistic regression baseline.
- **Threshold:** chosen on the validation set (best F1). Every reported number comes from the untouched test set.
- **Reasons:** each score comes with per-feature SHAP contributions from LightGBM, and the dashboard shows the top four.
### Results on the held-out test set

The test set is the last 15% of the timeline: 42,722 transactions, 52 of them fraud. Nothing in it was used for training or for picking the threshold.

| | LightGBM | Logistic regression (baseline) |
| --- | --- | --- |
| Precision-recall AUC | **0.737** | 0.717 |
| ROC AUC | 0.956 | **0.978** |
| Fraud caught (recall) | **73%** (38 of 52) | 63% (33 of 52) |
| Flags that were really fraud (precision) | 78% | **94%** |
| Normal payments flagged | 11 of 42,670 (0.03%) | **2** of 42,670 |
| Fraud dollars caught | **61%** | 50% |

LightGBM catches more fraud and more of the money; the baseline raises fewer false alarms. With only 52 frauds in the test set, these numbers can move several points from one time window to another, so treat the gap as a trade-off rather than a clear win. Precision-recall AUC is the headline number because fraud is 0.17% of transactions, where accuracy is meaningless (calling everything normal would be 99.8% accurate).

- **Live replay:** the server replays held-out test transactions (every test fraud plus 6,000 normal payments) as live traffic, arriving at random intervals. Each one is given a made-up customer and merchant. The real labels are known, so the dashboard shows when the model was right and when it was wrong.

### Dashboard

- React 18, Vite and framer-motion.
- During a stress test, events arrive by the hundreds per second. They are buffered and applied once per animation frame, so React renders at most 60 times a second however fast the server is.
- The risk chart is a canvas redrawn every frame from a ref, with pre-rendered glow sprites instead of canvas shadows.
- Motion is reduced for people who ask for it in their system settings.

## API

| Method | Path | What it does |
| --- | --- | --- |
| `POST` | `/v1/payments` | Score a card payment, then post it, hold it or decline it. Needs an `Idempotency-Key` header. |
| `POST` | `/v1/transfers/{id}/approve` | Approve a held payment. Money moves now. |
| `POST` | `/v1/transfers/{id}/reject` | Reject a held payment. Nothing moves. |
| `GET` | `/v1/transfers/{id}` | One transfer with its score and reasons. A card payment also lists its refunds and chargebacks. |
| `POST` | `/v1/payments/{id}/refund` | Refund all or part of a posted payment. Needs an `Idempotency-Key` header. |
| `GET` | `/v1/rules` | Fraud rules, with how many payments each one decided. |
| `POST` | `/v1/rules` | Add a rule (sandbox only). |
| `PATCH` | `/v1/rules/{id}` | Turn a rule on or off (sandbox only). |
| `DELETE` | `/v1/rules/{id}` | Delete a rule (sandbox only). |
| `GET` | `/v1/webhooks` | Delivery counts and the latest deliveries. |
| `PATCH` | `/v1/webhooks` | Make the demo merchant servers up, flaky or down (sandbox only). |
| `GET` | `/v1/accounts` | All accounts and balances. |
| `GET` | `/v1/ledger/check` | Prove the books balance. |
| `GET` | `/v1/model` | Model card: test metrics, baseline, feature importance. |
| `GET` | `/v1/overview` | Everything the dashboard needs on first load. |
| `GET` | `/v1/stream` | Live events (server-sent events). |
| `POST` | `/v1/simulate` | Send one held-out transaction through Star, a known fraud or a normal one. |
| `POST` | `/v1/simulate/retry` | Resend the last payment with the same key, like a flaky client. |
| `POST` | `/v1/stress` | Fire up to 2,000 payments at once with retries mixed in, then check the books. |
| `PATCH` | `/v1/settings` | Change the review threshold or pause the replay (sandbox only). |
| `POST` | `/v1/reset` | Start the sandbox over with fresh accounts (sandbox only). |

A payment looks like this. `features` holds the 30 model inputs.

```json
{
  "from_account": "c_amina",
  "to_account": "m_coffee",
  "amount_cents": 450,
  "features": { "V1": -1.36, "V2": -0.07, "…": "…", "Amount": 4.5, "Hour": 9.2 }
}
```

## Run it locally

Backend (Python 3.13):

```bash
cd backend
python3.13 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
uvicorn app.main:app --reload        # http://localhost:8000
```

The server loads the trained model from `backend/model`. To train it, download `creditcard.csv` from Kaggle into `data/` (the dataset is not in this repo), then run:

```bash
python ml/train.py --data ../data/creditcard.csv
```

Dashboard:

```bash
cd frontend
npm install
npm run dev                          # http://localhost:5173
```

Or run `npm run build`, and the API serves the built dashboard at http://localhost:8000.

## Tests

```bash
cd backend
python -m pytest -q
STAR_TEST_DATABASE_URL=postgresql://user@localhost/star_test python -m pytest -q   # same tests on Postgres
```

The tests cover double-entry balance, idempotent retries, key conflicts, declines for missing funds, the review flow, 600 concurrent transfers across 16 threads with duplicate keys mixed in, rules and their precedence, partial refunds and chargebacks, 30 refunds racing on one payment, the outbox, webhook signatures, retries, dead deliveries and ignored repeats, the stress test, and the API. They use a small stand-in model trained on generated data, which is built on the first run. GitHub Actions runs them on SQLite and on Postgres 16 for every push.

`tests/test_properties.py` is a Hypothesis state machine. It plays out random sequences of payments, retries, reused keys, reviews, refunds, chargebacks, top-ups, rule changes and threshold changes. After every step it checks that the books balance, that every balance matches a simple model of what it should be, that refunds never exceed their payment, and that each change wrote exactly one event. CI runs 40 sequences of up to 30 steps on each database, and a longer run of 500 sequences of up to 50 steps passed too. Set `STAR_PROPERTY_EXAMPLES` and `STAR_PROPERTY_STEPS` to search longer.

## Deploy

Star runs as one free web service on [Render](https://render.com). The API serves the dashboard from the same address, so there is nothing else to host.

1. On Render, choose **New → Blueprint** and pick this repo. Render reads `render.yaml`.
2. Click **Apply**. The build installs the API, builds the dashboard and starts the server.

If `backend/model` has no trained model yet, the build trains a stand-in on generated data, and the dashboard labels it as fake data.

The free plan's disk is temporary, so the demo uses SQLite and starts fresh whenever the server wakes up. To keep data, set `DATABASE_URL` to a Postgres connection string, for example from a free [Neon](https://neon.tech) database.

| Variable | Default | Meaning |
| --- | --- | --- |
| `DATABASE_URL` | SQLite file `backend/star.db` | Postgres connection string, to keep data. |
| `MODEL_DIR` | `backend/model` | Trained model, metrics and replay set. |
| `WEB_DIR` | `frontend/dist` | The built dashboard, served at `/` when it exists. |
| `CORS_ORIGINS` | `http://localhost:5173` | Comma-separated sites allowed to call the API from another address. |
| `REPLAY` | `on` | Replay held-out transactions as live traffic. |
| `REPLAY_PER_SECOND` | `1.2` | Average replayed payments per second. |
| `SANDBOX` | `on` | Allow threshold changes and resets from the dashboard. |
| `MAX_PAYMENTS` | `50000` | The sandbox starts over after this many payments. `0` turns this off. |
| `CHARGEBACK_AFTER_SECONDS` | `30` | How long a fraud that got through takes to come back as a chargeback. |
| `CHARGEBACK_FEE_CENTS` | `1500` | The fee a merchant pays for each chargeback. |
| `WEBHOOKS` | `on` | Run the webhook relay. |
| `WEBHOOK_BASE_URL` | `http://127.0.0.1:$PORT` | Where the demo merchant endpoints live. |

Live traffic only flows while someone has the dashboard open, so an idle server writes nothing. The free plan sleeps when idle, so the first visit can take up to a minute.

## Limits

- V1 to V28 are anonymized, so the reasons name signals like "Signal V14" instead of something readable like "new device".
- The data covers two days in 2013. Fraud patterns change, so a real system would retrain on fresh data regularly.
- Only the transaction features and fraud labels are real. Customers, merchants and balances in the sandbox are made up.

## Data and credit

The dataset was collected and analyzed by Worldline and the Machine Learning Group at ULB (Université Libre de Bruxelles) and is published on [Kaggle](https://www.kaggle.com/datasets/mlg-ulb/creditcardfraud). The full CSV is not in this repo. Training writes `backend/model/replay.csv`, a sample of held-out test transactions used for the live replay.

Andrea Dal Pozzolo, Olivier Caelen, Reid A. Johnson and Gianluca Bontempi. *Calibrating Probability with Undersampling for Unbalanced Classification.* In Symposium on Computational Intelligence and Data Mining (CIDM), IEEE, 2015.
