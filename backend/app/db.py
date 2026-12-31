"""Database tables and connection setup.

Money is stored in integer cents everywhere. A transfer that moves money writes two
entries: a negative one on the account the money leaves and a positive one on the
account it lands in, so every posted transfer sums to zero and so does the whole ledger.
"""

from datetime import datetime, timezone

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    create_engine,
    event,
    inspect,
    select,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

from .settings import settings


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class Account(Base):
    __tablename__ = "accounts"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    name: Mapped[str] = mapped_column(String(80))
    # customer, merchant, or external (money entering or leaving the system)
    kind: Mapped[str] = mapped_column(String(16))
    # Cached running balance, always equal to the sum of this account's entries.
    balance_cents: Mapped[int] = mapped_column(BigInteger, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Transfer(Base):
    __tablename__ = "transfers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    idempotency_key: Mapped[str] = mapped_column(String(80), unique=True, index=True)
    # Fingerprint of the request body, so a reused key with a different body is refused.
    request_hash: Mapped[str] = mapped_column(String(64))
    # card_payment is scored by the fraud model; top_up is money arriving from outside;
    # refund, chargeback and chargeback_fee reverse part or all of a posted card payment.
    kind: Mapped[str] = mapped_column(String(16), index=True)
    # The card payment a refund, chargeback or fee belongs to.
    parent_id: Mapped[int | None] = mapped_column(ForeignKey("transfers.id"), nullable=True, index=True)
    from_account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"))
    to_account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"))
    amount_cents: Mapped[int] = mapped_column(BigInteger)
    # posted, held (waiting for review), declined (not enough money) or rejected (by a reviewer)
    status: Mapped[str] = mapped_column(String(16), index=True)
    reason: Mapped[str | None] = mapped_column(String(40), nullable=True)
    risk_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    risk_reasons: Mapped[list | None] = mapped_column(JSON, nullable=True)
    features: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # The dataset's answer for replayed transactions, used only to measure the model live.
    label_fraud: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    source_row: Mapped[int | None] = mapped_column(Integer, nullable=True)
    review_decision: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # The fraud rule that decided this payment, if one matched (a snapshot, so deleting the rule keeps history).
    rule_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    rule_name: Mapped[str | None] = mapped_column(String(80), nullable=True)
    latency_ms: Mapped[float | None] = mapped_column(Float, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Entry(Base):
    __tablename__ = "entries"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    transfer_id: Mapped[int] = mapped_column(ForeignKey("transfers.id"), index=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), index=True)
    # Negative when money leaves the account, positive when it arrives.
    amount_cents: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Rule(Base):
    """A fraud rule checked next to the model, like "review anything over $2,000"."""

    __tablename__ = "rules"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(80))
    # block (decline), review (hold) or allow (post even if the model would hold it)
    action: Mapped[str] = mapped_column(String(16))
    # All must match: [{"field": "amount", "op": ">", "value": 2000}, ...]
    clauses: Mapped[list] = mapped_column(JSON)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class OutboxEvent(Base):
    """An event written in the same transaction as the ledger change it describes.

    Because both commit together, there is never a payment without its event or an event
    without its payment. A relay turns events into webhook deliveries afterwards.
    """

    __tablename__ = "outbox_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    type: Mapped[str] = mapped_column(String(40))
    transfer_id: Mapped[int] = mapped_column(ForeignKey("transfers.id"), index=True)
    # The merchant the event is for.
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"))
    payload: Mapped[dict] = mapped_column(JSON)
    fanned_out: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class WebhookEndpoint(Base):
    __tablename__ = "webhook_endpoints"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), index=True)
    url: Mapped[str] = mapped_column(String(300))
    # Shared secret for signing deliveries (HMAC-SHA256).
    secret: Mapped[str] = mapped_column(String(80))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class WebhookDelivery(Base):
    """One event on its way to one endpoint, retried with backoff until it lands or gives up."""

    __tablename__ = "webhook_deliveries"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("outbox_events.id"), index=True)
    endpoint_id: Mapped[int] = mapped_column(ForeignKey("webhook_endpoints.id"))
    # pending (waiting for its next attempt), delivered, or dead (gave up)
    status: Mapped[str] = mapped_column(String(16), index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    last_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(120), nullable=True)
    duplicate: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Meta(Base):
    __tablename__ = "star_meta"

    key: Mapped[str] = mapped_column(String(40), primary_key=True)
    value: Mapped[str] = mapped_column(String(200))


# Bump when the tables change. A sandbox database with an older version starts over.
SCHEMA_VERSION = "2"


def make_engine(url: str):
    if url.startswith("sqlite"):
        engine = create_engine(url, connect_args={"check_same_thread": False, "timeout": 30})

        # SQLite has no row locks, so take the write lock at the start of every
        # transaction. Writers then queue up instead of reading stale balances.
        @event.listens_for(engine, "connect")
        def _sqlite_connect(dbapi_conn, _record):
            dbapi_conn.isolation_level = None
            dbapi_conn.execute("PRAGMA journal_mode=WAL")
            dbapi_conn.execute("PRAGMA foreign_keys=ON")

        @event.listens_for(engine, "begin")
        def _sqlite_begin(conn):
            conn.exec_driver_sql("BEGIN IMMEDIATE")

        return engine
    url = url.replace("postgres://", "postgresql+psycopg://", 1)
    if url.startswith("postgresql://"):
        url = url.replace("postgresql://", "postgresql+psycopg://", 1)
    return create_engine(url, pool_size=10, max_overflow=20, pool_pre_ping=True)


engine = make_engine(settings.database_url)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


def _schema_version(bind) -> str | None:
    if not inspect(bind).has_table("star_meta"):
        return None
    with Session(bind) as session:
        return session.scalar(select(Meta.value).where(Meta.key == "schema"))


def init_db(bind=None, sandbox: bool = True) -> None:
    """Create the tables. A sandbox database from an older version of Star starts over."""
    bind = bind or engine
    if inspect(bind).has_table("transfers") and _schema_version(bind) != SCHEMA_VERSION:
        if not sandbox:
            raise RuntimeError("The database was made by an older version of Star. Migrate it before starting.")
        Base.metadata.drop_all(bind)
    Base.metadata.create_all(bind)
    with Session(bind) as session, session.begin():
        session.merge(Meta(key="schema", value=SCHEMA_VERSION))


def reset_tables(bind=None) -> None:
    """Sandbox only: drop every table and create them again, empty."""
    Base.metadata.drop_all(bind or engine)
    init_db(bind)
