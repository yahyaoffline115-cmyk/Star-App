"""Ties the pieces together: score a payment, run it through the ledger, count it, broadcast it."""

import csv
import random
import statistics
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

from sqlalchemy import exists, func, select
from sqlalchemy.orm import aliased

from . import accounts, ledger, rules, webhooks
from .db import Account, Rule, Transfer, reset_tables, utcnow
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
            self.refunds = 0
            self.refunded_cents = 0
            self.chargebacks = 0
            self.charged_back_cents = 0
            self.fees_cents = 0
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
                if t.reason == "blocked_by_rule":
                    if t.label_fraud:
                        self.caught += 1
                        self.blocked_cents += t.amount_cents
                    elif t.label_fraud is False:
                        self.false_alarms += 1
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

    def record_reversal(self, t, fee=None) -> None:
        with self._lock:
            if t.kind == "refund":
                self.refunds += 1
                self.refunded_cents += t.amount_cents
            elif t.kind == "chargeback":
                self.chargebacks += 1
                self.charged_back_cents += t.amount_cents
            if fee is not None:
                self.fees_cents += fee.amount_cents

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
                "refunds": self.refunds,
                "refunded_cents": self.refunded_cents,
                "chargebacks": self.chargebacks,
                "charged_back_cents": self.charged_back_cents,
                "chargeback_fees_cents": self.fees_cents,
                "lost_to_fraud_cents": self.charged_back_cents + self.fees_cents,
                "live_catch_rate": round(self.caught / frauds_seen, 4) if frauds_seen else None,
                "live_flag_accuracy": round(self.caught / flagged, 4) if flagged else None,
                "p50_ms": p50,
                "p95_ms": p95,
            }


