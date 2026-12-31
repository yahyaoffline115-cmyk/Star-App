"""The ledger: every movement of money goes through here.

Rules it enforces:
- Double entry. A posted transfer writes one negative and one positive entry of the
  same size, so the entries of every transfer, and of the whole ledger, sum to zero.
- Idempotency. A request carries a key. Sending the same key again returns the first
  result and moves no money. Reusing a key for a different request is refused.
- No overdrafts. Card payments only post if the customer has the money.
- Check before posting. Card payments are scored first. Risky ones are held for a
  person to approve or reject, and nothing moves until they do.
"""

import hashlib
import json
import time
from dataclasses import dataclass, field

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from .db import Account, Entry, Transfer, utcnow

EXTERNAL = "external"


class LedgerError(Exception):
    status_code = 400


class IdempotencyConflict(LedgerError):
    status_code = 409


class NotFound(LedgerError):
    status_code = 404


class NotAllowed(LedgerError):
    status_code = 403


@dataclass
class TransferRequest:
    idempotency_key: str
    from_account_id: str
    to_account_id: str
    amount_cents: int
    kind: str = "card_payment"
    features: dict | None = None
    label_fraud: bool | None = None
    source_row: int | None = None

    def fingerprint(self) -> str:
        body = {
            "from": self.from_account_id,
            "to": self.to_account_id,
            "amount_cents": self.amount_cents,
            "kind": self.kind,
            "features": self.features,
        }
        return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


@dataclass
class Decision:
    """What the fraud check said about one payment."""

    score: float | None = None
    reasons: list = field(default_factory=list)
    hold: bool = False


@dataclass
class Result:
    transfer: Transfer
    replayed: bool


def _lock_accounts(session: Session, ids: list[str]) -> dict[str, Account]:
    """Lock both accounts, always in the same order, so two opposite transfers can't deadlock.

    FOR NO KEY UPDATE (key_share=True) is the lock Postgres needs for changing a balance.
    Unlike FOR UPDATE it doesn't fight the shared locks that foreign-key checks take when
    other transfers are inserted, which otherwise causes deadlocks under load.
    """
    rows = session.scalars(
        select(Account)
        .where(Account.id.in_(sorted(set(ids))))
        .order_by(Account.id)
        .with_for_update(key_share=True)
    ).all()
    return {a.id: a for a in rows}


def _move_money(session: Session, transfer: Transfer) -> bool:
    """Post a transfer: two entries and two balance updates. Returns False if funds are short."""
    accounts = _lock_accounts(session, [transfer.from_account_id, transfer.to_account_id])
    src = accounts.get(transfer.from_account_id)
    dst = accounts.get(transfer.to_account_id)
    if src is None or dst is None:
        raise NotFound("Unknown account")
    if src.kind != EXTERNAL and src.balance_cents < transfer.amount_cents:
        return False
    src.balance_cents -= transfer.amount_cents
    dst.balance_cents += transfer.amount_cents
    session.add_all(
        [
            Entry(transfer_id=transfer.id, account_id=src.id, amount_cents=-transfer.amount_cents),
            Entry(transfer_id=transfer.id, account_id=dst.id, amount_cents=transfer.amount_cents),
        ]
    )
    return True


def _with_retries(fn, attempts: int = 4):
    """Retry when the database aborts a transaction because of lock contention."""
    for attempt in range(attempts):
        try:
            return fn()
        except OperationalError:
            if attempt == attempts - 1:
                raise
            time.sleep(0.01 * (attempt + 1))


