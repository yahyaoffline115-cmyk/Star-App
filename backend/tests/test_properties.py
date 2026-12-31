"""Randomized ledger tests.

Hypothesis plays out random sequences of payments, retries, reused keys, reviews, refunds,
chargebacks, top-ups, rule changes and threshold changes. After every single step it
checks the books against a simple model of what the balances should be.

    STAR_PROPERTY_EXAMPLES=500 STAR_PROPERTY_STEPS=50 python -m pytest tests/test_properties.py

runs a longer search (25,000 steps) than the default CI run.
"""

import dataclasses
import os
from datetime import timedelta

import pytest
from hypothesis import HealthCheck, event, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule
from sqlalchemy import func, select

from app import accounts, ledger
from app.db import Account, Entry, OutboxEvent, SessionLocal, Transfer, utcnow
from app.scoring import engineer
from app.service import Engine
from app.settings import settings as star_settings

EXAMPLES = int(os.getenv("STAR_PROPERTY_EXAMPLES", "40"))
STEPS = int(os.getenv("STAR_PROPERTY_STEPS", "30"))
FEE = 15_00

CUSTOMERS = [c for c, _ in accounts.CUSTOMERS[:3]]
MERCHANTS = [m for m, _ in accounts.MERCHANTS[:3]]

_engine = None


def star_engine() -> Engine:
    global _engine
    if _engine is None:
        _engine = Engine(SessionLocal, star_settings.model_dir, chargeback_after_seconds=0, chargeback_fee_cents=FEE)
    return _engine


