from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app import accounts, ledger
from app.db import OutboxEvent, SessionLocal, Transfer, utcnow
from app.scoring import engineer


def balance(account_id):
    return accounts.balance(SessionLocal, account_id)


def books():
    with SessionLocal() as s:
        return ledger.check(s)


def events_for(transfer_id):
    with SessionLocal() as s:
        return s.scalars(select(OutboxEvent.type).where(OutboxEvent.transfer_id == transfer_id).order_by(OutboxEvent.id)).all()


def posted_payment(star, key="p1", cents=120_00, fraud=False, to="m_grocery"):
    row = (star.frauds if fraud else star.legit)[0]
    req = ledger.TransferRequest(
        idempotency_key=key,
        from_account_id="c_amina",
        to_account_id=to,
        amount_cents=cents,
        features=engineer(row),
        label_fraud=fraud,
    )
    decision = ledger.Decision(score=0.01)  # post it, whatever the model thinks
    t = ledger.submit(SessionLocal, req, decision).transfer
    star.stats.record_decision(t)
    assert t.status == "posted"
    return t


def test_partial_refunds_add_up_and_cannot_exceed_the_payment(star):
    p = posted_payment(star)
    first = star.refund(p.id, 50_00, key="r-1")
    assert first.refundable_cents == 70_00
    assert balance("c_amina") == accounts.OPENING_DEPOSIT - 70_00
    assert balance("m_grocery") == 70_00
    with pytest.raises(ledger.LedgerError, match="Only 70.00 is left"):
        star.refund(p.id, 80_00, key="r-2")
    rest = star.refund(p.id, key="r-3")  # no amount: everything that's left
    assert rest.transfer.amount_cents == 70_00 and rest.refundable_cents == 0
    with pytest.raises(ledger.LedgerError, match="in full"):
        star.refund(p.id, 1, key="r-4")
    assert balance("c_amina") == accounts.OPENING_DEPOSIT
    assert balance("m_grocery") == 0
    assert books()["balanced"] and books()["over_refunded_payments"] == 0
    snap = star.stats.snapshot()
    assert snap["refunds"] == 2 and snap["refunded_cents"] == 120_00


def test_refund_retries_are_safe(star):
    p = posted_payment(star)
    a = star.refund(p.id, 30_00, key="same-key")
    b = star.refund(p.id, 30_00, key="same-key")
    assert b.replayed and b.transfer.id == a.transfer.id
    assert balance("m_grocery") == 90_00
    with pytest.raises(ledger.IdempotencyConflict):
        star.refund(p.id, 31_00, key="same-key")
    assert star.stats.snapshot()["refunds"] == 1


def test_chargeback_takes_what_is_left_plus_a_fee(star):
    p = posted_payment(star, cents=40_00, fraud=True)
    star.refund(p.id, 10_00, key="partial")
    cb = star.chargeback(p.id)
    assert cb.transfer.kind == "chargeback" and cb.transfer.amount_cents == 30_00
    assert cb.fee is not None and cb.fee.amount_cents == star.chargeback_fee_cents
    # The merchant got 40, gave back 40, and paid the fee, so it now owes the platform.
    assert balance("m_grocery") == -star.chargeback_fee_cents
    assert balance("c_amina") == accounts.OPENING_DEPOSIT
    with pytest.raises(ledger.LedgerError, match="already charged back"):
        star.chargeback(p.id, key="again")
    assert books()["balanced"]
    snap = star.stats.snapshot()
    assert snap["chargebacks"] == 1
    assert snap["lost_to_fraud_cents"] == 30_00 + star.chargeback_fee_cents


def test_only_posted_card_payments_can_be_reversed(star):
    held = ledger.submit(
        SessionLocal,
        ledger.TransferRequest("held-1", "c_amina", "m_grocery", 25_00, features=engineer(star.legit[0])),
        ledger.Decision(score=0.9, action="hold"),
    ).transfer
    with pytest.raises(ledger.LedgerError, match="Only posted card payments"):
        star.refund(held.id, key="nope")
    top_up = accounts.deposit(SessionLocal, "c_amina", 5_00).transfer
    with pytest.raises(ledger.LedgerError, match="Only posted card payments"):
        star.refund(top_up.id, key="nope-2")
    with pytest.raises(ledger.NotFound):
        star.refund(999_999, key="nope-3")


