"""Webhooks: tell merchants about every payment, reliably.

How a webhook gets from the ledger to a merchant:
1. The ledger writes an outbox event in the same transaction as the money movement.
2. The relay fans each new event out into one delivery per merchant endpoint.
3. The relay claims deliveries that are due (FOR UPDATE SKIP LOCKED on Postgres, so
   several relays could share the work without sending anything twice at once), signs
   them, and POSTs them.
4. A 2xx marks it delivered. Anything else is retried with exponential backoff and
   jitter, and after MAX_ATTEMPTS the delivery is marked dead.

Delivery is at least once, so receivers must ignore an event id they have already seen.
The demo merchant server below does, and can be switched to flaky or down to show it.
"""

import hashlib
import hmac
import json
import random
import secrets
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import func, select

from .db import OutboxEvent, WebhookDelivery, WebhookEndpoint, utcnow

SIGNATURE_HEADER = "Star-Signature"
TOLERANCE_SECONDS = 300


@dataclass(frozen=True)
class RetryPolicy:
    base_seconds: float = 2.0
    cap_seconds: float = 60.0
    max_attempts: int = 8

    def delay(self, attempts: int, rng: random.Random) -> float:
        """Wait before the next try: 2s, 4s, 8s, ... up to the cap, give or take 20%."""
        return min(self.cap_seconds, self.base_seconds * 2 ** (attempts - 1)) * rng.uniform(0.8, 1.2)


def sign(secret: str, body: bytes, timestamp: int) -> str:
    mac = hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={mac}"


def verify(secret: str, body: bytes, header: str | None, now: float | None = None) -> bool:
    """Check a Star-Signature header the way a merchant would: right secret, recent timestamp."""
    if not header:
        return False
    try:
        parts = dict(item.split("=", 1) for item in header.split(","))
        timestamp = int(parts["t"])
    except (ValueError, KeyError):
        return False
    if abs((now or time.time()) - timestamp) > TOLERANCE_SECONDS:
        return False
    expected = sign(secret, body, timestamp).split("v1=", 1)[1]
    return hmac.compare_digest(expected, parts.get("v1", ""))


@dataclass
class Outgoing:
    delivery_id: int
    event_id: int
    event_type: str
    url: str
    secret: str
    body: bytes
    attempt: int
    merchant: str
    transfer_id: int


async def send(client: httpx.AsyncClient, out: Outgoing) -> tuple[Outgoing, int | None, str | None, bool]:
    """POST one signed delivery. Returns (delivery, HTTP status or None, error, receiver saw it before)."""
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "Star-Webhooks/1.0",
        SIGNATURE_HEADER: sign(out.secret, out.body, int(time.time())),
        "Star-Event-Id": f"evt_{out.event_id}",
        "Star-Delivery-Attempt": str(out.attempt),
    }
    try:
        r = await client.post(out.url, content=out.body, headers=headers)
    except httpx.HTTPError as exc:
        return out, None, f"no response ({type(exc).__name__})", False
    try:
        answer = r.json()
    except ValueError:
        answer = {}
    if 200 <= r.status_code < 300:
        return out, r.status_code, None, bool(answer.get("duplicate"))
    return out, r.status_code, str(answer.get("error") or r.text[:120]), False