class Engine:
    def __init__(
        self,
        session_factory,
        model_dir: Path,
        sandbox: bool = True,
        chargeback_after_seconds: float = 30,
        chargeback_fee_cents: int = 1500,
        webhook_base_url: str = "http://127.0.0.1:8000",
    ) -> None:
        self.session_factory = session_factory
        self.chargeback_after_seconds = chargeback_after_seconds
        self.chargeback_fee_cents = chargeback_fee_cents
        self.webhook_base_url = webhook_base_url
        self.relay = webhooks.Relay(session_factory)
        self.merchant_servers = webhooks.DemoMerchants()
        self.rules: list[rules.CompiledRule] = []
        self.rule_rows: list[Rule] = []
        self.rule_hits: dict[int, int] = {}
        self._rules_lock = threading.Lock()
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
        if self.sandbox:
            self.seed_rules()
        self.load_rules()
        self.relay.seed_endpoints([m for m, _ in accounts.MERCHANTS], self.webhook_base_url)
        self.merchant_servers.reset(self.relay.secrets_by_merchant())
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
                    kind=t.kind,
                    status=t.status,
                    reason=t.reason,
                    amount_cents=t.amount_cents,
                    label_fraud=t.label_fraud,
                    latency_ms=t.latency_ms,
                )
                if t.review_decision:
                    # Count it as the hold it started as, then as the reviewer's outcome.
                    self.stats.record_decision(SimpleNamespace(**{**vars(now), "status": "held"}))
                    self.stats.record_review(now)
                else:
                    self.stats.record_decision(now)
            fees = {
                f.parent_id: f
                for f in session.scalars(select(Transfer).where(Transfer.kind == "chargeback_fee")).all()
            }
            for t in session.scalars(select(Transfer).where(Transfer.kind.in_(ledger.REVERSALS))).all():
                self.stats.record_reversal(t, fees.get(t.parent_id) if t.kind == "chargeback" else None)
            hits = session.execute(
                select(Transfer.rule_id, func.count()).where(Transfer.rule_id.is_not(None)).group_by(Transfer.rule_id)
            ).all()
        with self._rules_lock:
            self.rule_hits = {rid: n for rid, n in hits}

    # ---- rules -------------------------------------------------------------------------

    def seed_rules(self) -> None:
        with self.session_factory() as session, session.begin():
            if session.scalar(select(Rule.id).limit(1)):
                return
            merchants = {m for m, _ in accounts.MERCHANTS}
            for name, action, clauses, enabled in rules.DEFAULT_RULES:
                session.add(Rule(name=name, action=action, clauses=rules.validate(action, clauses, merchants), enabled=enabled))

    def load_rules(self) -> None:
        with self.session_factory() as session:
            rows = session.scalars(select(Rule).order_by(Rule.id)).all()
        with self._rules_lock:
            self.rule_rows = rows
            self.rules = [rules.CompiledRule(r.id, r.name, r.action, tuple(r.clauses)) for r in rows if r.enabled]

    def rules_view(self) -> list[dict]:
        with self._rules_lock:
            rows, hits = list(self.rule_rows), dict(self.rule_hits)
        return [
            {
                "id": r.id,
                "name": r.name,
                "action": r.action,
                "clauses": r.clauses,
                "enabled": r.enabled,
                "description": rules.describe(r.clauses, self.names),
                "hits": hits.get(r.id, 0),
            }
            for r in rows
        ]

    def add_rule(self, name: str | None, action: str, clauses: list[dict]) -> dict:
        if not self.sandbox:
            raise ledger.NotAllowed("Rules are locked outside the sandbox")
        merchants = {m for m, _ in accounts.MERCHANTS}
        try:
            clean = rules.validate(action, clauses, merchants)
        except rules.RuleError as exc:
            raise ledger.LedgerError(str(exc)) from None
        with self.session_factory() as session, session.begin():
            if session.scalar(select(func.count()).select_from(Rule)) >= rules.MAX_RULES:
                raise ledger.LedgerError(f"The sandbox holds up to {rules.MAX_RULES} rules")
            label = (name or "").strip()[:80] or f"{action.title()} when {rules.describe(clean, self.names)}"[:80]
            rule = Rule(name=label, action=action, clauses=clean, enabled=True)
            session.add(rule)
            session.flush()
            rule_id = rule.id
        self._rules_changed()
        return next(r for r in self.rules_view() if r["id"] == rule_id)

    def set_rule_enabled(self, rule_id: int, enabled: bool) -> None:
        if not self.sandbox:
            raise ledger.NotAllowed("Rules are locked outside the sandbox")
        with self.session_factory() as session, session.begin():
            rule = session.get(Rule, rule_id)
            if rule is None:
                raise ledger.NotFound("No such rule")
            rule.enabled = enabled
        self._rules_changed()

    def delete_rule(self, rule_id: int) -> None:
        if not self.sandbox:
            raise ledger.NotAllowed("Rules are locked outside the sandbox")
        with self.session_factory() as session, session.begin():
            rule = session.get(Rule, rule_id)
            if rule is None:
                raise ledger.NotFound("No such rule")
            session.delete(rule)
        self._rules_changed()

    def _rules_changed(self) -> None:
        self.load_rules()
        self.broadcaster.publish({"type": "rules", "rules": self.rules_view()})

    # ---- payments ----------------------------------------------------------------------

    def decide(self, req: ledger.TransferRequest) -> ledger.Decision:
        """The model scores the payment; a matching rule can overrule the threshold."""
        prob, reasons = self.scorer.score(req.features)
        facts = {
            "amount": req.amount_cents / 100,
            "risk": prob * 100,
            "hour": float((req.features or {}).get("Hour", 0)),
            "merchant": req.to_account_id,
        }
        with self._rules_lock:
            active = self.rules
        hit = rules.evaluate(active, facts)
        if hit:
            action, reason = rules.OUTCOME[hit.action]
            return ledger.Decision(prob, reasons, action, reason, hit.id, hit.name)
        hold = prob >= self.threshold
        return ledger.Decision(prob, reasons, "hold" if hold else "post", "high_risk" if hold else None)

    def pay(self, req: ledger.TransferRequest) -> ledger.Result:
        decision = self.decide(req) if req.kind == "card_payment" else ledger.Decision()
        result = ledger.submit(self.session_factory, req, decision)
        if not result.replayed:
            self.stats.record_decision(result.transfer)
            if result.transfer.rule_id:
                with self._rules_lock:
                    self.rule_hits[result.transfer.rule_id] = self.rule_hits.get(result.transfer.rule_id, 0) + 1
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

    # ---- refunds and chargebacks -------------------------------------------------------

    def refund(self, payment_id: int, amount_cents: int | None = None, key: str | None = None) -> ledger.Reversal:
        r = ledger.reverse(self.session_factory, payment_id, "refund", key or f"refund_{uuid.uuid4().hex[:20]}", amount_cents)
        self._reversed(r)
        return r

    def chargeback(self, payment_id: int, key: str | None = None) -> ledger.Reversal:
        r = ledger.reverse(
            self.session_factory, payment_id, "chargeback", key or f"chargeback_{payment_id}", fee_cents=self.chargeback_fee_cents
        )
        self._reversed(r)
        return r

    def _reversed(self, r: ledger.Reversal) -> None:
        if not r.replayed:
            self.stats.record_reversal(r.transfer, r.fee)
        self.broadcaster.publish(
            {
                "type": "reversal",
                "replayed": r.replayed,
                "transfer": self.summarize(r.transfer),
                "fee": self.summarize(r.fee) if r.fee else None,
                "payment": {**self.summarize(r.parent), "refundable_cents": r.refundable_cents},
                "stats": self.stats.snapshot(),
            }
        )

    def due_chargebacks(self, now=None, limit: int = 25) -> list[int]:
        """Posted payments the dataset says were fraud, old enough for the cardholder to dispute."""
        cutoff = (now or utcnow()) - timedelta(seconds=self.chargeback_after_seconds)
        child = aliased(Transfer)
        back = (
            select(func.coalesce(func.sum(child.amount_cents), 0))
            .where(child.parent_id == Transfer.id, child.kind.in_(ledger.REVERSALS), child.status == "posted")
            .correlate(Transfer)
            .scalar_subquery()
        )
        disputed = exists().where(child.parent_id == Transfer.id, child.kind == "chargeback").correlate(Transfer)
        with self.session_factory() as session:
            return list(
                session.scalars(
                    select(Transfer.id)
                    .where(
                        Transfer.kind == "card_payment",
                        Transfer.status == "posted",
                        Transfer.label_fraud.is_(True),
                        Transfer.decided_at <= cutoff,
                        ~disputed,
                        back < Transfer.amount_cents,
                    )
                    .order_by(Transfer.id)
                    .limit(limit)
                ).all()
            )

    def sweep_chargebacks(self, now=None) -> int:
        made = 0
        for payment_id in self.due_chargebacks(now):
            try:
                self.chargeback(payment_id, key=f"chargeback_{payment_id}")
                made += 1
            except ledger.LedgerError:
                pass  # refunded in full in the meantime, or already disputed
        return made

    def payment_detail(self, payment_id: int) -> dict:
        with self.session_factory() as session:
            t = session.get(Transfer, payment_id)
            if t is None:
                raise ledger.NotFound("No such transfer")
            out = self.summarize(t)
            if t.kind == "card_payment":
                children = session.scalars(select(Transfer).where(Transfer.parent_id == t.id).order_by(Transfer.id)).all()
                out["reversals"] = [self.summarize(c) for c in children]
                out["refundable_cents"] = (
                    t.amount_cents - ledger.reversed_cents(session, t.id) if t.status == "posted" else 0
                )
            return out

    def recent_reversals(self, limit: int = 20) -> list[dict]:
        with self.session_factory() as session:
            rows = session.scalars(
                select(Transfer).where(Transfer.kind.in_(ledger.REVERSALS)).order_by(Transfer.id.desc()).limit(limit)
            ).all()
            return [self.summarize(t) for t in reversed(rows)]

    # ---- webhooks ----------------------------------------------------------------------

    def webhooks_view(self) -> dict:
        return {
            "mode": self.merchant_servers.mode,
            "counts": self.relay.counts(),
            "recent": [
                webhooks.summarize_delivery(d, etype, merchant, tid, self.names)
                for d, etype, merchant, tid in reversed(self.relay.recent())
            ],
            "received": self.merchant_servers.received,
            "bad_signatures": self.merchant_servers.bad_signatures,
            "policy": {"base_s": self.relay.policy.base_seconds, "cap_s": self.relay.policy.cap_seconds, "max_attempts": self.relay.policy.max_attempts},
        }

    def publish_webhooks(self, changed: list) -> None:
        self.broadcaster.publish(
            {
                "type": "webhooks",
                "deliveries": [
                    webhooks.summarize_delivery(d, out.event_type, out.merchant, out.transfer_id, self.names)
                    for d, out in changed
                ],
                "counts": self.relay.counts(),
                "mode": self.merchant_servers.mode,
                "received": self.merchant_servers.received,
            }
        )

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
        created = webhooks.aware(t.created_at)
        return {
            "id": t.id,
            "key": t.idempotency_key,
            "kind": t.kind,
            "parent_id": t.parent_id,
            "rule": {"id": t.rule_id, "name": t.rule_name} if t.rule_id else None,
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
            "created_at": created.isoformat() if created else None,
        }