def submit(session_factory, req: TransferRequest, decision: Decision) -> Result:
    """Record a transfer and, unless it is held, post it. Safe to call twice with the same key."""
    if req.amount_cents <= 0:
        raise LedgerError("Amount must be above zero")
    if req.from_account_id == req.to_account_id:
        raise LedgerError("Pick two different accounts")
    fingerprint = req.fingerprint()
    started = time.perf_counter()

    def existing_result(session: Session) -> Result | None:
        found = session.scalar(select(Transfer).where(Transfer.idempotency_key == req.idempotency_key))
        if found is None:
            return None
        if found.request_hash != fingerprint:
            raise IdempotencyConflict("This idempotency key was already used for a different request")
        return Result(found, replayed=True)

    def attempt() -> Result:
        with session_factory() as session:
            with session.begin():
                prior = existing_result(session)
                if prior:
                    return prior
                transfer = Transfer(
                    idempotency_key=req.idempotency_key,
                    request_hash=fingerprint,
                    kind=req.kind,
                    from_account_id=req.from_account_id,
                    to_account_id=req.to_account_id,
                    amount_cents=req.amount_cents,
                    status="pending",
                    risk_score=decision.score,
                    risk_reasons=decision.reasons or None,
                    features=req.features,
                    label_fraud=req.label_fraud,
                    source_row=req.source_row,
                )
                session.add(transfer)
                try:
                    session.flush()
                except IntegrityError:
                    raise _KeyRace()
                if decision.hold:
                    transfer.status, transfer.reason = "held", "high_risk"
                elif _move_money(session, transfer):
                    transfer.status = "posted"
                else:
                    transfer.status, transfer.reason = "declined", "insufficient_funds"
                transfer.decided_at = utcnow()
                transfer.latency_ms = round((time.perf_counter() - started) * 1000, 3)
                return Result(transfer, replayed=False)

    try:
        return _with_retries(attempt)
    except _KeyRace:
        # Another request with the same key won the race. Return its result.
        with session_factory() as session:
            prior = existing_result(session)
            if prior is None:
                raise LedgerError("Could not record the transfer, try again")
            return prior


class _KeyRace(Exception):
    pass


def review(session_factory, transfer_id: int, approve: bool) -> Transfer:
    """A reviewer's call on a held payment: approve posts it, reject leaves the money where it is."""

    def attempt() -> Transfer:
        with session_factory() as session:
            with session.begin():
                transfer = session.scalar(
                    select(Transfer).where(Transfer.id == transfer_id).with_for_update(key_share=True)
                )
                if transfer is None:
                    raise NotFound("No such transfer")
                if transfer.status != "held":
                    raise LedgerError(f"Only held payments can be reviewed, this one is {transfer.status}")
                transfer.review_decision = "approved" if approve else "rejected"
                if not approve:
                    transfer.status, transfer.reason = "rejected", "reviewer_rejected"
                elif _move_money(session, transfer):
                    transfer.status, transfer.reason = "posted", "reviewer_approved"
                else:
                    transfer.status, transfer.reason = "declined", "insufficient_funds"
                transfer.decided_at = utcnow()
                return transfer

    return _with_retries(attempt)


def check(session: Session) -> dict:
    """Prove the books balance: entries sum to zero, each transfer nets to zero, balances match entries."""
    total = session.scalar(select(func.coalesce(func.sum(Entry.amount_cents), 0)))
    unbalanced = session.scalar(
        select(func.count()).select_from(
            select(Entry.transfer_id).group_by(Entry.transfer_id).having(func.sum(Entry.amount_cents) != 0).subquery()
        )
    )
    per_account = dict(
        session.execute(select(Entry.account_id, func.sum(Entry.amount_cents)).group_by(Entry.account_id)).all()
    )
    mismatched = [
        a.id for a in session.scalars(select(Account)).all() if (per_account.get(a.id) or 0) != a.balance_cents
    ]
    customers_negative = session.scalar(
        select(func.count()).where(Account.kind != EXTERNAL, Account.balance_cents < 0)
    )
    return {
        "balanced": total == 0 and unbalanced == 0 and not mismatched and customers_negative == 0,
        "entries_sum_cents": int(total),
        "unbalanced_transfers": int(unbalanced),
        "accounts_out_of_sync": mismatched,
        "negative_balances": int(customers_negative),
    }
