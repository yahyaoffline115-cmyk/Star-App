"""The sandbox's accounts: customers who pay, merchants who get paid, and the outside world."""

import uuid

from sqlalchemy import select

from . import ledger
from .db import Account

WORLD = "world"
OPENING_DEPOSIT = 10_000_00
TOP_UP_BELOW = 1_000_00

CUSTOMERS = [
    ("c_amina", "Amina"),
    ("c_jordan", "Jordan"),
    ("c_priya", "Priya"),
    ("c_marcus", "Marcus"),
    ("c_lena", "Lena"),
    ("c_diego", "Diego"),
    ("c_mei", "Mei"),
    ("c_omar", "Omar"),
]

MERCHANTS = [
    ("m_grocery", "Corner Grocery"),
    ("m_transit", "Metro Transit"),
    ("m_electronics", "Electronics Outlet"),
    ("m_market", "Online Marketplace"),
    ("m_coffee", "Morning Coffee"),
    ("m_travel", "Skyline Travel"),
]


def seed(session_factory) -> bool:
    """Create the accounts and fund each customer once. Returns False if already seeded."""
    with session_factory() as session:
        with session.begin():
            if session.scalar(select(Account.id).limit(1)):
                return False
            session.add(Account(id=WORLD, name="Outside the network", kind=ledger.EXTERNAL))
            session.add_all(Account(id=i, name=n, kind="customer") for i, n in CUSTOMERS)
            session.add_all(Account(id=i, name=n, kind="merchant") for i, n in MERCHANTS)
    for cid, _ in CUSTOMERS:
        deposit(session_factory, cid, OPENING_DEPOSIT, key=f"opening-{cid}")
    return True


def deposit(session_factory, account_id: str, amount_cents: int, key: str | None = None):
    """Money arriving from outside, like a paycheck. Not a card payment, so it isn't scored."""
    req = ledger.TransferRequest(
        idempotency_key=key or f"deposit-{uuid.uuid4().hex}",
        from_account_id=WORLD,
        to_account_id=account_id,
        amount_cents=amount_cents,
        kind="top_up",
    )
    return ledger.submit(session_factory, req, ledger.Decision())


def balance(session_factory, account_id: str) -> int:
    with session_factory() as session:
        return session.scalar(select(Account.balance_cents).where(Account.id == account_id)) or 0