def test_missed_frauds_come_back_as_chargebacks_once(star):
    fraud = posted_payment(star, key="f1", fraud=True)
    legit = posted_payment(star, key="l1")
    assert star.sweep_chargebacks() == 0, "too soon: the cardholder hasn't noticed yet"
    later = utcnow() + timedelta(seconds=star.chargeback_after_seconds + 1)
    assert star.sweep_chargebacks(now=later) == 1
    assert star.sweep_chargebacks(now=later) == 0
    with SessionLocal() as s:
        kinds = s.scalars(select(Transfer.kind).where(Transfer.parent_id == fraud.id)).all()
        assert sorted(kinds) == ["chargeback", "chargeback_fee"]
        assert not s.scalars(select(Transfer.id).where(Transfer.parent_id == legit.id)).all()
    assert books()["balanced"]


def test_an_approved_fraud_is_charged_back_too(star):
    held = star.pay(
        ledger.TransferRequest(
            "approve-fraud", "c_amina", "m_market", 60_00, features=engineer(star.frauds[2]), label_fraud=True
        )
    ).transfer
    assert held.status == "held"
    star.review(held.id, approve=True)
    later = utcnow() + timedelta(seconds=star.chargeback_after_seconds + 1)
    assert star.sweep_chargebacks(now=later) == 1


def test_concurrent_refunds_never_return_more_than_the_payment(star):
    p = posted_payment(star, cents=100_00)

    def try_refund(i):
        try:
            return star.refund(p.id, 7_00, key=f"race-{i}").transfer.amount_cents
        except ledger.LedgerError:
            return 0

    with ThreadPoolExecutor(max_workers=12) as pool:
        refunded = sum(pool.map(try_refund, range(30)))
    assert refunded == 98_00, "14 refunds of $7 fit in $100, the 15th doesn't"
    with SessionLocal() as s:
        assert ledger.reversed_cents(s, p.id) == 98_00
    assert books()["balanced"]


def test_every_change_writes_one_event_in_the_same_transaction(star):
    p = posted_payment(star, key="ev")
    star.refund(p.id, 5_00, key="ev-r")
    assert events_for(p.id) == ["payment.posted"]
    with SessionLocal() as s:
        refund_id = s.scalar(select(Transfer.id).where(Transfer.idempotency_key == "ev-r"))
    assert events_for(refund_id) == ["refund.created"]
    held = ledger.submit(
        SessionLocal,
        ledger.TransferRequest("ev-h", "c_amina", "m_grocery", 9_00, features=engineer(star.legit[0])),
        ledger.Decision(score=0.9, action="hold"),
    ).transfer
    star.review(held.id, approve=False)
    assert events_for(held.id) == ["payment.held", "payment.rejected"]
    # A retried request changes nothing, so it writes nothing.
    star.refund(p.id, 5_00, key="ev-r")
    assert events_for(refund_id) == ["refund.created"]


def test_refund_api_and_payment_detail(star):
    from app.main import app

    p = posted_payment(star, key="api-p", cents=33_00)
    with TestClient(app) as client:
        r = client.post(f"/v1/payments/{p.id}/refund", json={"amount_cents": 3_00}, headers={"Idempotency-Key": "api-refund-1"})
        assert r.status_code == 200 and r.headers["Idempotent-Replayed"] == "false"
        assert r.json()["refundable_cents"] == 30_00
        again = client.post(f"/v1/payments/{p.id}/refund", json={"amount_cents": 3_00}, headers={"Idempotency-Key": "api-refund-1"})
        assert again.headers["Idempotent-Replayed"] == "true"
        detail = client.get(f"/v1/transfers/{p.id}").json()
        assert detail["refundable_cents"] == 30_00
        assert [c["kind"] for c in detail["reversals"]] == ["refund"]
        assert client.post(f"/v1/payments/{p.id}/refund", json={}, headers={"Idempotency-Key": "short"}).status_code == 422
