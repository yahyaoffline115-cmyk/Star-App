"""The ledger: every movement of money goes through here.

Rules it enforces:
- Double entry. A posted transfer writes one negative and one positive entry of the
  same size, so the entries of every transfer, and of the whole ledger, sum to zero.
- Idempotency. A request carries a key. Sending the same key again returns the first
  result and moves no money. Reusing a key for a different request is refused.
- No overdrafts. Card payments only post if the customer has the money. Merchants may
  go below zero (after refunds and chargebacks they owe the platform, as with real processors).
- Check before posting. Card payments are scored first. Risky ones are held for a
  person to approve or reject, and nothing moves until they do.
- Never edit history. Refunds and chargebacks are new transfers that move money back,
  and together they can never return more than the payment was for.
- Every change tells merchants. Each state change writes an outbox event in the same
  transaction, so a webhook is never lost and never sent for something that didn't happen.
"""

import hashlib
import json
import time
from dataclasses import dataclass, field

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from .db import Account, Entry, OutboxEvent, Transfer, utcnow

EXTERNAL = "external"
CUSTOMER = "customer"
REVERSALS = ("refund", "chargeback")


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
    """What the fraud check said about one payment: post, hold or decline, and why."""

    score: float | None = None
    reasons: list = field(default_factory=list)
    action: str = "post"
    reason: str | None = None
    rule_id: int | None = None
    rule_name: str | None = None

    @property
    def hold(self) -> bool:
        return self.action == "hold"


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
    if src.kind == CUSTOMER and src.balance_cents < transfer.amount_cents:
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


def merchant_of(t: Transfer) -> str:
    return t.to_account_id if t.kind == "card_payment" else t.from_account_id


def customer_of(t: Transfer) -> str:
    return t.from_account_id if t.kind == "card_payment" else t.to_account_id


def _event(session: Session, t: Transfer, type_: str, **extra) -> None:
    """Write the webhook event in the same transaction as the change it describes."""
    data = {
        "transfer_id": t.id,
        "payment_id": t.parent_id or t.id,
        "kind": t.kind,
        "status": t.status,
        "reason": t.reason,
        "amount_cents": t.amount_cents,
        "customer": customer_of(t),
        "merchant": merchant_of(t),
        "risk": None if t.risk_score is None else round(t.risk_score * 100, 2),
        "rule": t.rule_name,
        **extra,
    }
    session.add(
        OutboxEvent(type=type_, transfer_id=t.id, account_id=merchant_of(t), payload={"type": type_, "data": data})
    )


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
                    rule_id=decision.rule_id,
                    rule_name=decision.rule_name,
                )
                session.add(transfer)
                try:
                    session.flush()
                except IntegrityError:
                    raise _KeyRace()
                if decision.action == "decline":
                    transfer.status, transfer.reason = "declined", decision.reason
                elif decision.action == "hold":
                    transfer.status, transfer.reason = "held", decision.reason or "high_risk"
                elif _move_money(session, transfer):
                    transfer.status, transfer.reason = "posted", decision.reason
                else:
                    transfer.status, transfer.reason = "declined", "insufficient_funds"
                transfer.decided_at = utcnow()
                transfer.latency_ms = round((time.perf_counter() - started) * 1000, 3)
                if transfer.kind == "card_payment":
                    _event(session, transfer, f"payment.{transfer.status}")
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
                _event(session, transfer, {"posted": "payment.approved"}.get(transfer.status, f"payment.{transfer.status}"))
                return transfer

    return _with_retries(attempt)


@dataclass
class Reversal:
    transfer: Transfer
    parent: Transfer
    fee: Transfer | None
    replayed: bool
    refundable_cents: int


def reversed_cents(session: Session, payment_id: int) -> int:
    """How much of a card payment has gone back to the customer so far."""
    return int(
        session.scalar(
            select(func.coalesce(func.sum(Transfer.amount_cents), 0)).where(
                Transfer.parent_id == payment_id, Transfer.kind.in_(REVERSALS), Transfer.status == "posted"
            )
        )
    )