class Relay:
    """Moves events from the outbox to merchants. All database work runs in short transactions."""

    def __init__(self, session_factory, policy: RetryPolicy | None = None, rng: random.Random | None = None):
        self.session_factory = session_factory
        self.policy = policy or RetryPolicy()
        self.rng = rng or random.Random()

    def seed_endpoints(self, merchants: list[str], base_url: str) -> None:
        with self.session_factory() as session, session.begin():
            if session.scalar(select(WebhookEndpoint.id).limit(1)):
                return
            session.add_all(
                WebhookEndpoint(
                    account_id=m,
                    url=f"{base_url}/demo/merchants/{m}/webhooks",
                    secret=f"whsec_{secrets.token_hex(16)}",
                )
                for m in merchants
            )

    def secrets_by_merchant(self) -> dict[str, str]:
        with self.session_factory() as session:
            return {e.account_id: e.secret for e in session.scalars(select(WebhookEndpoint)).all()}

    def fan_out(self, limit: int = 500) -> int:
        """Turn new outbox events into one pending delivery per enabled endpoint."""
        with self.session_factory() as session, session.begin():
            events = session.scalars(
                select(OutboxEvent).where(OutboxEvent.fanned_out.is_(False)).order_by(OutboxEvent.id).limit(limit)
            ).all()
            if not events:
                return 0
            endpoints: dict[str, list[int]] = {}
            for ep in session.scalars(select(WebhookEndpoint).where(WebhookEndpoint.enabled.is_(True))).all():
                endpoints.setdefault(ep.account_id, []).append(ep.id)
            now = utcnow()
            made = 0
            for ev in events:
                for endpoint_id in endpoints.get(ev.account_id, []):
                    session.add(
                        WebhookDelivery(event_id=ev.id, endpoint_id=endpoint_id, status="pending", next_attempt_at=now)
                    )
                    made += 1
                ev.fanned_out = True
            return made

    def claim_due(self, limit: int = 40, lease_seconds: float = 30) -> list[Outgoing]:
        """Take deliveries that are due, and push their next attempt out while they are in flight.

        If this process dies mid-send, the lease runs out and the delivery is tried again.
        """
        with self.session_factory() as session, session.begin():
            now = utcnow()
            rows = session.execute(
                select(WebhookDelivery, OutboxEvent, WebhookEndpoint)
                .join(OutboxEvent, OutboxEvent.id == WebhookDelivery.event_id)
                .join(WebhookEndpoint, WebhookEndpoint.id == WebhookDelivery.endpoint_id)
                .where(WebhookDelivery.status == "pending", WebhookDelivery.next_attempt_at <= now)
                .order_by(WebhookDelivery.next_attempt_at)
                .limit(limit)
                .with_for_update(skip_locked=True, of=WebhookDelivery)
            ).all()
            out = []
            for delivery, event, endpoint in rows:
                delivery.attempts += 1
                delivery.next_attempt_at = now + timedelta(seconds=lease_seconds)
                body = json.dumps(
                    {"id": f"evt_{event.id}", "created": event.created_at.isoformat(), **event.payload},
                    separators=(",", ":"),
                ).encode()
                out.append(
                    Outgoing(
                        delivery.id,
                        event.id,
                        event.type,
                        endpoint.url,
                        endpoint.secret,
                        body,
                        delivery.attempts,
                        event.account_id,
                        event.transfer_id,
                    )
                )
            return out

    def record(self, results: list[tuple[Outgoing, int | None, str | None, bool]]) -> list[tuple[WebhookDelivery, Outgoing]]:
        """Store what happened: delivered, retry later with backoff, or give up."""
        if not results:
            return []
        with self.session_factory() as session, session.begin():
            now = utcnow()
            changed = []
            for out, status, error, duplicate in results:
                d = session.get(WebhookDelivery, out.delivery_id)
                d.last_status, d.last_error = status, (error or None) and error[:120]
                if status is not None and 200 <= status < 300:
                    d.status, d.delivered_at, d.duplicate = "delivered", now, duplicate
                elif d.attempts >= self.policy.max_attempts:
                    d.status = "dead"
                else:
                    d.next_attempt_at = now + timedelta(seconds=self.policy.delay(d.attempts, self.rng))
                changed.append((d, out))
            return changed

    def counts(self) -> dict:
        with self.session_factory() as session:
            by_status = dict(
                session.execute(select(WebhookDelivery.status, func.count()).group_by(WebhookDelivery.status)).all()
            )
            retrying = session.scalar(
                select(func.count()).where(WebhookDelivery.status == "pending", WebhookDelivery.attempts > 0)
            )
            duplicates = session.scalar(select(func.count()).where(WebhookDelivery.duplicate.is_(True)))
        return {
            "delivered": by_status.get("delivered", 0),
            "pending": by_status.get("pending", 0),
            "retrying": retrying or 0,
            "dead": by_status.get("dead", 0),
            "duplicates_ignored": duplicates or 0,
        }

    def recent(self, limit: int = 14) -> list[tuple[WebhookDelivery, str, str, int]]:
        with self.session_factory() as session:
            return [
                tuple(r)
                for r in session.execute(
                    select(WebhookDelivery, OutboxEvent.type, OutboxEvent.account_id, OutboxEvent.transfer_id)
                    .join(OutboxEvent, OutboxEvent.id == WebhookDelivery.event_id)
                    .order_by(WebhookDelivery.id.desc())
                    .limit(limit)
                ).all()
            ]


class DemoMerchants:
    """The merchants' side: a webhook receiver that checks signatures and ignores repeats.

    mode up answers 200. flaky fails about a third of the time, and half of those failures
    happen after the event was already handled (the response got lost), which is exactly
    why receivers must ignore repeats. down answers 503 until it comes back.
    """

    MODES = ("up", "flaky", "down")

    def __init__(self, rng: random.Random | None = None):
        self.mode = "up"
        self.rng = rng or random.Random()
        self.secrets: dict[str, str] = {}
        self._seen: dict[str, set[str]] = {}
        self._order: dict[str, deque] = {}
        self._lock = threading.Lock()
        self.received = 0
        self.bad_signatures = 0

    def reset(self, secrets_by_merchant: dict[str, str]) -> None:
        with self._lock:
            self.secrets = dict(secrets_by_merchant)
            self._seen, self._order = {}, {}
            self.received = self.bad_signatures = 0

    def handle(self, merchant: str, body: bytes, signature: str | None) -> tuple[int, dict]:
        secret = self.secrets.get(merchant)
        if secret is None:
            return 404, {"error": "unknown merchant"}
        if not verify(secret, body, signature):
            with self._lock:
                self.bad_signatures += 1
            return 400, {"error": "bad signature"}
        if self.mode == "down":
            return 503, {"error": "merchant server is down"}
        roll = self.rng.random() if self.mode == "flaky" else 1.0
        if roll < 0.17:
            return 503, {"error": "merchant server is overloaded"}
        event_id = json.loads(body)["id"]
        with self._lock:
            seen = self._seen.setdefault(merchant, set())
            if event_id in seen:
                return 200, {"ok": True, "duplicate": True}
            seen.add(event_id)
            order = self._order.setdefault(merchant, deque())
            order.append(event_id)
            if len(order) > 20_000:
                seen.discard(order.popleft())
            self.received += 1
        if roll < 0.34:
            return 500, {"error": "handled the event, then crashed before answering"}
        return 200, {"ok": True}


def aware(dt: datetime | None) -> datetime | None:
    """SQLite hands datetimes back without a time zone. They are all UTC."""
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def summarize_delivery(d: WebhookDelivery, event_type: str, merchant: str, transfer_id: int, names: dict[str, str]) -> dict:
    retry_in = None
    if d.status == "pending" and d.attempts > 0 and d.next_attempt_at is not None:
        retry_in = max(0.0, round((aware(d.next_attempt_at) - utcnow()).total_seconds(), 1))
    return {
        "id": d.id,
        "event_id": f"evt_{d.event_id}",
        "type": event_type,
        "merchant": names.get(merchant, merchant),
        "transfer_id": transfer_id,
        "status": d.status,
        "attempts": d.attempts,
        "last_status": d.last_status,
        "last_error": d.last_error,
        "duplicate": d.duplicate,
        "retry_in_s": retry_in,
    }
