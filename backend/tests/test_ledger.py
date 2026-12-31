import random
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import func, select

from app import accounts, ledger
from app.db import Entry, SessionLocal, Transfer


def balances():
    with SessionLocal() as s:
        return {a: accounts.balance(SessionLocal, a) for a, _ in accounts.CUSTOMERS + accounts.MERCHANTS}


def books():
    with SessionLocal() as s:
        return ledger.check(s)


def req(key, frm="c_amina", to="m_grocery", cents=2500, features=None):
    return ledger.TransferRequest(idempotency_key=key, from_account_id=frm, to_account_id=to, amount_cents=cents, features=features)


def test_seed_funds_every_customer_and_balances(star):
    b = balances()
    assert all(b[c] == accounts.OPENING_DEPOSIT for c, _ in accounts.CUSTOMERS)
    assert books()["balanced"]


def test_posting_writes_two_entries_that_cancel_out(star):
    res = ledger.submit(SessionLocal, req("k-post"), ledger.Decision())
    assert res.transfer.status == "posted"
    with SessionLocal() as s:
        amounts = s.scalars(select(Entry.amount_cents).where(Entry.transfer_id == res.transfer.id)).all()
    assert sorted(amounts) == [-2500, 2500]
    b = balances()
    assert b["c_amina"] == accounts.OPENING_DEPOSIT - 2500
    assert b["m_grocery"] == 2500
    assert books()["balanced"]


def test_same_key_twice_moves_money_once(star):
    first = ledger.submit(SessionLocal, req("k-dup"), ledger.Decision())
    again = ledger.submit(SessionLocal, req("k-dup"), ledger.Decision())
    assert not first.replayed and again.replayed
    assert again.transfer.id == first.transfer.id
    assert balances()["c_amina"] == accounts.OPENING_DEPOSIT - 2500


def test_same_key_different_request_is_refused(star):
    ledger.submit(SessionLocal, req("k-conflict"), ledger.Decision())
    with pytest.raises(ledger.IdempotencyConflict):
        ledger.submit(SessionLocal, req("k-conflict", cents=9999), ledger.Decision())


def test_not_enough_money_is_declined_and_nothing_moves(star):
    res = ledger.submit(SessionLocal, req("k-big", cents=accounts.OPENING_DEPOSIT + 1), ledger.Decision())
    assert res.transfer.status == "declined" and res.transfer.reason == "insufficient_funds"
    assert balances()["c_amina"] == accounts.OPENING_DEPOSIT
    assert books()["balanced"]


def test_risky_payment_is_held_until_reviewed(star):
    held = ledger.submit(SessionLocal, req("k-held"), ledger.Decision(score=0.97, action="hold")).transfer
    assert held.status == "held"
    assert balances()["c_amina"] == accounts.OPENING_DEPOSIT
    approved = ledger.review(SessionLocal, held.id, approve=True)
    assert approved.status == "posted" and approved.review_decision == "approved"
    assert balances()["c_amina"] == accounts.OPENING_DEPOSIT - 2500
    with pytest.raises(ledger.LedgerError):
        ledger.review(SessionLocal, held.id, approve=False)


def test_rejected_payment_never_moves_money(star):
    held = ledger.submit(SessionLocal, req("k-rej"), ledger.Decision(score=0.9, action="hold")).transfer
    rejected = ledger.review(SessionLocal, held.id, approve=False)
    assert rejected.status == "rejected"
    assert balances()["c_amina"] == accounts.OPENING_DEPOSIT
    assert books()["balanced"]


def test_bad_requests(star):
    with pytest.raises(ledger.LedgerError):
        ledger.submit(SessionLocal, req("k-zero", cents=0), ledger.Decision())
    with pytest.raises(ledger.LedgerError):
        ledger.submit(SessionLocal, req("k-self", to="c_amina"), ledger.Decision())


def test_concurrent_transfers_and_retries_keep_the_books_exact(star):
    """16 threads, 600 requests, opposite directions and duplicate keys mixed in."""
    rng = random.Random(5)
    people = [c for c, _ in accounts.CUSTOMERS]
    reqs = []
    for i in range(600):
        if reqs and rng.random() < 0.1:
            reqs.append(rng.choice(reqs))
            continue
        a, b = rng.sample(people, 2)
        reqs.append(req(f"k-c-{i}", frm=a, to=b, cents=rng.randint(100, 400_000)))
    rng.shuffle(reqs)
    replayed = []
    lock = threading.Lock()

    def go(r):
        res = ledger.submit(SessionLocal, r, ledger.Decision())
        with lock:
            replayed.append(res.replayed)

    with ThreadPoolExecutor(max_workers=16) as pool:
        list(pool.map(go, reqs))

    unique_keys = len({r.idempotency_key for r in reqs})
    with SessionLocal() as s:
        recorded = s.scalar(select(func.count()).select_from(Transfer).where(Transfer.idempotency_key.like("k-c-%")))
    assert recorded == unique_keys
    assert sum(replayed) == len(reqs) - unique_keys
    total = sum(balances()[c] for c in people)
    assert total == accounts.OPENING_DEPOSIT * len(people)
    result = books()
    assert result["balanced"], result