class LedgerMachine(RuleBasedStateMachine):
    def __init__(self):
        super().__init__()
        self.e = star_engine()
        self.e.start_over()
        self.e.threshold = self.e.scorer.default_threshold
        with SessionLocal() as s:
            self.balances = dict(s.execute(select(Account.id, Account.balance_cents)).all())
        self.payments: dict[int, dict] = {}
        self.sent: list[tuple[ledger.TransferRequest, int]] = []
        self.refunds: list[tuple[str, int, int | None, int]] = []
        self.events = 0
        self.n = 0

    # ---- helpers -----------------------------------------------------------------------

    def key(self, prefix: str) -> str:
        self.n += 1
        return f"{prefix}-{self.n:05d}"

    def move(self, src: str, dst: str, cents: int) -> None:
        self.balances[src] -= cents
        self.balances[dst] += cents

    def ids(self, status: str) -> list[int]:
        return sorted(i for i, p in self.payments.items() if p["status"] == status)

    def apply_chargeback(self, payment_id: int) -> None:
        p = self.payments[payment_id]
        rest = p["amount"] - p["back"]
        self.move(p["merchant"], p["customer"], rest)
        self.move(p["merchant"], accounts.WORLD, FEE)
        p["back"], p["charged_back"] = p["amount"], True
        self.events += 1

    # ---- actions -----------------------------------------------------------------------

    @rule(
        customer=st.sampled_from(CUSTOMERS),
        merchant=st.sampled_from(MERCHANTS),
        # Mostly everyday amounts, sometimes more than a customer has.
        cents=st.one_of(st.integers(1, 3_000_00), st.integers(9_000_00, 16_000_00)),
        fraud=st.booleans(),
        row=st.integers(0, 10_000),
    )
    def pay(self, customer, merchant, cents, fraud, row):
        pool = self.e.frauds if fraud else self.e.legit
        req = ledger.TransferRequest(
            self.key("pay"), customer, merchant, cents, features=engineer(pool[row % len(pool)]), label_fraud=fraud
        )
        had = self.balances[customer]
        res = self.e.pay(req)
        t = res.transfer
        assert not res.replayed
        event(f"payment {t.status} ({t.reason or 'model'})")
        self.events += 1
        if t.status == "posted":
            assert had >= cents, "posted a payment the customer couldn't afford"
            self.move(customer, merchant, cents)
        elif t.status == "declined" and t.reason == "insufficient_funds":
            assert had < cents, "declined a payment the customer could afford"
        else:
            assert t.status in ("held", "declined")
        self.payments[t.id] = {
            "customer": customer,
            "merchant": merchant,
            "amount": cents,
            "status": t.status,
            "fraud": fraud,
            "back": 0,
            "charged_back": False,
        }
        self.sent.append((req, t.id))

    @precondition(lambda self: self.sent)
    @rule(data=st.data())
    def retry_payment(self, data):
        req, transfer_id = data.draw(st.sampled_from(self.sent))
        res = self.e.pay(req)
        assert res.replayed and res.transfer.id == transfer_id

    @precondition(lambda self: self.sent)
    @rule(data=st.data(), extra=st.integers(1, 500))
    def reuse_key_for_another_payment(self, data, extra):
        req, _ = data.draw(st.sampled_from(self.sent))
        with pytest.raises(ledger.IdempotencyConflict):
            self.e.pay(dataclasses.replace(req, amount_cents=req.amount_cents + extra))

    @precondition(lambda self: self.ids("held"))
    @rule(data=st.data(), approve=st.booleans())
    def review(self, data, approve):
        transfer_id = data.draw(st.sampled_from(self.ids("held")))
        p = self.payments[transfer_id]
        had = self.balances[p["customer"]]
        t = self.e.review(transfer_id, approve)
        event(f"review -> {t.status}")
        self.events += 1
        if t.status == "posted":
            assert approve and had >= p["amount"]
            self.move(p["customer"], p["merchant"], p["amount"])
        elif t.status == "declined":
            assert approve and had < p["amount"]
        else:
            assert t.status == "rejected" and not approve
        p["status"] = t.status

    @precondition(lambda self: self.ids("posted"))
    @rule(data=st.data(), share=st.one_of(st.none(), st.integers(1, 130)))
    def refund(self, data, share):
        """Refund part of a payment (share is a percent of it, sometimes too much) or all that's left."""
        payment_id = data.draw(st.sampled_from(self.ids("posted")))
        p = self.payments[payment_id]
        rest = p["amount"] - p["back"]
        part = None if share is None else max(1, p["amount"] * share // 100)
        key = self.key("refund")
        if rest <= 0 or (part is not None and part > rest):
            event("refund refused")
            with pytest.raises(ledger.LedgerError):
                self.e.refund(payment_id, part, key=key)
            return
        event("refund " + ("of the rest" if part is None else "partial"))
        r = self.e.refund(payment_id, part, key=key)
        amount = rest if part is None else part
        assert r.transfer.amount_cents == amount and r.refundable_cents == rest - amount
        self.move(p["merchant"], p["customer"], amount)
        p["back"] += amount
        self.events += 1
        self.refunds.append((key, payment_id, part, r.transfer.id))

    @precondition(lambda self: self.refunds)
    @rule(data=st.data())
    def retry_refund(self, data):
        key, payment_id, part, refund_id = data.draw(st.sampled_from(self.refunds))
        r = self.e.refund(payment_id, part, key=key)
        assert r.replayed and r.transfer.id == refund_id

    @precondition(lambda self: self.ids("posted"))
    @rule(data=st.data())
    def chargeback(self, data):
        payment_id = data.draw(st.sampled_from(self.ids("posted")))
        p = self.payments[payment_id]
        key = self.key("dispute")
        if p["charged_back"] or p["back"] >= p["amount"]:
            event("chargeback refused")
            with pytest.raises(ledger.LedgerError):
                self.e.chargeback(payment_id, key=key)
            return
        event("chargeback")
        self.e.chargeback(payment_id, key=key)
        self.apply_chargeback(payment_id)

    @rule()
    def cardholders_dispute_missed_frauds(self):
        due = sorted(
            i
            for i, p in self.payments.items()
            if p["status"] == "posted" and p["fraud"] and not p["charged_back"] and p["back"] < p["amount"]
        )[:25]
        made = self.e.sweep_chargebacks(now=utcnow() + timedelta(seconds=1))
        assert made == len(due)
        if made:
            event("missed fraud charged back")
        for payment_id in due:
            self.apply_chargeback(payment_id)

    @rule(customer=st.sampled_from(CUSTOMERS), cents=st.integers(1, 5_000_00))
    def top_up(self, customer, cents):
        accounts.deposit(SessionLocal, customer, cents)
        self.move(accounts.WORLD, customer, cents)

    @rule(data=st.data(), enabled=st.booleans())
    def toggle_a_rule(self, data, enabled):
        rule_id = data.draw(st.sampled_from([r["id"] for r in self.e.rules_view()]))
        self.e.set_rule_enabled(rule_id, enabled)

    @rule(threshold=st.floats(0.05, 0.95))
    def move_the_threshold(self, threshold):
        self.e.threshold = threshold

    # ---- what must always be true ------------------------------------------------------

    @invariant()
    def the_books_balance_to_the_cent(self):
        with SessionLocal() as s:
            books = ledger.check(s)
            actual = dict(s.execute(select(Account.id, Account.balance_cents)).all())
        assert books["balanced"], books
        assert actual == self.balances

    @invariant()
    def held_payments_moved_nothing(self):
        with SessionLocal() as s:
            moved = s.scalar(
                select(func.count()).select_from(Entry).join(Transfer, Transfer.id == Entry.transfer_id).where(
                    Transfer.status.in_(("held", "rejected", "declined"))
                )
            )
        assert moved == 0

    @invariant()
    def refunds_add_up_and_never_exceed_the_payment(self):
        with SessionLocal() as s:
            for payment_id, p in self.payments.items():
                back = ledger.reversed_cents(s, payment_id)
                assert back == p["back"] <= p["amount"]

    @invariant()
    def every_change_wrote_exactly_one_event(self):
        with SessionLocal() as s:
            assert s.scalar(select(func.count()).select_from(OutboxEvent)) == self.events


LedgerMachine.TestCase.settings = settings(
    max_examples=EXAMPLES,
    stateful_step_count=STEPS,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.filter_too_much],
)
TestLedgerProperties = LedgerMachine.TestCase
