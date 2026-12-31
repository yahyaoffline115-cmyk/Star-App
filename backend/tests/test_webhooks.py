import asyncio
import json
import random
import time

import httpx
from sqlalchemy import select

from app import ledger, webhooks
from app.db import SessionLocal, WebhookDelivery
from app.scoring import engineer


def pay(star, key, to="m_grocery", cents=12_00):
    req = ledger.TransferRequest(key, "c_amina", to, cents, features=engineer(star.legit[0]), label_fraud=False)
    return star.pay(req).transfer


def merchant_transport(merchants: webhooks.DemoMerchants) -> httpx.MockTransport:
    """Route deliveries to the demo merchant servers, as if over the network."""

    def handler(request: httpx.Request) -> httpx.Response:
        merchant = request.url.path.split("/")[3]
        status, payload = merchants.handle(merchant, request.content, request.headers.get(webhooks.SIGNATURE_HEADER))
        return httpx.Response(status, json=payload)

    return httpx.MockTransport(handler)


def run_relay(star, ticks=1):
    """Fan out, send everything that's due, and record the answers, like the background loop."""
    async def go():
        changed_all = []
        async with httpx.AsyncClient(transport=merchant_transport(star.merchant_servers)) as client:
            for _ in range(ticks):
                star.relay.fan_out()
                due = star.relay.claim_due()
                results = await asyncio.gather(*(webhooks.send(client, out) for out in due))
                changed_all += star.relay.record(list(results))
        return changed_all

    return asyncio.run(go())


def deliveries():
    with SessionLocal() as s:
        return s.scalars(select(WebhookDelivery).order_by(WebhookDelivery.id)).all()


def make_due_now():
    with SessionLocal() as s, s.begin():
        for d in s.scalars(select(WebhookDelivery).where(WebhookDelivery.status == "pending")).all():
            d.next_attempt_at = d.next_attempt_at.replace(year=2000)


def test_signatures_check_secret_body_and_age():
    body = b'{"id":"evt_1"}'
    now = int(time.time())
    header = webhooks.sign("whsec_a", body, now)
    assert webhooks.verify("whsec_a", body, header)
    assert not webhooks.verify("whsec_b", body, header), "wrong secret"
    assert not webhooks.verify("whsec_a", b'{"id":"evt_2"}', header), "body changed in transit"
    old = webhooks.sign("whsec_a", body, now - 3600)
    assert not webhooks.verify("whsec_a", body, old), "replayed an hour later"
    assert not webhooks.verify("whsec_a", body, None)
    assert not webhooks.verify("whsec_a", body, "garbage")


def test_backoff_doubles_up_to_the_cap():
    policy = webhooks.RetryPolicy(base_seconds=2, cap_seconds=60, max_attempts=8)
    rng = random.Random(1)
    delays = [policy.delay(n, rng) for n in range(1, 8)]
    for n, d in enumerate(delays, start=1):
        target = min(60, 2 * 2 ** (n - 1))
        assert 0.8 * target <= d <= 1.2 * target


def test_each_payment_is_delivered_signed_to_its_merchant(star):
    t = pay(star, "wh-1", to="m_coffee")
    changed = run_relay(star)
    assert len(changed) == 1
    d, out = changed[0]
    assert d.status == "delivered" and d.attempts == 1 and d.last_status == 200
    body = json.loads(out.body)
    assert body["type"] == "payment.posted"
    assert body["data"]["transfer_id"] == t.id and body["data"]["merchant"] == "m_coffee"
    assert star.merchant_servers.received == 1
    # Nothing left to send.
    assert run_relay(star) == []


def test_a_down_merchant_gets_retries_then_the_delivery_dies(star):
    star.relay.policy = webhooks.RetryPolicy(base_seconds=1, cap_seconds=4, max_attempts=4)
    star.merchant_servers.mode = "down"
    pay(star, "wh-down")
    run_relay(star)
    first = deliveries()[0]
    assert first.status == "pending" and first.attempts == 1 and first.last_status == 503
    for _ in range(3):
        make_due_now()
        run_relay(star)
    dead = deliveries()[0]
    assert dead.status == "dead" and dead.attempts == 4
    assert star.relay.counts()["dead"] == 1


def test_a_merchant_that_comes_back_gets_everything(star):
    star.merchant_servers.mode = "down"
    for i in range(5):
        pay(star, f"wh-back-{i}")
    run_relay(star)
    assert star.relay.counts()["retrying"] == 5
    star.merchant_servers.mode = "up"
    make_due_now()
    run_relay(star)
    counts = star.relay.counts()
    assert counts["delivered"] == 5 and counts["retrying"] == 0
    assert all(d.attempts == 2 for d in deliveries())


def test_a_lost_answer_leads_to_a_retry_the_merchant_ignores(star):
    class LoseFirstAnswer(random.Random):
        """Flaky merchant: handles the first delivery, then crashes before answering."""

        def __init__(self):
            super().__init__(0)
            self.rolls = iter([0.25])

        def random(self):
            return next(self.rolls, 0.99)

    star.merchant_servers.rng = LoseFirstAnswer()
    star.merchant_servers.mode = "flaky"
    pay(star, "wh-flaky")
    run_relay(star)
    d = deliveries()[0]
    assert d.status == "pending" and d.last_status == 500
    assert star.merchant_servers.received == 1, "the merchant did handle it"
    make_due_now()
    run_relay(star)
    d = deliveries()[0]
    assert d.status == "delivered" and d.duplicate, "the retry was recognized as a repeat"
    assert star.merchant_servers.received == 1, "and not handled twice"


def test_claimed_deliveries_are_not_claimed_again_while_in_flight(star):
    pay(star, "wh-lease")
    star.relay.fan_out()
    first = star.relay.claim_due()
    assert len(first) == 1
    assert star.relay.claim_due() == [], "leased until the answer is recorded"


def test_receiver_rejects_bad_signatures(star):
    status, _ = star.merchant_servers.handle("m_grocery", b'{"id":"evt_9"}', "t=1,v1=abc")
    assert status == 400 and star.merchant_servers.bad_signatures == 1
    status, _ = star.merchant_servers.handle("m_nowhere", b"{}", None)
    assert status == 404


def test_reversals_and_reviews_are_delivered_too(star):
    p = pay(star, "wh-refund")
    star.refund(p.id, 2_00, key="wh-refund-r")
    changed = run_relay(star)
    types = sorted(out.event_type for _, out in changed)
    assert types == ["payment.posted", "refund.created"]
