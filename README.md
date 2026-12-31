# Star

A payments ledger that checks every card payment for fraud before any money moves.

Star scores each payment with a model trained on 284,807 real card transactions. Safe payments post to a double-entry ledger in milliseconds. Risky ones are held for a person to approve or reject, and no money moves until they decide. A live dashboard shows every payment, the reasons behind each score, and proof that the books still balance.

## What it does

- **Scores every payment** with LightGBM and explains each score with its top four reasons (SHAP values).
- **Keeps a double-entry ledger.** Every posted transfer writes entries that sum to zero, and every balance always equals the sum of its entries.
- **Holds risky payments for review.** A held payment moves no money until someone approves it.
- **Is safe to retry.** Each payment carries an idempotency key. A client that retries gets the original result back and is never charged twice. Reusing a key for a different payment is refused with 409.
- **Stays correct under load.** Account rows are locked in a fixed order, so concurrent payments can't overdraw an account or deadlock. A built-in stress test fires 1,000 payments at once with duplicate retries mixed in, then checks the books.
- **Streams everything live** to a React dashboard over server-sent events.

## How it works

```mermaid
flowchart LR
  C[Client or live replay] -->|POST /v1/payments<br/>Idempotency-Key| A[FastAPI]
  A --> S[Fraud score<br/>LightGBM + SHAP]
  S -->|below threshold| P[Post to ledger]
  S -->|at or above threshold| H[Hold for review]
  H -->|approve| P
  H -->|reject| R[Rejected, nothing moves]
  P --> DB[(Postgres)]
  A -->|server-sent events| W[React dashboard]
```

### Ledger

- Three tables: `accounts`, `transfers` and `entries`. A posted transfer writes one negative entry for the payer and one positive entry for the payee.
- Money from outside (customer top-ups) comes from a `world` account, so the sum of every entry in the database is always exactly zero.
- `GET /v1/ledger/check` proves it: all entries sum to zero, each transfer's entries sum to zero, every balance matches its entries, and no customer is below zero.
- **Locking.** On Postgres, a transfer locks both account rows with `SELECT … FOR NO KEY UPDATE`, always in sorted id order, so two transfers can never end up waiting on each other forever. It uses `FOR NO KEY UPDATE` rather than `FOR UPDATE` because inserting an entry takes a `KEY SHARE` lock on the account it references (the foreign key). `FOR UPDATE` conflicts with that lock and deadlocked under load in testing. On SQLite, each transaction takes the write lock up front (`BEGIN IMMEDIATE`).
- **Idempotency.** Keys are unique, and each transfer stores a hash of its request. Same key and same request returns the original result with `Idempotent-Replayed: true`. Same key with a different request returns 409. When two identical requests race, the unique index lets one win and the other returns the winner's result.

### Fraud model

- **Data:** the [Credit Card Fraud Detection](https://www.kaggle.com/datasets/mlg-ulb/creditcardfraud) dataset from Worldline and the Machine Learning Group at ULB. It has 284,807 transactions by European cardholders over two days in September 2013, and 492 of them (0.17%) are fraud. The bank anonymized most fields into 28 numeric signals, V1 to V28.
- **Features:** V1 to V28, the amount, and the hour of day.
- **Split by time, not at random:** the first 70% of transactions train the model, the next 15% pick the threshold, and the last 15% are the test set. The model is always judged on payments that happened after the ones it learned from, like it would be in production.
- **Model:** LightGBM, compared against a logistic regression baseline.
- **Threshold:** chosen on the validation set (best F1). Every reported number comes from the untouched test set.
- **Reasons:** each score comes with per-feature SHAP contributions from LightGBM, and the dashboard shows the top four.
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
| `GET` | `/v1/transfers/{id}` | One transfer with its score and reasons. |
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

The tests cover double-entry balance, idempotent retries, key conflicts, declines for missing funds, the review flow, 600 concurrent transfers across 16 threads with duplicate keys mixed in, the stress test, and the API. They use a small stand-in model trained on generated data, which is built on the first run. GitHub Actions runs them on SQLite and on Postgres 16 for every push.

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

Live traffic only flows while someone has the dashboard open, so an idle server writes nothing. The free plan sleeps when idle, so the first visit can take up to a minute.

## Limits

- V1 to V28 are anonymized, so the reasons name signals like "Signal V14" instead of something readable like "new device".
- The data covers two days in 2013. Fraud patterns change, so a real system would retrain on fresh data regularly.
- Only the transaction features and fraud labels are real. Customers, merchants and balances in the sandbox are made up.

## Data and credit

The dataset was collected and analyzed by Worldline and the Machine Learning Group at ULB (Université Libre de Bruxelles) and is published on [Kaggle](https://www.kaggle.com/datasets/mlg-ulb/creditcardfraud). The full CSV is not in this repo. Training writes `backend/model/replay.csv`, a sample of held-out test transactions used for the live replay.

Andrea Dal Pozzolo, Olivier Caelen, Reid A. Johnson and Gianluca Bontempi. *Calibrating Probability with Undersampling for Unbalanced Classification.* In Symposium on Computational Intelligence and Data Mining (CIDM), IEEE, 2015.
