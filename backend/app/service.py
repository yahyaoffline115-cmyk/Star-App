"""Ties the pieces together: score a payment, run it through the ledger, count it, broadcast it."""

import csv
import random
import statistics
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

from sqlalchemy import select

from . import accounts, ledger
from .db import Account, Transfer, reset_tables
from .scoring import Scorer, engineer
from .stream import Broadcaster


def load_replay(path: Path) -> list[dict]:
    """Held-out transactions the model never trained on, in the order they happened."""
    with path.open(newline="") as f:
        rows = list(csv.DictReader(f))
    for r in rows:
        r["row"] = int(r["row"])
        r["Class"] = int(float(r["Class"]))
    return rows


class Stats:
    """Live counters for card payments, kept in memory so every event can carry them cheaply."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.reset()

    def reset(self) -> None:
        with getattr(self, "_lock", threading.Lock()):
            self.payments = 0
            self.posted = 0
            self.held = 0
            self.declined = 0
            self.rejected = 0
            self.volume_cents = 0
            self.blocked_cents = 0
            self.caught = 0
            self.false_alarms = 0
            self.missed = 0
            self.latencies: list[float] = []

    def record_decision(self, t: Transfer) -> None:
        if t.kind != "card_payment":
            return
        with self._lock:
            self.payments += 1
            if t.status == "posted":
                self.posted += 1
                self.volume_cents += t.amount_cents
                if t.label_fraud:
                    self.missed += 1
            elif t.status == "held":
                self.held += 1
                if t.label_fraud:
                    self.caught += 1
                    self.blocked_cents += t.amount_cents
                elif t.label_fraud is False:
                    self.false_alarms += 1
            elif t.status == "declined":
                self.declined += 1
            if t.latency_ms is not None:
                self.latencies.append(t.latency_ms)
                if len(self.latencies) > 1000:
                    del self.latencies[:500]

    def record_review(self, t: Transfer) -> None:
        with self._lock:
            self.held -= 1
            if t.status == "posted":
                self.posted += 1
                self.volume_cents += t.amount_cents
            elif t.status == "rejected":
                self.rejected += 1
            elif t.status == "declined":
                self.declined += 1

    def snapshot(self) -> dict:
        with self._lock:
            lat = sorted(self.latencies)
            p50 = lat[len(lat) // 2] if lat else None
            p95 = lat[int(len(lat) * 0.95)] if lat else None
            frauds_seen = self.caught + self.missed
            flagged = self.caught + self.false_alarms
            return {
                "payments": self.payments,
                "posted": self.posted,
                "held": self.held,
                "declined": self.declined,
                "rejected": self.rejected,
                "volume_cents": self.volume_cents,
                "blocked_fraud_cents": self.blocked_cents,
                "caught": self.caught,
                "missed": self.missed,
                "false_alarms": self.false_alarms,
                "live_catch_rate": round(self.caught / frauds_seen, 4) if frauds_seen else None,
                "live_flag_accuracy": round(self.caught / flagged, 4) if flagged else None,
                "p50_ms": p50,
                "p95_ms": p95,
            }


class Engine:
    def __init__(self, session_factory, model_dir: Path, sandbox: bool = True) -> None:
        self.session_factory = session_factory
        self.scorer = Scorer(model_dir)
        self.threshold = self.scorer.default_threshold
        self.replay_rows = load_replay(model_dir / "replay.csv")
        self.frauds = [r for r in self.replay_rows if r["Class"] == 1]
        self.legit = [r for r in self.replay_rows if r["Class"] == 0]
        self.cursor = 0
        self.paused = False
        self.sandbox = sandbox
        self.stats = Stats()
        self.broadcaster = Broadcaster()
        self.rng = random.Random()
        self.names: dict[str, str] = {}
        self._cursor_lock = threading.Lock()
        self._stress_lock = threading.Lock()

    # ---- setup -------------------------------------------------------------------------

    def start(self) -> None:
        accounts.seed(self.session_factory)
        self.refresh_names()
        self.rebuild_stats()

    def start_over(self) -> None:
        """Sandbox only: empty the ledger and seed fresh accounts. Waits for a running stress test."""
        if not self.sandbox:
            raise ledger.NotAllowed("Reset is only allowed in the sandbox")
        with self._stress_lock:
            was_paused, self.paused = self.paused, True
            try:
                reset_tables()
                self.cursor = 0
                self.start()
            finally:
                self.paused = was_paused

    def over_limit(self, max_payments: int) -> bool:
        return self.sandbox and max_payments > 0 and self.stats.payments >= max_payments

    def refresh_names(self) -> None:
        with self.session_factory() as session:
            self.names = {a.id: a.name for a in session.scalars(select(Account)).all()}

    def rebuild_stats(self) -> None:
        """Recount from the database after a restart."""
        self.stats.reset()
        with self.session_factory() as session:
            for t in session.scalars(select(Transfer).where(Transfer.kind == "card_payment")).yield_per(2000):
                now = SimpleNamespace(
                    kind=t.kind, status=t.status, amount_cents=t.amount_cents, label_fraud=t.label_fraud, latency_ms=t.latency_ms
                )
                if t.review_decision:
                    # Count it as the hold it started as, then as the reviewer's outcome.
                    self.stats.record_decision(SimpleNamespace(**{**vars(now), "status": "held"}))
                    self.stats.record_review(now)
                else:
                    self.stats.record_decision(now)

    # ---- payments ----------------------------------------------------------------------

    def decide(self, features: dict) -> ledger.Decision:
        prob, reasons = self.scorer.score(features)
        return ledger.Decision(score=prob, reasons=reasons, hold=prob >= self.threshold)

    def pay(self, req: ledger.TransferRequest) -> ledger.Result:
        decision = self.decide(req.features) if req.kind == "card_payment" else ledger.Decision()
        result = ledger.submit(self.session_factory, req, decision)
        if not result.replayed:
            self.stats.record_decision(result.transfer)
        self.broadcaster.publish(
            {"type": "transfer", "replayed": result.replayed, "transfer": self.summarize(result.transfer), "stats": self.stats.snapshot()}
        )
        return result

    def request_from_row(self, row: dict, key: str | None = None) -> ledger.TransferRequest:
        customer = self.rng.choice(accounts.CUSTOMERS)[0]
        merchant = self.rng.choice(accounts.MERCHANTS)[0]
        amount = max(1, round(float(row["Amount"]) * 100))
        if accounts.balance(self.session_factory, customer) < amount + accounts.TOP_UP_BELOW:
            accounts.deposit(self.session_factory, customer, accounts.OPENING_DEPOSIT)
        return ledger.TransferRequest(
            idempotency_key=key or f"pay_{uuid.uuid4().hex[:20]}",
            from_account_id=customer,
            to_account_id=merchant,
            amount_cents=amount,
            features=engineer(row),
            label_fraud=bool(row["Class"]),
            source_row=row["row"],
        )

    def replay_step(self) -> ledger.Result:
        with self._cursor_lock:
            row = self.replay_rows[self.cursor % len(self.replay_rows)]
            self.cursor += 1
        return self.pay(self.request_from_row(row))

    def simulate(self, fraud: bool) -> ledger.Result:
        pool = self.frauds if fraud else self.legit
        return self.pay(self.request_from_row(self.rng.choice(pool)))

    def review(self, transfer_id: int, approve: bool) -> Transfer:
        t = ledger.review(self.session_factory, transfer_id, approve)
        self.stats.record_review(t)
        self.broadcaster.publish({"type": "review", "transfer": self.summarize(t), "stats": self.stats.snapshot()})
        return t

    # ---- stress test -------------------------------------------------------------------

    def stress(self, count: int = 1000, retry_rate: float = 0.06, workers: int = 16) -> dict:
        """Fire many payments at once, with retries mixed in, then prove the books still balance."""
        if not self._stress_lock.acquire(blocking=False):
            raise ledger.LedgerError("A stress test is already running")
        try:
            for cid, _ in accounts.CUSTOMERS:
                if accounts.balance(self.session_factory, cid) < 15_000_00:
                    accounts.deposit(self.session_factory, cid, 15_000_00)
            requests: list[ledger.TransferRequest] = []
            for _ in range(count):
                if len(requests) > 20 and self.rng.random() < retry_rate:
                    requests.append(self.rng.choice(requests))
                else:
                    requests.append(self.request_from_row(self.rng.choice(self.replay_rows)))
            self.rng.shuffle(requests)
            outcomes: list[tuple[str, bool, float]] = []
            lock = threading.Lock()

            def one(req: ledger.TransferRequest) -> None:
                t0 = time.perf_counter()
                res = self.pay(req)
                ms = (time.perf_counter() - t0) * 1000
                with lock:
                    outcomes.append((res.transfer.status, res.replayed, ms))

            started = time.perf_counter()
            with ThreadPoolExecutor(max_workers=workers) as pool:
                list(pool.map(one, requests))
            total_ms = (time.perf_counter() - started) * 1000
            with self.session_factory() as session:
                books = ledger.check(session)
            lat = sorted(ms for _, _, ms in outcomes)
            fresh = [s for s, replayed, _ in outcomes if not replayed]
            summary = {
                "count": count,
                "posted": fresh.count("posted"),
                "held": fresh.count("held"),
                "declined": fresh.count("declined"),
                "retries_caught": sum(1 for _, replayed, _ in outcomes if replayed),
                "total_ms": round(total_ms, 1),
                "per_second": round(count / (total_ms / 1000), 1),
                "p50_ms": round(statistics.median(lat), 2),
                "p95_ms": round(lat[int(len(lat) * 0.95)], 2),
                "books": books,
            }
            self.broadcaster.publish({"type": "stress", "summary": summary, "stats": self.stats.snapshot()})
            return summary
        finally:
            self._stress_lock.release()

    # ---- output ------------------------------------------------------------------------

    def summarize(self, t: Transfer) -> dict:
        hour = (t.features or {}).get("Hour")
        return {
            "id": t.id,
            "key": t.idempotency_key,
            "kind": t.kind,
            "status": t.status,
            "reason": t.reason,
            "amount_cents": t.amount_cents,
            "from": {"id": t.from_account_id, "name": self.names.get(t.from_account_id, t.from_account_id)},
            "to": {"id": t.to_account_id, "name": self.names.get(t.to_account_id, t.to_account_id)},
            "risk": None if t.risk_score is None else round(t.risk_score * 100, 2),
            "reasons": t.risk_reasons or [],
            "hour": hour,
            "label_fraud": t.label_fraud,
            "review_decision": t.review_decision,
            "latency_ms": t.latency_ms,
            "created_at": t.created_at.isoformat() if t.created_at else None,
        }