def reverse(
    session_factory,
    payment_id: int,
    kind: str,
    idempotency_key: str,
    amount_cents: int | None = None,
    fee_cents: int = 0,
) -> Reversal:
    """Send money from a posted card payment back to the customer, as a new transfer.

    kind is refund (the merchant gives money back, all or part) or chargeback (the
    cardholder's bank takes back whatever is left, and the merchant pays a fee).
    amount_cents None means everything that hasn't gone back yet. The payment row is
    locked while the remaining amount is checked, so two refunds at once can't both
    take the last dollars. Safe to retry with the same key.
    """
    if kind not in REVERSALS:
        raise LedgerError("Only refunds and chargebacks reverse a payment")
    if amount_cents is not None and amount_cents <= 0:
        raise LedgerError("Amount must be above zero")
    fingerprint = hashlib.sha256(
        json.dumps({"payment": payment_id, "kind": kind, "amount_cents": amount_cents, "fee": fee_cents}).encode()
    ).hexdigest()

    def prior(session: Session) -> Reversal | None:
        found = session.scalar(select(Transfer).where(Transfer.idempotency_key == idempotency_key))
        if found is None:
            return None
        if found.request_hash != fingerprint:
            raise IdempotencyConflict("This idempotency key was already used for a different request")
        parent = session.get(Transfer, found.parent_id)
        fee = session.scalar(select(Transfer).where(Transfer.idempotency_key == f"{idempotency_key}:fee"))
        return Reversal(found, parent, fee, True, parent.amount_cents - reversed_cents(session, parent.id))

    def attempt() -> Reversal:
        with session_factory() as session:
            with session.begin():
                earlier = prior(session)
                if earlier:
                    return earlier
                parent = session.scalar(
                    select(Transfer).where(Transfer.id == payment_id).with_for_update(key_share=True)
                )
                if parent is None:
                    raise NotFound("No such payment")
                if parent.kind != "card_payment" or parent.status != "posted":
                    raise LedgerError("Only posted card payments can be refunded or charged back")
                if kind == "chargeback" and session.scalar(
                    select(Transfer.id).where(Transfer.parent_id == parent.id, Transfer.kind == "chargeback").limit(1)
                ):
                    raise LedgerError("This payment was already charged back")
                remaining = parent.amount_cents - reversed_cents(session, parent.id)
                if remaining <= 0:
                    raise LedgerError("This payment has already gone back to the customer in full")
                amount = remaining if amount_cents is None else amount_cents
                if amount > remaining:
                    raise LedgerError(f"Only {remaining / 100:,.2f} is left to refund on this payment")
                back = Transfer(
                    idempotency_key=idempotency_key,
                    request_hash=fingerprint,
                    kind=kind,
                    parent_id=parent.id,
                    from_account_id=parent.to_account_id,
                    to_account_id=parent.from_account_id,
                    amount_cents=amount,
                    status="pending",
                    label_fraud=parent.label_fraud,
                )
                session.add(back)
                try:
                    session.flush()
                except IntegrityError:
                    raise _KeyRace()
                _move_money(session, back)  # merchants may go below zero, so this always posts
                back.status, back.reason = "posted", "merchant_refund" if kind == "refund" else "fraud_dispute"
                back.decided_at = utcnow()
                fee = None
                if fee_cents:
                    fee = Transfer(
                        idempotency_key=f"{idempotency_key}:fee",
                        request_hash=fingerprint,
                        kind="chargeback_fee",
                        parent_id=parent.id,
                        from_account_id=parent.to_account_id,
                        to_account_id=_world_id(session),
                        amount_cents=fee_cents,
                        status="pending",
                    )
                    session.add(fee)
                    session.flush()
                    _move_money(session, fee)
                    fee.status, fee.reason, fee.decided_at = "posted", "chargeback_fee", utcnow()
                _event(session, back, f"{kind}.created", fee_cents=fee_cents or 0, refundable_cents=remaining - amount)
                return Reversal(back, parent, fee, False, remaining - amount)

    try:
        return _with_retries(attempt)
    except _KeyRace:
        with session_factory() as session:
            earlier = prior(session)
            if earlier is None:
                raise LedgerError("Could not record the refund, try again")
            return earlier


def _world_id(session: Session) -> str:
    return session.scalar(select(Account.id).where(Account.kind == EXTERNAL).order_by(Account.id).limit(1))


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
        select(func.count()).where(Account.kind == CUSTOMER, Account.balance_cents < 0)
    )
    # Refunds and chargebacks can never send back more than a payment was for.
    back = (
        select(Transfer.parent_id, func.sum(Transfer.amount_cents).label("back"))
        .where(Transfer.kind.in_(REVERSALS), Transfer.status == "posted")
        .group_by(Transfer.parent_id)
        .subquery()
    )
    over_reversed = session.scalar(
        select(func.count()).select_from(Transfer).join(back, back.c.parent_id == Transfer.id).where(back.c.back > Transfer.amount_cents)
    )
    return {
        "balanced": total == 0 and unbalanced == 0 and not mismatched and customers_negative == 0 and over_reversed == 0,
        "entries_sum_cents": int(total),
        "unbalanced_transfers": int(unbalanced),
        "accounts_out_of_sync": mismatched,
        "negative_balances": int(customers_negative),
        "over_refunded_payments": int(over_reversed),
    }
